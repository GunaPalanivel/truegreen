"""Upgrade evidence checks run without credentials or a candidate checkout."""
import runpy
import subprocess
import sys
from pathlib import Path

import pytest


def load_verifier():
    path = Path(__file__).parents[1] / "scripts/verify_upgrade.py"
    assert path.is_file()
    return runpy.run_path(str(path))


def test_migration_matches_exact_findings():
    verifier = load_verifier()
    finding = dict(cell="2", verdict="BEHAVIOR_DRIFT", test_id="a::test_b", file="a")
    protected = dict(cell="4", verdict="HARNESS_INTEGRITY_VIOLATION",
                     test_id=None, file=".chainguard/ci/truegreen.yaml")
    report = dict(exit_code=1, verdict="HARNESS_INTEGRITY_VIOLATION",
                  violations=[protected, finding], cells=[
                      dict(cell="1", status="PASS"), dict(cell="2", status="FAIL", failed=1),
                      dict(cell="2b", status="PASS"), dict(cell="3", status="PASS"),
                      dict(cell="4", passed=10, failed=0, skipped=0, status="FAIL")])
    check = verifier["check_findings"]
    check(report, ["a::test_b"])
    for changes in [
        dict(violations_truncated_count=1),
        dict(violations=[protected, finding, finding]),
        dict(violations=[protected, dict(finding, test_id="a::test_c")]),
        dict(violations=[dict(protected, file=".github/workflows/build.yml"), finding]),
        dict(cells=[]), dict(exit_code=2),
        dict(cells=report["cells"][1:]),
        dict(cells=report["cells"] + report["cells"][-1:]),
    ]:
        with pytest.raises(ValueError):
            check({**report, **changes}, ["a::test_b"])


def test_report_requires_unique_tested_merge():
    verifier = load_verifier()
    select = verifier["select_report"]
    nested = 'CHECKMATE_REPORT_JSON: {"head_rev":"nested"}'
    outer = 'CHECKMATE_REPORT_JSON: {"head_rev":"tested"}'
    assert select(nested + "\n" + outer, "tested")["head_rev"] == "tested"
    for log in [nested, outer + "\n" + outer]:
        with pytest.raises(ValueError):
            select(log, "tested")


def review_policy(tmp_path):
    # A caller must explicitly choose a mode before any manifest is opened.
    script = Path(__file__).parents[1] / "scripts/verify_upgrade.py"
    command = [sys.executable, "-I", str(script), str(tmp_path / "missing.json"),
               str(tmp_path / "missing.py")]
    omitted = subprocess.run(command, capture_output=True, text=True, timeout=15)
    assert omitted.returncode == 2, omitted.stderr
    assert "--reviewer-id" in omitted.stderr and "--evidence-only" in omitted.stderr
    conflict = subprocess.run(command + ["--reviewer-id", "2", "--evidence-only"],
                              capture_output=True, text=True, timeout=15)
    assert conflict.returncode == 2, conflict.stderr
    assert "not allowed with argument" in conflict.stderr
    return load_verifier()["check_review"]


def test_review_pins_reviewer_commit_and_independence(tmp_path):
    check = review_policy(tmp_path)
    head = "a" * 40
    review = dict(id=11, user=dict(id=2, type="User"), state="APPROVED",
                  commit_id=head, submitted_at="2026-12-30T10:00:00Z")
    assert check([review], 2, 1, head) == 11
    for reviewer, author, rows in [
        (2, 1, []), (2, 2, [review]), (3, 1, [review]),
        (2, 1, [dict(review, commit_id="b" * 40)]),
        (2, 1, [dict(review, user=dict(id=2, type="Bot"))]),
        (2, 1, [dict(review, state="DISMISSED")]),
        (2, 1, [dict(review, state="COMMENTED")]),
    ]:
        with pytest.raises(ValueError):
            check(rows, reviewer, author, head)


def test_review_uses_latest_decision(tmp_path):
    check = review_policy(tmp_path)
    head = "a" * 40
    original = dict(id=20, user=dict(id=9, type="User"), state="APPROVED",
                    commit_id=head, submitted_at="2026-12-30T10:00:00Z")
    later = dict(original, id=10, submitted_at="2026-12-30T10:05:00Z")
    for state in ("CHANGES_REQUESTED", "DISMISSED"):
        with pytest.raises(ValueError):
            check([dict(later, state=state), original], 9, 1, head)
    assert check([original, dict(later, state="COMMENTED")], 9, 1, head) == 20


def test_upgrade_requires_current_app_check():
    verifier = load_verifier()
    assert "check_presubmit" in verifier
    check = verifier["check_presubmit"]
    name = "Chainguard Checks (presubmit)"
    required = dict(context=name, integration_id=210473)
    rules = [dict(type="required_status_checks", parameters=dict(required_status_checks=[required]))]
    run = "instances/org/runs/uuid"
    item = dict(name=name, app=dict(id=210473), head_sha="head", status="completed",
                conclusion="failure", external_id='{"trigger":"presubmit","run":"instances/org/runs/uuid"}')
    check(rules, [item], "head", run)
    for active, rows in [
        ([], [item]), (rules, []), (rules, [item, item]),
        (rules, [dict(item, app=dict(id=1))]), (rules, [dict(item, name="other")]),
        (rules, [dict(item, head_sha="old")]), (rules, [dict(item, status="queued")]),
        (rules, [dict(item, conclusion="success")]), (rules, [dict(item, external_id="{}")]),
        (rules, [dict(item, external_id=item["external_id"].replace("org", "elsewhere"))]),
    ]:
        with pytest.raises(ValueError):
            check(active, rows, "head", run)
