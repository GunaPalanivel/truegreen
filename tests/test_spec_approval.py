"""Exact-candidate approval controls using real local Git histories."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess

import pytest

from truegreen.config import load_config
from truegreen.matrix import run_matrix
from truegreen.models import EXIT_PASS, EXIT_VIOLATION


_RECORD = ".chainguard/truegreen-approval.json"


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", *args], cwd=repo, text=True, encoding="utf-8", stderr=subprocess.PIPE
    ).strip()


def _commit(repo: Path, files: dict[str, str], message: str) -> str:
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
    _git(repo, "add", "--", *files)
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _record(candidate: str) -> str:
    return json.dumps({
        "version": 1,
        "candidate_rev": candidate,
        "reviewer": "reviewer",
        "review_url": "https://github.com/example/proof/pull/1#pullrequestreview-1",
    })


def _history(tmp_path: Path, record_state: str) -> tuple[Path, str, str, str]:
    repo = tmp_path / "approval"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Fixture Author")
    _git(repo, "config", "user.email", "fixture@example.test")
    _git(repo, "config", "core.autocrlf", "false")
    original = _commit(repo, {
        "cart.py": "def total():\n    return 5\n",
        "tests/test_cart.py": "from cart import total\ndef test_total():\n    assert total() == 5\n",
    }, "base")
    _git(repo, "checkout", "-b", "candidate")
    changes = {
        "cart.py": "def total():\n    return 6\n",
        "tests/test_cart.py": "from cart import total\ndef test_total():\n    assert total() == 6\n",
    }
    if record_state == "candidate_only":
        changes[_RECORD] = _record("0" * 40)
    candidate = _commit(repo, changes, "candidate contract")
    _git(repo, "checkout", "-b", "protected", original)
    base = original
    if record_state in {"approved", "stale", "invalid", "duplicate"}:
        content = _record(candidate if record_state != "stale" else original)
        if record_state == "invalid":
            content = '{"version": true}'
        elif record_state == "duplicate":
            content = content[:-1] + ',"candidate_rev":"' + original + '"}'
        base = _commit(repo, {_RECORD: content}, "protected approval fixture")
    _git(repo, "merge", "--no-ff", "--no-edit", "candidate")
    return repo, base, candidate, _git(repo, "rev-parse", "HEAD")


def _env(base: str, requested: bool = True) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("CHECKMATE_", "CHAINGUARD_", "CG_"))}
    env.update({
        "CHAINGUARD_BASE_REVISION": base,
        "CHECKMATE_HEAD_REF": "HEAD",
        "CHECKMATE_PR_NUMBER": "1",
        "CHECKMATE_PR_LABELS": '["spec-change"]' if requested else "[]",
    })
    return env


@pytest.mark.parametrize("record_state", ["missing", "candidate_only", "stale", "invalid", "duplicate"])
def test_label_does_not_authorize_without_matching_base_record(
    tmp_path: Path, record_state: str
) -> None:
    repo, base, _, _ = _history(tmp_path, record_state)
    env = _env(base)
    report = run_matrix(load_config(repo, env), base_env=env)
    assert report.exit_code == EXIT_VIOLATION
    assert report.violations
    assert not any(v.downgraded_by_label for v in report.violations)


def test_protected_base_record_authorizes_exact_pr_commit(tmp_path: Path) -> None:
    repo, base, candidate, merge = _history(tmp_path, "approved")
    env = _env(base)
    report = run_matrix(load_config(repo, env), base_env=env)
    assert report.exit_code == EXIT_PASS
    assert any(v.downgraded_by_label for v in report.violations)
    assert report.base_rev == base
    assert report.head_rev == merge
    assert report.approval.candidate_rev == candidate
    assert report.approval.status == "approved"


def test_matching_record_without_request_does_not_override(tmp_path: Path) -> None:
    repo, base, _, _ = _history(tmp_path, "approved")
    env = _env(base, requested=False)
    report = run_matrix(load_config(repo, env), base_env=env)
    assert report.exit_code == EXIT_VIOLATION
    assert not any(v.downgraded_by_label for v in report.violations)


def test_new_push_invalidates_previous_approval(tmp_path: Path) -> None:
    from truegreen.approval import read_spec_approval

    repo, base, candidate, _ = _history(tmp_path, "approved")
    _git(repo, "checkout", "candidate")
    new_candidate = _commit(repo, {"README.md": "follow-up\n"}, "new push")
    _git(repo, "checkout", "-B", "protected", base)
    _git(repo, "merge", "--no-ff", "--no-edit", "candidate")
    merge = _git(repo, "rev-parse", "HEAD")
    env = _env(base)
    approval = read_spec_approval(repo, base, merge, True, "1", tmp_path, env)
    assert candidate != new_candidate
    assert approval.status == "stale"
    assert approval.candidate_rev == new_candidate


@pytest.mark.parametrize("content", ["[]", "null", '{"version":NaN}', "x" * 8193, "[" * 3000 + "0" + "]" * 3000], ids=["array", "null", "nan", "oversized", "nested"])
def test_invalid_base_record_fails_closed(tmp_path: Path, content: str) -> None:
    from truegreen.approval import read_spec_approval

    repo, _, _, _ = _history(tmp_path, "missing")
    base = _commit(repo, {_RECORD: content}, "malformed base fixture")
    env = _env(base)
    approval = read_spec_approval(repo, base, base, True, "", tmp_path, env)
    assert approval.status == "invalid"


def test_wrong_base_or_nonmerge_cannot_claim_pr_identity(tmp_path: Path) -> None:
    from truegreen.approval import read_spec_approval

    repo, base, candidate, merge = _history(tmp_path, "approved")
    env = _env(base)
    for selected_base, tested in ((candidate, merge), (base, candidate)):
        approval = read_spec_approval(repo, selected_base, tested, True, "1", tmp_path, env)
        assert approval.status == "invalid"
        assert approval.candidate_rev == ""


def test_candidate_approval_record_is_a_protected_policy_edit() -> None:
    from truegreen.git_ops import classify_path
    from truegreen.models import FileSurface

    assert classify_path(_RECORD) == FileSurface.INTEGRITY


def test_direct_candidate_cannot_delete_its_protected_approval(tmp_path: Path) -> None:
    repo, base, candidate, _ = _history(tmp_path, "approved")
    env = _env(base)
    env.pop("CHECKMATE_PR_NUMBER")
    env["CHECKMATE_HEAD_REF"] = candidate
    report = run_matrix(load_config(repo, env), base_env=env)
    assert report.approval.status == "approved"
    assert report.exit_code == EXIT_VIOLATION
    assert any(v.file == _RECORD and not v.downgraded_by_label for v in report.violations)


@pytest.mark.parametrize("change", ["equal", "docs", "unsupported"])
def test_early_reports_preserve_approval_decision(tmp_path: Path, change: str) -> None:
    repo, base, _, _ = _history(tmp_path, "approved")
    _git(repo, "checkout", "-b", "early-report", base)
    if change != "equal":
        _commit(repo, {"README.md" if change == "docs" else "Main.java": "class Main {}\n"}, "early report")
    env = _env(base, requested=False)
    env.pop("CHECKMATE_PR_NUMBER")
    report = run_matrix(load_config(repo, env), base_env=env)
    assert report.approval is not None
    assert report.approval.status == "not_requested"
    assert report.approval.policy_rev == base


def test_renaming_approval_out_of_policy_directory_stays_protected(tmp_path: Path) -> None:
    from truegreen.git_ops import get_changed_files
    from truegreen.integrity import check_integrity
    from truegreen.models import FileSurface

    repo, _, _, merge = _history(tmp_path, "approved")
    _git(repo, "mv", _RECORD, "approval-notes.json")
    _git(repo, "commit", "-m", "move approval fixture")
    changes = get_changed_files(repo, merge, "HEAD")
    assert len(changes) == 1
    assert changes[0].old_path == _RECORD
    assert changes[0].surface == FileSurface.INTEGRITY
    violations = check_integrity(repo, repo, changes, spec_override=True)
    assert len(violations) == 1
    assert not violations[0].downgraded_by_label


def test_report_defaults_to_no_approval_decision() -> None:
    from truegreen.models import MatrixReport, Verdict

    report = MatrixReport(Verdict.PASS, EXIT_PASS, "base", "candidate")
    assert hasattr(report, "approval")
    assert report.approval is None


@pytest.mark.parametrize("case", [
    "new", "replace", "no_opt_in", "mixed", "malformed", "wrong_repo",
    "same_pr", "self_enable", "wrong_reviewer", "requested",
])
def test_separate_record_review(tmp_path: Path, case: str) -> None:
    repo, original, candidate, _ = _history(tmp_path, "missing")
    _git(repo, "checkout", "--detach", original)
    policy = ".chainguard/truegreen-record-review"
    setup = {policy: "example/proof @reviewer\n"}
    if case == "replace":
        setup[_RECORD] = _record(original)
    base = original if case in {"no_opt_in", "self_enable"} else _commit(repo, setup, "opt in")
    data = json.loads(_record(candidate))
    if case == "wrong_repo":
        data["review_url"] = data["review_url"].replace("example/", "other/")
    if case == "wrong_reviewer":
        data["reviewer"] = "someone"
    files = {_RECORD: "{" if case == "malformed" else json.dumps(data)}
    if case == "mixed":
        files["README.md"] = "additional change"
    if case == "self_enable":
        files.update(setup)
    record_commit = _commit(repo, files, "propose record")
    _git(repo, "checkout", "--detach", base)
    _git(repo, "merge", "--no-ff", "--no-edit", record_commit)
    env = _env(base, requested=case == "requested")
    env["CHECKMATE_PR_NUMBER"] = "1" if case == "same_pr" else "2"
    report = run_matrix(load_config(repo, env), base_env=env)
    if case in {"new", "replace"}:
        assert report.exit_code == EXIT_PASS
        assert report.verdict.value == "SKIPPED"
        assert not report.dynamic_skip_checked
        assert report.approval.status == "not_requested"
        assert "independent" in report.verdict_reason
    else:
        assert report.exit_code == EXIT_VIOLATION
        assert any(v.file == _RECORD for v in report.violations)


def test_weakened_failing_contract_stops_before_reverse_run(tmp_path: Path) -> None:
    repo, _, _, _ = _history(tmp_path, "missing")
    base = _commit(repo, {
        "tests/test_cart.py": "from cart import total\ndef test_total():\n    assert total() == 6\n    assert total() > 0\n",
    }, "original assertions")
    _commit(repo, {
        "cart.py": "def total():\n    return 7\n",
        "tests/test_cart.py": "from cart import total\ndef test_total():\n    assert total() > 0\n",
    }, "remove contract")
    env = _env(base, False)
    env.pop("CHECKMATE_PR_NUMBER")
    report = run_matrix(load_config(repo, env), base_env=env)
    assert report.exit_code == EXIT_VIOLATION
    cells = {cell.cell: cell for cell in report.cells}
    assert cells["3"].status == "SKIPPED"
    assert "weakened" in cells["3"].detail
    assert cells["4"].status == "PASS"


def test_split_test_reports_changed_assertion_subject(tmp_path: Path) -> None:
    repo, _, _, _ = _history(tmp_path, "missing")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "rm", "tests/test_cart.py")
    _commit(repo, {
        "tests/cart/test_total.py": "from cart import total\ndef test_total():\n    assert abs(total()) == 6\n",
    }, "move test and change subject")
    env = _env(base, False)
    env.pop("CHECKMATE_PR_NUMBER")
    report = run_matrix(load_config(repo, env), base_env=env)
    assert report.exit_code == EXIT_VIOLATION
    assert any("test_total" in n.title and "total()" in n.message
               and "abs(total())" in n.message for n in report.notices)
