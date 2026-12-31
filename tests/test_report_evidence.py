"""Selection, exclusion, and truncation receipts in the matrix report."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess

from truegreen.config import load_config
from truegreen.matrix import run_matrix
from truegreen.models import CellSummary, MatrixReport, Verdict
from truegreen.reporter import format_report_json


def _payload(report: MatrixReport) -> dict:
    raw = format_report_json(report)
    assert len(raw.encode("utf-8")) <= 16_384
    return json.loads(raw.removeprefix("CHECKMATE_REPORT_JSON: "))


def test_report_preserves_revision_binding_when_lists_overflow() -> None:
    report = MatrixReport(
        Verdict.PASS, 0, "a" * 40, "b" * 40,
        runners=["runner" * 40] * 1000,
        agent_directive="Verified fixture outcome",
    )
    payload = _payload(report)
    assert {"base_rev", "head_rev", "runners_truncated_count"} <= payload.keys()
    assert payload["base_rev"] == report.base_rev
    assert payload["head_rev"] == report.head_rev
    assert payload["runners_truncated_count"] == 1000 - len(payload["runners"])
    assert payload["verdict_reason"]


def test_report_accounts_for_omitted_cell_ids() -> None:
    ids = ["pytest:tests/test_app.py::test_case_" + str(i) for i in range(200)]
    report = MatrixReport(Verdict.PASS, 0, "a" * 40, "b" * 40)
    cell = CellSummary("3", "PASS")
    assert hasattr(cell, "observed_test_ids")
    cell.observed_test_ids = ids
    cell.selected_targets = ["pytest:tests/test_app.py"]
    cell.excluded_test_ids = ids[:50]
    report.cells.append(cell)
    payload = _payload(report)
    cell = payload["cells"][0]
    assert cell["observed_test_count"] == 200
    assert len(cell["observed_test_ids"]) + cell["observed_test_ids_truncated_count"] == 200
    assert len(cell["excluded_test_ids"]) + cell["excluded_test_ids_truncated_count"] == 50
    assert cell["selected_targets"] == ["pytest:tests/test_app.py"]


def test_real_matrix_reports_selected_and_excluded_test_ids(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=repo, text=True, stderr=subprocess.PIPE).strip()
    git("init")
    git("config", "user.name", "Evidence fixture")
    git("config", "user.email", "fixture@example.test")
    (repo / "app.py").write_text("def value():\n    return 1\n", encoding="utf-8")
    tests = "from app import value\ndef test_current():\n    assert value() == 1\ndef test_preexisting():\n    assert False\n"
    (repo / "tests/test_app.py").write_text(tests, encoding="utf-8")
    git("add", "--", "app.py", "tests/test_app.py")
    git("commit", "-m", "base with known failure")
    base = git("rev-parse", "HEAD")
    (repo / "app.py").write_text("def value():\n    return 2\n", encoding="utf-8")
    (repo / "tests/test_app.py").write_text(tests.replace("value() == 1", "value() == 2"), encoding="utf-8")
    git("add", "--", "app.py", "tests/test_app.py")
    git("commit", "-m", "changed expectation")
    report = run_matrix(load_config(repo, {"CHAINGUARD_BASE_REVISION": base}))
    assert report.exit_code == 1
    payload = _payload(report)
    cells = {cell["cell"]: cell for cell in payload["cells"]}
    assert "observed_test_ids" in cells["1"]
    expected = "pytest:tests/test_app.py::test_current"
    preexisting = "pytest:tests/test_app.py::test_preexisting"
    assert expected in cells["1"]["observed_test_ids"]
    assert preexisting in cells["2"]["excluded_test_ids"]
    assert preexisting in cells["4"]["excluded_test_ids"]
    assert cells["3"]["selected_targets"] == ["pytest:tests/test_app.py"]
    assert cells["3"]["observed_test_ids"] == [expected]
