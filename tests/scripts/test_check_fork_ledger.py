"""Unit and git-fixture tests for scripts/check_fork_ledger.py and FORK_LEDGER.yaml."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.check_fork_ledger import (
    LedgerError,
    check_ledger,
    load_ledger,
    main,
    parse_yaml_subset,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _init_git_repo(tmp_path: Path, ledger_text: str, files: dict[str, str]) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")

    (repo / "FORK_LEDGER.yaml").write_text(ledger_text, encoding="utf-8")
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    base_sha = _git(repo, "rev-parse", "HEAD")
    return repo, base_sha


def _sample_ledger(
    *,
    waiver_block: str = "",
    extra_entries: str = "",
    max_hunks_per_tp: int = 3,
) -> str:
    return (
        "schema_version: 1\n"
        "fork: davidtandoh/omnigent\n"
        "upstream: omnigent-ai/omnigent\n"
        "default_seam_budget:\n"
        "  max_upstream_files: 3\n"
        "  max_hunks_per_file: 4\n"
        "  max_total_upstream_hunks: 8\n"
        "entries:\n"
        "  - id: sample-feature\n"
        "    title: Sample fork feature\n"
        "    bucket: upstream-candidate\n"
        "    fork_prs: [10]\n"
        "    seam_files:\n"
        "      - omnigent/seam.py\n"
        "    upstream_touchpoints:\n"
        "      - path: omnigent/up1.py\n"
        f"        max_hunks: {max_hunks_per_tp}\n"
        "      - path: omnigent/up2.py\n"
        f"        max_hunks: {max_hunks_per_tp}\n"
        "      - path: omnigent/up3.py\n"
        f"        max_hunks: {max_hunks_per_tp}\n"
        "      - path: omnigent/up4.py\n"
        f"        max_hunks: {max_hunks_per_tp}\n"
        "    upstream_issue: null\n"
        "    upstream_pr: null\n"
        "    upstream_status: not-started\n"
        f"{waiver_block}"
        '    retire_when: "Upstream adopts feature"\n'
        "    verification_tests:\n"
        '      - "pytest tests/test_sample.py"\n'
        f"{extra_entries}"
    )


def _multi_line_file(prefix: str, count: int = 30) -> str:
    return "\n".join(f"{prefix}_{i} = {i}" for i in range(count)) + "\n"


def test_repo_fork_ledger_is_valid() -> None:
    ledger = load_ledger(REPO_ROOT / "FORK_LEDGER.yaml")
    assert ledger["schema_version"] == 1
    assert ledger["fork"] == "davidtandoh/omnigent"
    assert ledger["upstream"] == "omnigent-ai/omnigent"
    assert len(ledger["entries"]) == 21

    result = check_ledger(REPO_ROOT)
    assert result["ok"] is True
    assert result["violations"] == []
    assert result["entries"] == 21


def test_cli_valid_repo_ledger_json(capsys: pytest.CaptureFixture[str]) -> None:
    exit_code = main(["--checkout", str(REPO_ROOT), "--json"])
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["entries"] == 21


@pytest.mark.parametrize(
    "bad_yaml",
    [
        "schema_version: 1\n\tfork: a/b\n",
        "schema_version: 1\nanchor: &a foo\nalias: *a\n",
        "schema_version: 1\ntag: !!str hello\n",
        "---\nschema_version: 1\n",
        "schema_version: 1\nschema_version: 1\n",
    ],
)
def test_strict_yaml_subset_rejects_unsupported_constructs(bad_yaml: str) -> None:
    with pytest.raises(LedgerError):
        parse_yaml_subset(bad_yaml)


def test_expired_waiver_is_refused(tmp_path: Path) -> None:
    waiver = (
        "    waiver:\n"
        "      approved_by: captain\n"
        '      reason: "Temporary waiver"\n'
        '      expires_at: "2026-01-01T00:00:00Z"\n'
    )
    repo, _ = _init_git_repo(
        tmp_path,
        _sample_ledger(waiver_block=waiver),
        {"omnigent/seam.py": "x = 1\n"},
    )
    with pytest.raises(LedgerError, match="expired waiver"):
        check_ledger(repo, as_of="2026-12-14T00:00:00Z")

    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts/check_fork_ledger.py"),
            "--checkout",
            str(repo),
            "--as-of",
            "2026-12-14T00:00:00Z",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    assert json.loads(proc.stdout)["ok"] is False


def test_duplicate_entry_id_is_refused(tmp_path: Path) -> None:
    duplicate = (
        "  - id: sample-feature\n"
        "    title: Duplicate entry\n"
        "    bucket: keep-thin\n"
        "    fork_prs: [11]\n"
        "    seam_files: []\n"
        "    upstream_touchpoints: []\n"
        "    upstream_issue: null\n"
        "    upstream_pr: null\n"
        "    upstream_status: not-started\n"
        '    retire_when: "Never"\n'
        "    verification_tests:\n"
        '      - "pytest tests/test_dup.py"\n'
    )
    repo, _ = _init_git_repo(
        tmp_path,
        _sample_ledger(extra_entries=duplicate),
        {"omnigent/seam.py": "x = 1\n"},
    )
    with pytest.raises(LedgerError, match="duplicate ledger entry id"):
        check_ledger(repo)


def test_unaccounted_file_is_refused(tmp_path: Path) -> None:
    repo, base_sha = _init_git_repo(
        tmp_path,
        _sample_ledger(),
        {
            "omnigent/seam.py": "x = 1\n",
            "omnigent/undeclared.py": "a = 1\n",
        },
    )
    _git(repo, "checkout", "-b", "feat/undeclared")
    (repo / "omnigent/undeclared.py").write_text("a = 2\n", encoding="utf-8")
    _git(repo, "commit", "-am", "touch undeclared")
    head_sha = _git(repo, "rev-parse", "HEAD")

    result = check_ledger(repo, base=base_sha, head=head_sha)
    assert result["ok"] is False
    assert result["unaccounted_files"] == ["omnigent/undeclared.py"]
    assert any(v["code"] == "unaccounted_files" for v in result["violations"])


def test_hunk_budget_refusal_without_waiver(tmp_path: Path) -> None:
    files = {
        "omnigent/seam.py": "x = 1\n",
        "omnigent/up1.py": _multi_line_file("a"),
        "omnigent/up2.py": _multi_line_file("b"),
        "omnigent/up3.py": _multi_line_file("c"),
        "omnigent/up4.py": _multi_line_file("d"),
    }
    repo, base_sha = _init_git_repo(tmp_path, _sample_ledger(max_hunks_per_tp=2), files)

    # Exceed default_seam_budget max_upstream_files (4 > 3) without waiver.
    _git(repo, "checkout", "-b", "feat/too-many-files")
    for name in ("up1.py", "up2.py", "up3.py", "up4.py"):
        p = repo / "omnigent" / name
        p.write_text(p.read_text(encoding="utf-8").replace("_1 = 1", "_1 = 99"), encoding="utf-8")
    _git(repo, "commit", "-am", "touch 4 upstream files")
    head_sha = _git(repo, "rev-parse", "HEAD")

    result = check_ledger(repo, base=base_sha, head=head_sha)
    assert result["ok"] is False
    assert any(v["code"] == "exceeded_seam_budget" for v in result["violations"])

    # Also verify per-touchpoint max_hunks enforcement (3 hunks > max_hunks 2).
    _git(repo, "checkout", "-b", "feat/too-many-hunks", base_sha)
    text = (repo / "omnigent/up1.py").read_text(encoding="utf-8")
    text = text.replace("a_1 = 1", "a_1 = 10")
    text = text.replace("a_10 = 10", "a_10 = 100")
    text = text.replace("a_20 = 20", "a_20 = 200")
    (repo / "omnigent/up1.py").write_text(text, encoding="utf-8")
    _git(repo, "commit", "-am", "3 non-adjacent hunks in up1")
    hunks_head = _git(repo, "rev-parse", "HEAD")

    hunk_result = check_ledger(repo, base=base_sha, head=hunks_head)
    assert hunk_result["ok"] is False
    assert any(v["code"] == "exceeded_touchpoint_hunks" for v in hunk_result["violations"])


def test_active_waiver_allows_exceeding_default_seam_budget(tmp_path: Path) -> None:
    waiver = (
        "    waiver:\n"
        "      approved_by: captain\n"
        '      reason: "Pre-ledger 4-file cluster"\n'
        '      expires_at: "2027-02-01T00:00:00Z"\n'
    )
    files = {
        "omnigent/seam.py": "x = 1\n",
        "omnigent/up1.py": _multi_line_file("a"),
        "omnigent/up2.py": _multi_line_file("b"),
        "omnigent/up3.py": _multi_line_file("c"),
        "omnigent/up4.py": _multi_line_file("d"),
    }
    repo, base_sha = _init_git_repo(
        tmp_path,
        _sample_ledger(waiver_block=waiver, max_hunks_per_tp=2),
        files,
    )
    _git(repo, "checkout", "-b", "feat/waived-cluster")
    for name in ("up1.py", "up2.py", "up3.py", "up4.py"):
        p = repo / "omnigent" / name
        p.write_text(p.read_text(encoding="utf-8").replace("_1 = 1", "_1 = 99"), encoding="utf-8")
    _git(repo, "commit", "-am", "touch 4 waived upstream files")
    head_sha = _git(repo, "rev-parse", "HEAD")

    result = check_ledger(repo, base=base_sha, head=head_sha, as_of="2026-12-14T00:00:00Z")
    assert result["ok"] is True
    assert result["violations"] == []
    assert len(result["upstream_files"]) == 4


def test_two_parent_sync_branch_bypass_and_non_bypass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {
        "omnigent/seam.py": "x = 1\n",
        "omnigent/undeclared.py": "u = 1\n",
    }
    repo, base_sha = _init_git_repo(tmp_path, _sample_ledger(), files)

    # Create an external upstream history branch.
    _git(repo, "checkout", "--orphan", "upstream-main")
    (repo / "omnigent/undeclared.py").write_text("u = 2\n", encoding="utf-8")
    _git(repo, "add", "omnigent/undeclared.py")
    _git(repo, "commit", "-m", "upstream commit")
    upstream_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/upstream/main", upstream_sha)

    # Create sync/upstream-abcdef123456 with a two-parent merge commit.
    _git(repo, "checkout", "-b", "sync/upstream-abcdef123456", base_sha)
    _git(
        repo,
        "merge",
        "--no-ff",
        "--allow-unrelated-histories",
        "-X",
        "theirs",
        "-m",
        "sync upstream",
        upstream_sha,
    )
    sync_head = _git(repo, "rev-parse", "HEAD")

    bypass_result = check_ledger(repo, base=base_sha, head=sync_head)
    assert bypass_result["ok"] is True
    assert bypass_result["sync_bypass"] is True
    assert bypass_result["branch"] == "sync/upstream-abcdef123456"

    # Detached HEAD (as in GitHub Actions) bypasses via GITHUB_HEAD_REF or --branch.
    _git(repo, "checkout", "--detach", sync_head)
    detached_no_branch = check_ledger(repo, base=base_sha, head=sync_head)
    assert detached_no_branch["ok"] is False
    assert detached_no_branch["sync_bypass"] is False

    detached_with_branch = check_ledger(
        repo,
        base=base_sha,
        head=sync_head,
        branch="sync/upstream-abcdef123456",
    )
    assert detached_with_branch["ok"] is True
    assert detached_with_branch["sync_bypass"] is True

    monkeypatch.setenv("GITHUB_HEAD_REF", "sync/upstream-abcdef123456")
    detached_with_env = check_ledger(repo, base=base_sha, head=sync_head)
    assert detached_with_env["ok"] is True
    assert detached_with_env["sync_bypass"] is True
    monkeypatch.delenv("GITHUB_HEAD_REF")

    # Single-parent commit on sync/upstream-* must NOT bypass.
    _git(repo, "checkout", "-b", "sync/upstream-111111111111", base_sha)
    (repo / "omnigent/undeclared.py").write_text("u = 3\n", encoding="utf-8")
    _git(repo, "commit", "-am", "non-merge on sync branch")
    single_parent_head = _git(repo, "rev-parse", "HEAD")

    non_merge_result = check_ledger(repo, base=base_sha, head=single_parent_head)
    assert non_merge_result["ok"] is False
    assert non_merge_result["sync_bypass"] is False
    assert non_merge_result["unaccounted_files"] == ["omnigent/undeclared.py"]


def test_ledger_infra_and_paired_lockfiles_allowed(tmp_path: Path) -> None:
    files = {
        "omnigent/seam.py": "x = 1\n",
        "uv.lock": "version = 1\n",
    }
    repo, base_sha = _init_git_repo(tmp_path, _sample_ledger(), files)

    # Modifying ledger infra files alone is allowed.
    _git(repo, "checkout", "-b", "feat/infra-only")
    (repo / "scripts").mkdir()
    (repo / "scripts/check_fork_ledger.py").write_text("# updated\n", encoding="utf-8")
    _git(repo, "add", "scripts/check_fork_ledger.py")
    _git(repo, "commit", "-m", "update ledger gate")
    infra_head = _git(repo, "rev-parse", "HEAD")

    infra_result = check_ledger(repo, base=base_sha, head=infra_head)
    assert infra_result["ok"] is True

    # Modifying uv.lock paired with a declared seam_file change is allowed.
    _git(repo, "checkout", "-b", "feat/paired-lockfile", base_sha)
    (repo / "omnigent/seam.py").write_text("x = 2\n", encoding="utf-8")
    (repo / "uv.lock").write_text("version = 2\n", encoding="utf-8")
    _git(repo, "commit", "-am", "seam + lockfile")
    paired_head = _git(repo, "rev-parse", "HEAD")

    paired_result = check_ledger(repo, base=base_sha, head=paired_head)
    assert paired_result["ok"] is True

    # Modifying uv.lock alone without any declared entry change is rejected.
    _git(repo, "checkout", "-b", "feat/unpaired-lockfile", base_sha)
    (repo / "uv.lock").write_text("version = 3\n", encoding="utf-8")
    _git(repo, "commit", "-am", "lockfile alone")
    unpaired_head = _git(repo, "rev-parse", "HEAD")

    unpaired_result = check_ledger(repo, base=base_sha, head=unpaired_head)
    assert unpaired_result["ok"] is False
    assert unpaired_result["unaccounted_files"] == ["uv.lock"]


def test_missing_active_seam_and_disjoint_touchpoints(tmp_path: Path) -> None:
    repo, _ = _init_git_repo(tmp_path, _sample_ledger(), {})
    missing_result = check_ledger(repo)
    assert missing_result["ok"] is False
    assert missing_result["violations"] == [
        {"code": "missing_seam_files", "files": ["omnigent/seam.py"]}
    ]

    overlap_ledger = _sample_ledger().replace(
        "      - path: omnigent/up1.py\n",
        "      - path: omnigent/seam.py\n",
    )
    (repo / "FORK_LEDGER.yaml").write_text(overlap_ledger, encoding="utf-8")
    with pytest.raises(LedgerError, match="seam_file overlaps upstream_touchpoint"):
        check_ledger(repo)
