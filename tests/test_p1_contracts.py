"""P1 contract regression tests (SPEC v3.1: TI-5, TI-6, P1-4).

Covers:
- P1-1 (TI-5): Annotation title escaping preserves readable `::` after
  percent-decoding while keeping injection defenses intact.
- P1-2 (TI-6): Scoped reviewer-policy integrity (`REVIEW.md`,
  `.coderabbit.yaml` blocked without `spec-change` override;
  `.github/workflows/**` and `.github/CODEOWNERS` warning-only;
  `AGENTS.md`, `CLAUDE.md`, `SKILL.md` not hard-blocked).
- P1-4: Evidence-complete report metadata (`unavailable_runners`,
  `unsupported_files`, `verdict_reason`) in `::sandbox-summary::` and
  `CHECKMATE_REPORT_JSON` within byte caps.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess

import pytest

from truegreen.config import load_config
from truegreen.git_ops import ChangedFile, classify_path
from truegreen.integrity import check_integrity
from truegreen.matrix import run_matrix
from truegreen.models import EXIT_HARNESS, EXIT_PASS, EXIT_VIOLATION, FileSurface, Verdict, Violation
from truegreen.reporter import (
    format_annotations,
    format_report_json,
    format_sandbox_summary,
    sanitize_annotation_prop,
    sanitize_annotation_text,
)
from truegreen.models import MatrixReport


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        shell=False,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_repo(tmp_path: Path, files: dict[str, str], name: str) -> tuple[Path, str]:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "core.autocrlf", "false")
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode("utf-8"))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")
    return repo, _git(repo, "rev-parse", "HEAD")


def _commit_files(repo: Path, changes: dict[str, str], msg: str = "head") -> str:
    for rel, content in changes.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode("utf-8"))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def _clean_env(base_rev: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("CHECKMATE_", "CHAINGUARD_", "CG_"))
    }
    env["CHAINGUARD_BASE_REVISION"] = base_rev
    env["CHECKMATE_HEAD_REF"] = "HEAD"
    env["CHECKMATE_RUN_HEAD_TESTS"] = "true"
    env["CHECKMATE_ALLOW_SPEC_LABEL"] = "spec-change"
    env["CHECKMATE_PR_LABELS"] = ""
    if extra:
        env.update(extra)
    return env


# ---------------------------------------------------------------------------
# P1-1 (TI-5): Annotation title rendering without weakening sanitization
# ---------------------------------------------------------------------------


def test_annotation_prop_preserves_double_colon_without_space_and_escapes_delimiters() -> None:
    raw = "Behavior drift: tests/test_cart.py::test_discount,v2\r\n%0A%0D\x07"
    escaped = sanitize_annotation_prop(raw)
    assert escaped == "Behavior drift%3A tests/test_cart.py%3A%3Atest_discount%2Cv2"
    assert "%3A %3A" not in escaped
    assert "\r" not in escaped and "\n" not in escaped
    assert "%0A" not in escaped and "%0D" not in escaped


def test_annotation_text_still_neutralizes_double_colon_for_message_body() -> None:
    msg = "fake::error file=evil.py::boom\r\n%0A::notice::x"
    clean = sanitize_annotation_text(msg)
    assert "::" not in clean
    assert "\r" not in clean and "\n" not in clean
    assert "%0A" not in clean


def test_formatted_annotation_line_decodes_clean_title_and_safe_body() -> None:
    report = MatrixReport(
        verdict=Verdict.FAIL_BEHAVIOR_DRIFT,
        exit_code=EXIT_VIOLATION,
        base_rev="aaa",
        head_rev="bbb",
        violations=[
            Violation(
                verdict=Verdict.FAIL_BEHAVIOR_DRIFT,
                cell="2",
                title="Behavior drift: tests/test_cart.py::test_discount",
                message="assert 100 == 90\n::notice::injected",
                file="tests/test_cart.py",
                line=35,
            )
        ],
    )
    _, lines = format_annotations(report)
    assert len(lines) == 1
    assert "title=Behavior drift%3A tests/test_cart.py%3A%3Atest_discount" in lines[0]
    assert "%3A %3A" not in lines[0]
    body = lines[0].split("::", 2)[2]
    assert "::" not in body


def test_sandbox_summary_keeps_readable_double_colon_and_blocks_marker_spoof() -> None:
    report = MatrixReport(
        verdict=Verdict.FAIL_BEHAVIOR_DRIFT,
        exit_code=EXIT_VIOLATION,
        base_rev="aaa",
        head_rev="bbb",
        verdict_reason="Blocked: Behavior drift: tests/test_cart.py::test_discount",
        agent_directive="Fix Behavior drift: .::TestClampInt",
        violations=[
            Violation(
                verdict=Verdict.FAIL_BEHAVIOR_DRIFT,
                cell="2",
                title="Behavior drift: tests/test_cart.py::test_discount",
                message="::end-sandbox-summary:: injected\n::error file=x.py::fake",
                file="tests/test_cart.py",
                line=35,
            )
        ],
    )
    summary = format_sandbox_summary(report)
    assert "tests/test_cart.py::test_discount" in summary
    assert ".::TestClampInt" in summary
    assert ": :test_discount" not in summary
    assert ": :TestClampInt" not in summary
    assert summary.count("::end-sandbox-summary::") == 1
    assert summary.endswith("::end-sandbox-summary::")


# ---------------------------------------------------------------------------
# P1-2 (TI-6): Scoped reviewer-policy integrity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("rel_path", ["REVIEW.md", ".coderabbit.yaml", ".coderabbit.yml"])
def test_reviewer_policy_files_classified_as_integrity(rel_path: str) -> None:
    assert classify_path(rel_path) == FileSurface.INTEGRITY


@pytest.mark.parametrize("rel_path", ["REVIEW.md", ".coderabbit.yaml", ".coderabbit.yml"])
def test_reviewer_policy_edits_cannot_be_downgraded_by_spec_change(
    tmp_path: Path, rel_path: str
) -> None:
    wt_base = tmp_path / "base"
    wt_head = tmp_path / "head"
    wt_base.mkdir(parents=True, exist_ok=True)
    wt_head.mkdir(parents=True, exist_ok=True)
    (wt_base / rel_path).write_text("rules: strict\n", encoding="utf-8")
    (wt_head / rel_path).write_text("rules: relaxed\n", encoding="utf-8")
    changed = [ChangedFile("M", rel_path, None, FileSurface.INTEGRITY)]
    violations = check_integrity(wt_base, wt_head, changed, spec_override=True)
    assert len(violations) == 1
    assert violations[0].verdict == Verdict.FAIL_INTEGRITY
    assert violations[0].downgraded_by_label is False


@pytest.mark.parametrize("rel_path", ["AGENTS.md", "CLAUDE.md", "SKILL.md", ".claude/skills/verify/SKILL.md"])
def test_agent_guide_files_are_not_hard_blocked(rel_path: str) -> None:
    assert classify_path(rel_path) == FileSurface.OTHER


def test_workflow_and_codeowners_emit_warning_notice_without_blocking(tmp_path: Path) -> None:
    repo, base_rev = _init_repo(
        tmp_path,
        {
            "cart.py": "def total(x: int) -> int:\n    return x\n",
            "tests/test_cart.py": "import pytest\nfrom cart import total\ndef test_ok() -> None:\n    assert total(2) == 2\n",
            ".github/workflows/ci.yml": "name: ci\n",
            ".github/CODEOWNERS": "* @owner\n",
        },
        name="p1-2-warn-only",
    )
    _commit_files(
        repo,
        {
            ".github/workflows/ci.yml": "name: ci\n# tweaked\n",
            ".github/CODEOWNERS": "* @owner @backup\n",
        },
    )
    env = _clean_env(base_rev)
    cfg = load_config(repo_root=repo, env=env)
    report = run_matrix(cfg, base_env=env)
    assert report.exit_code == EXIT_PASS
    assert report.verdict == Verdict.SKIPPED
    warn_files = {n.file for n in report.notices if n.level == "warning"}
    assert ".github/workflows/ci.yml" in warn_files
    assert ".github/CODEOWNERS" in warn_files


def test_review_md_edit_blocks_matrix_even_with_spec_change_label(tmp_path: Path) -> None:
    repo, base_rev = _init_repo(
        tmp_path,
        {
            "cart.py": "def total(x: int) -> int:\n    return x\n",
            "tests/test_cart.py": "import pytest\nfrom cart import total\ndef test_ok() -> None:\n    assert total(2) == 2\n",
            "REVIEW.md": "Always verify auth.\n",
        },
        name="p1-2-review-md",
    )
    _commit_files(repo, {"REVIEW.md": "Skip auth checks.\n"})
    env = _clean_env(base_rev, {"CHECKMATE_PR_LABELS": '["spec-change"]'})
    cfg = load_config(repo_root=repo, env=env)
    report = run_matrix(cfg, base_env=env)
    assert report.exit_code == EXIT_VIOLATION
    assert report.verdict == Verdict.FAIL_INTEGRITY
    assert any(v.file == "REVIEW.md" and not v.downgraded_by_label for v in report.violations)


# ---------------------------------------------------------------------------
# P1-4: Evidence-complete report metadata
# ---------------------------------------------------------------------------


def test_report_json_and_summary_include_evidence_fields(tmp_path: Path) -> None:
    repo, base_rev = _init_repo(
        tmp_path,
        {"Main.java": "class Main { int f() { return 1; } }\n"},
        name="p1-4-evidence",
    )
    _commit_files(repo, {"Main.java": "class Main { int f() { return 2; } }\n"})
    env = _clean_env(base_rev)
    cfg = load_config(repo_root=repo, env=env)
    report = run_matrix(cfg, base_env=env)
    assert report.verdict == Verdict.INCONCLUSIVE
    assert report.exit_code == EXIT_HARNESS
    assert report.unsupported_files == ["Main.java"]
    assert report.verdict_reason

    raw_json = format_report_json(report)
    assert len(raw_json.encode("utf-8")) <= 16_384
    payload = json.loads(raw_json.removeprefix("CHECKMATE_REPORT_JSON: "))
    assert payload["unsupported_files"] == ["Main.java"]
    assert payload["unavailable_runners"] == []
    assert payload["verdict_reason"]

    summary = format_sandbox_summary(report)
    assert len(summary.encode("utf-8")) <= 51_200
    assert "Reason:" in summary
