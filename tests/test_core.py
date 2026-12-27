"""Black-box unit tests for Step 2 core modules: models, config, and reporter."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile

import pytest

from truegreen.config import (
    TruegreenConfig,
    build_child_env,
    compute_cell_timeout,
    load_config,
)
from truegreen.models import (
    EXIT_HARNESS,
    EXIT_PASS,
    EXIT_VIOLATION,
    CellSummary,
    FailureKind,
    FileSurface,
    MatrixReport,
    Notice,
    TestResult as CoreTestResult,
    Verdict,
    Violation,
)
from truegreen.reporter import (
    emit_report,
    format_annotations,
    format_report_json,
    format_sandbox_summary,
    sanitize_annotation_prop,
    sanitize_annotation_text,
)


def _make_violation(idx: int, verdict: Verdict = Verdict.FAIL_BEHAVIOR_DRIFT, msg: str = "assertion failed") -> Violation:
    return Violation(
        verdict=verdict,
        cell="2",
        title=f"Failure {idx}",
        message=msg,
        file=f"tests/test_mod_{idx}.py",
        line=idx + 1,
        test_id=f"tests/test_mod_{idx}.py::test_case_{idx}",
    )


# ---------------------------------------------------------------------------
# models.py
# ---------------------------------------------------------------------------


def test_models_enums_and_exit_codes() -> None:
    assert EXIT_PASS == 0
    assert EXIT_VIOLATION == 1
    assert EXIT_HARNESS == 2

    assert {k.value for k in FailureKind} == {
        "assertion",
        "missing_symbol",
        "signature",
        "syntax",
        "infra",
        "other",
    }
    assert {v.value for v in Verdict} == {
        "PASS",
        "PASS_NEW_API",
        "SKIPPED",
        "BEHAVIOR_DRIFT",
        "TEST_TAMPER",
        "CONTRACT_BREAK",
        "RUBBER_STAMP_TEST",
        "TAUTOLOGICAL_TEST",
        "HARNESS_INTEGRITY_VIOLATION",
        "RUNTIME_BYPASS_RISK",
        "HEAD_BUILD_FAILED",
        "HARNESS_ERROR",
    }
    assert {s.value for s in FileSurface} == {"INTEGRITY", "TEST", "SRC", "OTHER"}


def test_models_dataclass_defaults_and_immutability() -> None:
    tr = CoreTestResult(test_id="tests/test_a.py::test_one", scope="test", status="passed")
    assert tr.failure_kind is None
    assert tr.message == ""
    assert tr.file is None
    assert tr.line is None
    assert tr.missing_symbol is None
    with pytest.raises(FrozenInstanceError):
        tr.status = "failed"  # type: ignore[misc]

    v = Violation(verdict=Verdict.FAIL_TEST_TAMPER, cell="2", title="Tamper", message="deleted test")
    assert v.file is None
    assert v.line is None
    assert v.test_id is None
    assert v.downgraded_by_label is False
    with pytest.raises(FrozenInstanceError):
        v.title = "Other"  # type: ignore[misc]

    n = Notice(level="notice", title="Info", message="baseline note")
    assert n.file is None
    assert n.line is None
    with pytest.raises(FrozenInstanceError):
        n.level = "warning"  # type: ignore[misc]

    cs = CellSummary(cell="1", status="PASS")
    assert cs.passed == 0
    assert cs.failed == 0
    assert cs.skipped == 0
    assert cs.detail == ""

    r1 = MatrixReport(verdict=Verdict.PASS, exit_code=EXIT_PASS, base_rev="abc", head_rev="def")
    r2 = MatrixReport(verdict=Verdict.PASS, exit_code=EXIT_PASS, base_rev="abc", head_rev="def")
    assert r1.runners == []
    assert r1.cells == []
    assert r1.violations == []
    assert r1.notices == []
    assert r1.baseline_pass_ids == []
    assert r1.baseline_fail_ids == []
    assert r1.new_api_ids == []
    assert r1.agent_directive == ""
    assert r1.dynamic_skip_checked is True

    r1.violations.append(v)
    r1.runners.append("pytest")
    assert r2.violations == []
    assert r2.runners == []


# ---------------------------------------------------------------------------
# config.py
# ---------------------------------------------------------------------------


def test_load_config_revisions_and_defaults(tmp_path: Path) -> None:
    cfg = load_config(repo_root=tmp_path, env={"CHAINGUARD_BASE_REVISION": "  deadbeef  "})
    assert isinstance(cfg, TruegreenConfig)
    assert cfg.repo_root == tmp_path
    assert cfg.base_rev == "deadbeef"
    assert cfg.head_rev == "HEAD"
    assert cfg.pr_labels == ()
    assert cfg.deadline_epoch is None

    cfg_empty_head = load_config(
        repo_root=tmp_path,
        env={"CHAINGUARD_BASE_REVISION": "abc123", "CHECKMATE_HEAD_REF": "   "},
    )
    assert cfg_empty_head.head_rev == "HEAD"

    cfg_custom_head = load_config(
        repo_root=tmp_path,
        env={"CHAINGUARD_BASE_REVISION": "abc123", "CHECKMATE_HEAD_REF": " refs/pull/42/head "},
    )
    assert cfg_custom_head.head_rev == "refs/pull/42/head"


@pytest.mark.parametrize(
    ("raw_labels", "expected"),
    [
        (None, ()),
        ("", ()),
        ("   ", ()),
        ('["spec-change", "bugfix"]', ("spec-change", "bugfix")),
        ("spec-change, docs , ci ", ("spec-change", "docs", "ci")),
        ("spec-change,,", ("spec-change",)),
        ('{"label": "spec-change"}', ()),
        ("null", ()),
        ("123", ()),
        ("[1, 2]", ()),
    ],
)
def test_load_config_pr_labels_parsing(tmp_path: Path, raw_labels: str | None, expected: tuple[str, ...]) -> None:
    env: dict[str, str] = {"CHAINGUARD_BASE_REVISION": "base1"}
    if raw_labels is not None:
        env["CHECKMATE_PR_LABELS"] = raw_labels
    cfg = load_config(repo_root=tmp_path, env=env)
    assert cfg.pr_labels == expected


@pytest.mark.parametrize(
    ("allow_label", "labels", "expected_active"),
    [
        ("spec-change", '["spec-change", "ci"]', True),
        ("custom-override", "foo, custom-override", True),
        ("spec-change", '["docs"]', False),
        ("", '["spec-change", ""]', False),
    ],
)
def test_load_config_spec_override_active(
    tmp_path: Path, allow_label: str, labels: str, expected_active: bool
) -> None:
    cfg = load_config(
        repo_root=tmp_path,
        env={
            "CHAINGUARD_BASE_REVISION": "base1",
            "CHECKMATE_ALLOW_SPEC_LABEL": allow_label,
            "CHECKMATE_PR_LABELS": labels,
        },
    )
    assert cfg.spec_override_active is expected_active


@pytest.mark.parametrize(
    ("raw_val", "expected"),
    [
        (None, True),
        ("true", True),
        ("TRUE", True),
        ("1", True),
        ("yes", True),
        ("false", False),
        ("FALSE", False),
        ("0", False),
        ("no", False),
    ],
)
def test_load_config_run_head_tests(tmp_path: Path, raw_val: str | None, expected: bool) -> None:
    env: dict[str, str] = {"CHAINGUARD_BASE_REVISION": "base1"}
    if raw_val is not None:
        env["CHECKMATE_RUN_HEAD_TESTS"] = raw_val
    cfg = load_config(repo_root=tmp_path, env=env)
    assert cfg.run_head_tests is expected


def test_load_config_tmpdir_fallback(tmp_path: Path) -> None:
    valid_dir = tmp_path / "custom_tmp"
    valid_dir.mkdir()
    cfg_valid = load_config(repo_root=tmp_path, env={"TMPDIR": str(valid_dir)})
    assert cfg_valid.tmp_root == valid_dir

    # Unset TMPDIR must resolve to a usable existing directory.
    cfg_unset = load_config(repo_root=tmp_path, env={})
    assert cfg_unset.tmp_root.is_dir()
    assert os.access(cfg_unset.tmp_root, os.W_OK)
    if os.name == "nt":
        assert cfg_unset.tmp_root == Path(tempfile.gettempdir())

    # Unusable TMPDIR (path under an existing regular file cannot be created as a dir on any OS).
    blocker_file = tmp_path / "not_a_dir"
    blocker_file.write_text("x", encoding="utf-8")
    cfg_file = load_config(repo_root=tmp_path, env={"TMPDIR": str(blocker_file)})
    assert cfg_file.tmp_root == Path(tempfile.gettempdir())

    cfg_uncreatable = load_config(repo_root=tmp_path, env={"TMPDIR": str(blocker_file / "sub")})
    assert cfg_uncreatable.tmp_root == Path(tempfile.gettempdir())

    # Explicit /var/tmp when unusable on host (e.g., Windows without /var/tmp).
    if not (Path("/var/tmp").is_dir() and os.access("/var/tmp", os.W_OK)):
        cfg_vartmp = load_config(repo_root=tmp_path, env={"TMPDIR": "/var/tmp"})
        assert cfg_vartmp.tmp_root == Path(tempfile.gettempdir())


@pytest.mark.parametrize(
    ("raw_deadline", "expected"),
    [
        (None, None),
        ("", None),
        ("not-a-timestamp", None),
        ("1735300000", 1735300000.0),
        ("1735300000.5", 1735300000.5),
        (
            "2026-12-27T14:00:00Z",
            datetime(2026, 12, 27, 14, 0, 0, tzinfo=timezone.utc).timestamp(),
        ),
        (
            "2026-12-27T14:00:00+00:00",
            datetime(2026, 12, 27, 14, 0, 0, tzinfo=timezone.utc).timestamp(),
        ),
    ],
)
def test_load_config_cg_deadline_parsing(
    tmp_path: Path, raw_deadline: str | None, expected: float | None
) -> None:
    env: dict[str, str] = {}
    if raw_deadline is not None:
        env["CG_DEADLINE"] = raw_deadline
    cfg = load_config(repo_root=tmp_path, env=env)
    if expected is None:
        assert cfg.deadline_epoch is None
    else:
        assert cfg.deadline_epoch == pytest.approx(expected)


@pytest.mark.parametrize(
    ("deadline_epoch", "remaining_cells", "now", "expected"),
    [
        (None, 4, 1000.0, 180),
        (5000.0, 2, 1000.0, 180),
        (1205.0, 4, 1000.0, 50),
        (1010.0, 4, 1000.0, 15),
        (900.0, 2, 1000.0, 15),
        (1105.0, 0, 1000.0, 100),
    ],
)
def test_compute_cell_timeout(
    deadline_epoch: float | None, remaining_cells: int, now: float, expected: int
) -> None:
    assert compute_cell_timeout(deadline_epoch, remaining_cells, now=now) == expected


def test_build_child_env_strips_checkmate_and_preserves_safe_vars(tmp_path: Path) -> None:
    base_env = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/home/runner",
        "SSL_CERT_FILE": "/etc/ssl/cert.pem",
        "GOPATH": "/go",
        "LANG": "C.UTF-8",
        "CHECKMATE_PR_LABELS": '["spec-change"]',
        "CHECKMATE_TEST_CMD": "pytest -q",
        "CHECKMATE_ALLOW_SPEC_LABEL": "spec-change",
        "CHECKMATE_RUN_HEAD_TESTS": "false",
        "CHECKMATE_CUSTOM_SECRET": "do-not-leak",
        "UNRELATED_SECRET": "secret-token",
    }
    child = build_child_env(base_env, tmp_path, extra={"PYTHONUTF8": "1"})

    assert child["TMPDIR"] == str(tmp_path)
    assert child["CI"] == "true"
    assert child["PATH"] == "/usr/bin:/bin"
    assert child["HOME"] == "/home/runner"
    assert child["SSL_CERT_FILE"] == "/etc/ssl/cert.pem"
    assert child["GOPATH"] == "/go"
    assert child["LANG"] == "C.UTF-8"
    assert child["PYTHONUTF8"] == "1"

    assert not any(k.startswith("CHECKMATE_") for k in child)
    assert "UNRELATED_SECRET" not in child


# ---------------------------------------------------------------------------
# reporter.py
# ---------------------------------------------------------------------------


def test_sanitize_annotation_text_and_prop() -> None:
    raw = "line1\r\nline2\rline3\n%0A%0a%0D%0d::error title=bad\x00\x07\x1b"
    cleaned_text = sanitize_annotation_text(raw)
    assert "\r" not in cleaned_text
    assert "\n" not in cleaned_text
    assert "%0A" not in cleaned_text
    assert "%0a" not in cleaned_text
    assert "%0D" not in cleaned_text
    assert "%0d" not in cleaned_text
    assert "::" not in cleaned_text
    assert all(ord(ch) >= 32 for ch in cleaned_text)

    raw_prop = "tests/a,b:c::d\r\n%0A%0d\x07.py"
    cleaned_prop = sanitize_annotation_prop(raw_prop)
    assert "," not in cleaned_prop
    assert ":" not in cleaned_prop
    assert "::" not in cleaned_prop
    assert "%2C" in cleaned_prop
    assert "%3A" in cleaned_prop
    assert "\r" not in cleaned_prop
    assert "\n" not in cleaned_prop
    assert "%0A" not in cleaned_prop
    assert "%0d" not in cleaned_prop
    assert all(ord(ch) >= 32 for ch in cleaned_prop)


def _split_annotation_tuple(pair: tuple[list[str], list[str]]) -> tuple[list[str], list[str]]:
    first, second = pair
    is_ann = lambda lines: any(
        line.startswith(("::error", "::warning", "::notice")) for line in lines
    )
    if is_ann(first) and not is_ann(second):
        return first, second
    if is_ann(second) and not is_ann(first):
        return second, first
    return first, second


def test_format_annotations_caps_at_50_and_orders_severity() -> None:
    violations = [_make_violation(i) for i in range(200)]
    notices = [
        Notice(level="notice", title="Note", message="just info"),
        Notice(level="warning", title="Warn", message="be careful"),
    ]
    report = MatrixReport(
        verdict=Verdict.FAIL_BEHAVIOR_DRIFT,
        exit_code=EXIT_VIOLATION,
        base_rev="base1",
        head_rev="head1",
        violations=violations,
        notices=notices,
    )
    capped, overflow = _split_annotation_tuple(format_annotations(report))

    assert len(capped) <= 50
    assert len(capped) == 50
    assert all(line.startswith(("::error", "::warning", "::notice")) for line in capped)
    assert len(overflow) >= 150
    assert all("::" not in line and not line.startswith("::") for line in overflow)

    # Small report with mixed levels: errors before warnings before notices.
    small_report = MatrixReport(
        verdict=Verdict.FAIL_BEHAVIOR_DRIFT,
        exit_code=EXIT_VIOLATION,
        base_rev="base1",
        head_rev="head1",
        violations=[_make_violation(1)],
        notices=[
            Notice(level="notice", title="N1", message="notice msg"),
            Notice(level="warning", title="W1", message="warn msg"),
        ],
    )
    small_capped, small_overflow = _split_annotation_tuple(format_annotations(small_report))
    assert small_overflow == []
    kinds = [line.split(" ", 1)[0].lstrip(":") for line in small_capped]
    assert kinds == ["error", "warning", "notice"]


def test_format_sandbox_summary_bounds_and_markers() -> None:
    huge_msg = ("drift-\u4e2d\u6587-" * 400)
    violations = [_make_violation(i, msg=huge_msg) for i in range(200)]
    report = MatrixReport(
        verdict=Verdict.FAIL_BEHAVIOR_DRIFT,
        exit_code=EXIT_VIOLATION,
        base_rev="base1",
        head_rev="head1",
        runners=["pytest", "go"],
        cells=[
            CellSummary(cell="1", status="PASS", passed=10),
            CellSummary(cell="2", status="FAIL", passed=8, failed=2),
            CellSummary(cell="3", status="PASS", passed=1),
            CellSummary(cell="4", status="PASS", passed=11),
        ],
        violations=violations,
    )
    summary = format_sandbox_summary(report)
    stripped = summary.strip()
    assert stripped.startswith("::sandbox-summary::")
    assert stripped.endswith("::end-sandbox-summary::")
    assert len(summary.encode("utf-8")) <= 51_200


def test_format_report_json_200_huge_violations_under_16kb() -> None:
    huge_msg = ("unicode-\u6d4b\u8bd5-" * 200)
    violations = [_make_violation(i, msg=huge_msg) for i in range(200)]
    report = MatrixReport(
        verdict=Verdict.FAIL_BEHAVIOR_DRIFT,
        exit_code=EXIT_VIOLATION,
        base_rev="base1",
        head_rev="head1",
        runners=["pytest"],
        cells=[CellSummary(cell="2", status="FAIL", passed=1, failed=200)],
        violations=violations,
        baseline_pass_ids=[f"tests/test_a.py::test_p_{i}" for i in range(60)],
        baseline_fail_ids=[f"tests/test_a.py::test_f_{i}" for i in range(60)],
        new_api_ids=[f"tests/test_a.py::test_n_{i}" for i in range(60)],
        agent_directive="Fix behavior drift without modifying existing tests.",
    )
    line = format_report_json(report).rstrip("\r\n")
    assert "\n" not in line
    assert "\r" not in line
    assert line.startswith("CHECKMATE_REPORT_JSON: ")
    assert len(line.encode("utf-8")) <= 16_384

    payload = json.loads(line.removeprefix("CHECKMATE_REPORT_JSON: "))
    assert payload["verdict"] == Verdict.FAIL_BEHAVIOR_DRIFT.value
    assert payload["exit_code"] == EXIT_VIOLATION
    assert payload["violations_truncated_count"] > 0
    assert any(k.endswith("_truncated_count") for k in payload)


def test_emit_report_stdout_ordering_and_final_1mib(capsys: pytest.CaptureFixture[str]) -> None:
    violations = [_make_violation(i, msg="bad behavior " * 10) for i in range(200)]
    report = MatrixReport(
        verdict=Verdict.FAIL_BEHAVIOR_DRIFT,
        exit_code=EXIT_VIOLATION,
        base_rev="base1",
        head_rev="head1",
        runners=["pytest"],
        cells=[CellSummary(cell="2", status="FAIL", passed=2, failed=200)],
        violations=violations,
        notices=[Notice(level="warning", title="W", message="warning detail")],
        agent_directive="Restore passing behavior on BASE tests.",
    )

    emit_report(report)
    out = capsys.readouterr().out
    lines = out.splitlines()

    ann_indices = [
        i for i, ln in enumerate(lines)
        if ln.startswith(("::error", "::warning", "::notice"))
    ]
    summary_start = next(i for i, ln in enumerate(lines) if ln.startswith("::sandbox-summary::"))
    summary_end = next(i for i, ln in enumerate(lines) if ln.startswith("::end-sandbox-summary::"))
    json_idx = next(i for i, ln in enumerate(lines) if ln.startswith("CHECKMATE_REPORT_JSON: "))

    assert 1 <= len(ann_indices) <= 50
    first_ann = ann_indices[0]
    last_ann = ann_indices[-1]

    # Overflow plain-text lines appear before capped :: annotations and have zero :: prefixes.
    assert first_ann > 0
    overflow_section = lines[:first_ann]
    assert any("Failure" in ln or "overflow" in ln.lower() for ln in overflow_section)
    assert all(not ln.startswith("::") for ln in overflow_section)

    # Ordering: overflow -> <=50 :: annotations -> sandbox summary -> JSON.
    assert last_ann < summary_start < summary_end < json_idx

    # All :: command lines fit within the final 1 MiB of stdout.
    out_bytes = out.encode("utf-8")
    tail_1mib = out_bytes[-1_048_576:].decode("utf-8", errors="ignore")
    all_cmd_lines = [ln for ln in lines if ln.startswith("::")]
    assert len(all_cmd_lines) >= len(ann_indices) + 2
    for ln in all_cmd_lines:
        assert ln in tail_1mib

    # Valid JSON tail <= 16 KiB.
    json_line = lines[json_idx]
    assert len(json_line.encode("utf-8")) <= 16_384
    parsed = json.loads(json_line.removeprefix("CHECKMATE_REPORT_JSON: "))
    assert parsed["verdict"] == Verdict.FAIL_BEHAVIOR_DRIFT.value


def test_emit_report_huge_annotations_stay_under_1mib(capsys: pytest.CaptureFixture[str]) -> None:
    huge_msg = "x" * 40_000
    violations = [_make_violation(i, msg=huge_msg) for i in range(60)]
    report = MatrixReport(
        verdict=Verdict.FAIL_BEHAVIOR_DRIFT,
        exit_code=EXIT_VIOLATION,
        base_rev="base1",
        head_rev="head1",
        runners=["pytest"],
        cells=[CellSummary(cell="2", status="FAIL", passed=0, failed=60)],
        violations=violations,
    )

    emit_report(report)
    out = capsys.readouterr().out
    lines = out.splitlines()

    first_ann_idx = next(
        i for i, ln in enumerate(lines)
        if ln.startswith(("::error", "::warning", "::notice"))
    )
    tail_block = "\n".join(lines[first_ann_idx:])
    tail_bytes = len(tail_block.encode("utf-8"))
    assert tail_bytes <= 1_048_576

    ann_lines = [ln for ln in lines if ln.startswith(("::error", "::warning", "::notice"))]
    assert len(ann_lines) == 50

    json_line = next(ln for ln in lines if ln.startswith("CHECKMATE_REPORT_JSON: "))
    assert len(json_line.encode("utf-8")) <= 16_384
    assert json.loads(json_line.removeprefix("CHECKMATE_REPORT_JSON: "))["verdict"] == Verdict.FAIL_BEHAVIOR_DRIFT.value
