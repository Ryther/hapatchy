"""Release Please may change only the next patch version and its one entry."""

import base64
import json
import sys
from pathlib import Path
from subprocess import CompletedProcess

import pytest
import yaml

from script import ha_update_github as github
from script.ha_update_merge import MANDATORY_CHECKS, UPDATE_PATHS, PullRequestSnapshot, RepoSnapshot

version_only_release = github.version_only_release


def test_coordinator_wakes_after_each_required_workflow():
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.load(
        (root / ".github/workflows/merge-ha-baseline.yaml").read_text(),
        Loader=yaml.BaseLoader,
    )
    trigger = workflow["on"]["workflow_run"]
    assert trigger["types"] == ["completed"]
    assert set(trigger["workflows"]) == {
        "Tests", "Sonar quality", "Integration validation", "CodeQL", "Commit messages",
    }
    assert trigger["branches"] == [
        "automation/ha-baseline/**", github.RELEASE_BRANCH,
    ]
    assert "schedule" in workflow["on"]
    assert "workflow_dispatch" in workflow["on"]


def test_coordinator_keeps_event_data_out_of_trusted_execution():
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.load(
        (root / ".github/workflows/merge-ha-baseline.yaml").read_text(),
        Loader=yaml.BaseLoader,
    )
    job = workflow["jobs"]["coordinate"]
    condition = job["if"]
    assert "github.event_name != 'workflow_run'" in condition
    assert "github.event.workflow_run.event == 'pull_request'" in condition
    assert "github.event.workflow_run.conclusion == 'success'" in condition
    assert "github.event.workflow_run.head_repository.full_name == github.repository" in condition
    assert job["steps"][0]["with"]["ref"] == "${{ github.sha }}"
    for step in job["steps"]:
        assert "github.event.workflow_run" not in json.dumps(step)
        assert "download-artifact" not in step.get("uses", "")


def _release_files():
    old, new = "1.0.3", "1.0.4"
    sha = "a" * 40
    manifest = {"domain": "hapatchy", "version": old, "requirements": ["watchdog==6.0.0"]}
    base = {
        ".release-please-manifest.json": json.dumps({".": old}).encode(),
        "CHANGELOG.md": b"# Changelog\n\n## [1.0.3] (old)\n",
        "custom_components/hapatchy/manifest.json": json.dumps(manifest).encode(),
        "pyproject.toml": b'[project]\nversion = "1.0.3"\nname = "hapatchy"\n',
    }
    section = (
        f"## [1.0.4](https://github.com/Ryther/hapatchy/compare/v1.0.3...v1.0.4) (2026-09-28)\n"
        f"\n\n### Bug Fixes\n\n* validate Home Assistant 2026.9.4 ([{sha[:7]}](https://github.com/Ryther/hapatchy/commit/{sha}))\n\n"
    ).encode()
    head = {
        ".release-please-manifest.json": json.dumps({".": new}).encode(),
        "CHANGELOG.md": b"# Changelog\n\n" + section + base["CHANGELOG.md"][len(b"# Changelog\n\n") :],
        "custom_components/hapatchy/manifest.json": json.dumps({**manifest, "version": new}).encode(),
        "pyproject.toml": base["pyproject.toml"].replace(b"1.0.3", b"1.0.4"),
    }
    return base, head, sha


def test_version_only_release_accepts_one_exact_update():
    base, head, sha = _release_files()
    assert version_only_release(base, head, "1.0.3", "1.0.4", "2026.9.4", sha)


@pytest.mark.parametrize("issue", ["", " ([#119](https://github.com/Ryther/hapatchy/issues/119))"])
def test_version_only_release_accepts_release_please_compat_scope(issue):
    base, head, sha = _release_files()
    head["CHANGELOG.md"] = head["CHANGELOG.md"].replace(
        b"* validate Home Assistant", b"* **compat:** validate Home Assistant", 1
    ).replace(b" ([aaaaaaa]", issue.encode() + b" ([aaaaaaa]", 1)
    assert version_only_release(base, head, "1.0.3", "1.0.4", "2026.9.4", sha)


@pytest.mark.parametrize("scope", [b"**other:** ", b"**compat:** unrelated "])
def test_version_only_release_rejects_other_scope_or_text(scope):
    base, head, sha = _release_files()
    head["CHANGELOG.md"] = head["CHANGELOG.md"].replace(
        b"* validate Home Assistant", b"* " + scope + b"validate Home Assistant", 1
    )
    assert not version_only_release(base, head, "1.0.3", "1.0.4", "2026.9.4", sha)


def test_version_only_release_rejects_hidden_manifest_change():
    base, head, sha = _release_files()
    manifest = json.loads(head["custom_components/hapatchy/manifest.json"])
    manifest["requirements"] = ["untrusted==1.0"]
    head["custom_components/hapatchy/manifest.json"] = json.dumps(manifest).encode()
    assert not version_only_release(base, head, "1.0.3", "1.0.4", "2026.9.4", sha)


def test_version_only_release_rejects_unrelated_changelog_entry():
    base, head, sha = _release_files()
    head["CHANGELOG.md"] += b"\n* unrelated change\n"
    assert not version_only_release(base, head, "1.0.3", "1.0.4", "2026.9.4", sha)


def test_version_only_release_rejects_extra_prepended_entry():
    base, head, sha = _release_files()
    head["CHANGELOG.md"] = head["CHANGELOG.md"].replace(
        b"### Bug Fixes", b"### Documentation\n\n* unrelated\n\n### Bug Fixes", 1
    )
    assert not version_only_release(base, head, "1.0.3", "1.0.4", "2026.9.4", sha)


def test_github_api_parses_success_without_logging_token(monkeypatch):
    monkeypatch.setattr(
        github.subprocess,
        "run",
        lambda *args, **kwargs: CompletedProcess(args, 0, stdout='{"ok": true}', stderr=""),
    )
    assert github._gh_json("repos/Ryther/hapatchy") == {"ok": True}


def test_open_targets_rejects_two_versioned_update_prs(monkeypatch):
    monkeypatch.setattr(
        github,
        "_api_list",
        lambda endpoint: [
            {"number": 61, "head": {"ref": "automation/ha-baseline/2026.9.4"}},
            {"number": 62, "head": {"ref": "automation/ha-baseline/2026.10.0"}},
        ],
    )
    with pytest.raises(ValueError, match="Multiple matching automation PRs"):
        github.open_targets()


def test_exact_update_snapshot_and_dry_run(monkeypatch, capsys):
    main_sha, head_sha = "a" * 40, "b" * 40

    def get(endpoint):
        if endpoint.endswith("pulls?state=open&per_page=100"):
            return [{"number": 61, "head": {"ref": "automation/ha-baseline/2026.9.4"}}]
        if endpoint.endswith("branches/main"):
            return {
                "commit": {"sha": main_sha},
                "protected": True,
                "protection": {
                    "enabled": True,
                    "required_status_checks": {
                        "enforcement_level": "everyone",
                        "contexts": list(MANDATORY_CHECKS),
                    },
                },
            }
        if endpoint.endswith("releases/latest"):
            return {"tag_name": "v1.0.3"}
        if "/compare/" in endpoint:
            return {"ahead_by": 0, "commits": []}
        if endpoint.endswith("/pulls/61"):
            return {
                "state": "open",
                "title": "fix(compat): validate Home Assistant 2026.9.4",
                "user": {"login": "Ryther"},
                "head": {"ref": "automation/ha-baseline/2026.9.4", "sha": head_sha, "repo": {"full_name": "Ryther/hapatchy"}},
                "base": {"ref": "main", "sha": main_sha},
                "auto_merge": None,
            }
        if endpoint.endswith("/pulls/61/files?per_page=100"):
            return [{"filename": str(path)} for path in UPDATE_PATHS]
        if endpoint.endswith("/pulls/61/commits?per_page=100"):
            return [{"commit": {"message": "fix(compat): validate Home Assistant 2026.9.4"}}]
        if endpoint.endswith("/check-runs?per_page=100"):
            return {
                "total_count": len(MANDATORY_CHECKS),
                "check_runs": [
                    {"name": name, "head_sha": head_sha, "completed_at": "2026-09-28T00:00:00Z", "conclusion": "success"}
                    for name in MANDATORY_CHECKS
                ],
            }
        if endpoint.endswith("/statuses?per_page=100"):
            return []
        if endpoint == "repos/Ryther/hapatchy":
            return {"allow_auto_merge": True}
        raise AssertionError(endpoint)

    monkeypatch.setattr(github, "_gh_json", get)
    monkeypatch.setattr(github, "exact_update", lambda *args: True)
    monkeypatch.setattr(sys, "argv", ["ha_update_github.py", "--dry-run"])
    assert github.main() == 0
    assert "Isolated HA update" in capsys.readouterr().out


def test_branch_without_admin_enforcement_is_rejected(monkeypatch):
    def get(endpoint):
        if endpoint.endswith("branches/main"):
            return {
                "commit": {"sha": "a" * 40},
                "protected": True,
                "protection": {"enabled": True, "required_status_checks": {
                    "enforcement_level": "non_admins", "contexts": list(MANDATORY_CHECKS)
                }},
            }
        if endpoint.endswith("releases/latest"):
            return {"tag_name": "v1.0.3"}
        if "/compare/" in endpoint:
            return {"ahead_by": 0, "commits": []}
        return {"allow_auto_merge": True}

    monkeypatch.setattr(github, "_gh_json", get)
    with pytest.raises(ValueError, match="Branch protection"):
        github.load_repo([])


def test_file_reader_decodes_exact_commit_contents(monkeypatch):
    observed = []

    def get(endpoint):
        observed.append(endpoint)
        encoded = base64.b64encode(b"version=1").decode()
        return {"encoding": "base64", "content": encoded[:4] + "\n" + encoded[4:] + "\n"}

    monkeypatch.setattr(github, "_gh_json", get)
    assert github._content("pyproject.toml", "a" * 40) == b"version=1"
    assert "ref=" + "a" * 40 in observed[0]


def test_red_check_skips_expensive_update_contents(monkeypatch):
    main_sha, head_sha = "a" * 40, "b" * 40
    repo = RepoSnapshot(main_sha, "1.0.3", (), (), MANDATORY_CHECKS, True)

    def get(endpoint):
        if endpoint.endswith("/pulls/66"):
            return {
                "state": "open", "title": "fix(compat): validate Home Assistant 2026.9.4",
                "user": {"login": "Ryther"},
                "head": {"ref": "automation/ha-baseline/2026.9.4", "sha": head_sha, "repo": {"full_name": "Ryther/hapatchy"}},
                "base": {"ref": "main", "sha": main_sha}, "auto_merge": None,
            }
        if endpoint.endswith("/pulls/66/files?per_page=100"):
            return [{"filename": str(path)} for path in UPDATE_PATHS]
        if endpoint.endswith("/pulls/66/commits?per_page=100"):
            return [{"commit": {"message": "fix(compat): validate Home Assistant 2026.9.4"}}]
        if endpoint.endswith("/check-runs?per_page=100"):
            return {"total_count": 1, "check_runs": [{"name": "Recent HA advisory gate", "head_sha": head_sha, "conclusion": "failure"}]}
        if endpoint.endswith("/statuses?per_page=100"):
            return []
        raise AssertionError(endpoint)

    monkeypatch.setattr(github, "_gh_json", get)
    monkeypatch.setattr(github, "exact_update", lambda *args: pytest.fail("unexpected lock resolution"))
    pr = github.load_pr(66, repo)
    assert not pr.exact_update
    assert not github.eligible_update(repo, pr).eligible


def test_exact_update_compares_every_proposed_byte(monkeypatch):
    from script.update_ha_baseline import BaselineChange

    base_sha, head_sha = "a" * 40, "b" * 40
    monkeypatch.setattr(
        github.subprocess, "run",
        lambda *args, **kwargs: CompletedProcess(args, 0, stdout=base_sha + "\n"),
    )
    monkeypatch.setattr(github, "validate_lock", lambda path: {"homeassistant": "2026.9.0"})
    monkeypatch.setattr(github, "latest_pair", lambda *args: ("2026.9.4", "0.13.367"))
    paths = {path: b"expected" for path in UPDATE_PATHS}
    monkeypatch.setattr(
        github, "plan",
        lambda *args: BaselineChange("2026.9.0", "2026.9.4", "0.13.363", "0.13.367", {}, paths),
    )
    monkeypatch.setattr(github, "_content", lambda path, sha: b"expected")
    title = "fix(compat): validate Home Assistant 2026.9.4"
    assert github.exact_update(head_sha, title, base_sha)
    monkeypatch.setattr(
        github, "_content", lambda path, sha: b"malicious" if path == str(next(iter(UPDATE_PATHS))) else b"expected"
    )
    assert not github.exact_update(head_sha, title, base_sha)


def test_same_name_failed_status_blocks_success(monkeypatch):
    sha = "a" * 40
    monkeypatch.setattr(
        github, "_gh_json",
        lambda endpoint: (
            {"total_count": 1, "check_runs": [{"name": "Sonar required", "head_sha": sha, "conclusion": "success"}]}
            if "check-runs" in endpoint
            else [{"context": "Sonar required", "state": "failure"}]
        ),
    )
    assert github._required_results(sha)["Sonar required"] == "failed"


def test_merge_command_rechecks_state_and_matches_exact_head(monkeypatch):
    repo = RepoSnapshot("a" * 40, "1.0.3", (), (), MANDATORY_CHECKS, True)
    pr = PullRequestSnapshot(
        61,
        "fix(compat): validate Home Assistant 2026.9.4",
        "Ryther",
        "automation/ha-baseline/2026.9.4",
        "Ryther/hapatchy",
        "main",
        repo.main_sha,
        "b" * 40,
        tuple(str(path) for path in UPDATE_PATHS),
        ("fix(compat): validate Home Assistant 2026.9.4",),
        {name: "success" for name in MANDATORY_CHECKS},
        False,
        False,
        True,
    )
    calls = []
    monkeypatch.setattr(github, "open_targets", lambda: ([61], []))
    monkeypatch.setattr(github, "load_repo", lambda releases: repo)
    monkeypatch.setattr(github, "load_pr", lambda number, snapshot: pr)
    monkeypatch.setattr(
        github.subprocess,
        "run",
        lambda command, **kwargs: calls.append(command) or CompletedProcess(command, 0),
    )
    monkeypatch.setattr(sys, "argv", ["ha_update_github.py"])
    assert github.main() == 0
    assert calls[0][-2:] == ["--match-head-commit", "b" * 40]
