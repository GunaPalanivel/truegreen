"""Convert one bounded TrueGreen JSON report on stdin to local SARIF."""

import argparse
import hashlib
import json
import sys
from urllib.parse import quote
from uuid import UUID


def location(path, line):
    if not path or any(ch in path for ch in ("\\", ":", "<", ">")):
        return None
    if any(part in ("", ".", "..") for part in path.split("/")) or not path.isprintable():
        return None
    physical = {"artifactLocation": {"uri": quote(path)}}
    if type(line) is int and line > 0:
        physical["region"] = {"startLine": line}
    return {"physicalLocation": physical}


def export(report, run_id):
    findings = report.get("violations", [])
    results = []
    for item in findings[:50]:
        rule = item["verdict"]
        path = item["file"]
        identity = [rule, item["cell"], path, item.get("test_id") or item["title"]]
        digest = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        result = {
            "ruleId": rule,
            "level": "warning" if item["downgraded_by_label"] else "error",
            "message": {"text": (item["title"] + "\n" + item["message"])[:1024]},
            "partialFingerprints": {"truegreen/v1": digest},
            "properties": {"cell": item["cell"]},
        }
        loc = location(path, item["line"])
        if loc:
            result["locations"] = [loc]
        results.append(result)

    properties = {k: report[k] for k in ("base_rev", "head_rev", "verdict", "exit_code")}
    if report.get("approval"):
        properties["candidate_rev"] = report["approval"]["candidate_rev"]
    properties["omitted"] = report.get("violations_truncated_count", 0) + len(findings) - len(results)
    return {
        "version": "2.1.0",
        "runs": [{
            "tool": {"driver": {"name": "TrueGreen"}},
            "automationDetails": {"id": f"truegreen/matrix/{run_id}"},
            "properties": properties,
            "results": results,
        }],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", type=UUID, required=True)
    args = parser.parse_args()
    raw = sys.stdin.buffer.read(16385)
    if len(raw) > 16384:
        parser.error("expected a bounded report of at most 16 KiB")
    try:
        output = export(json.loads(raw), args.run_id)
    except (ValueError, KeyError, AttributeError, TypeError) as exc:
        parser.error(f"invalid report: {exc}")
    print(json.dumps(output, allow_nan=False))
