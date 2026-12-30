"""Exercise the standalone exporter without importing candidate code."""

import json
from pathlib import Path
import subprocess
import sys


def export(findings, omitted=0):
    report = {
        "head_rev": "a" * 40, "base_rev": "b" * 40, "verdict": "BEHAVIOR_DRIFT",
        "exit_code": 1, "violations": findings, "violations_truncated_count": omitted,
        "approval": {"candidate_rev": "c" * 40},
    }
    proc = subprocess.run(
        [sys.executable, str(Path(__file__).parents[1] / "scripts/export_sarif.py"),
         "--run-id", "0d292f12-a56e-4212-938b-e2d92e178d9c"],
        input=json.dumps(report), text=True, capture_output=True, timeout=10,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["version"] == "2.1.0"
    return data["runs"][0]


def finding(path, line=None):
    return {
        "file": path, "line": line, "verdict": "BEHAVIOR_DRIFT", "cell": "2",
        "title": "Changed contract", "message": "Expected 1", "test_id": "case",
        "downgraded_by_label": False,
    }


def test_export_preserves_identity_and_locations():
    run = export([finding("src/a #.py", 7), finding("src/b.py")])
    assert run["properties"]["head_rev"] == "a" * 40
    assert run["properties"]["candidate_rev"] == "c" * 40
    first, second = run["results"]
    loc = first["locations"][0]["physicalLocation"]
    assert loc["artifactLocation"]["uri"] == "src/a%20%23.py"
    assert loc["region"] == {"startLine": 7}
    assert "region" not in second["locations"][0]["physicalLocation"]
    moved = export([finding("src/a #.py", 8)])["results"][0]
    assert first["partialFingerprints"] == moved["partialFingerprints"]


def test_export_keeps_unmapped_findings_and_counts_omissions():
    items = [finding(p) for p in ("../outside", "/abs", "C:/drive", "<repo>", None)]
    items[0]["downgraded_by_label"] = True
    run = export(items + [finding("a.py")] * 46, omitted=2)
    assert len(run["results"]) == 50
    assert run["properties"]["omitted"] == 3
    assert run["properties"]["exit_code"] == 1
    assert run["results"][0]["level"] == "warning"
    assert all("locations" not in result for result in run["results"][:5])
