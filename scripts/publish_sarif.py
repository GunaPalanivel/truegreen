"""Publish advisory SARIF only for an exact GitHub PR merge from a trusted host."""
import argparse
import base64
import gzip
import json
from pathlib import Path
import runpy
import subprocess
import sys
import time
from uuid import UUID

HERE = Path(__file__).resolve().parent
host = runpy.run_path(str(HERE / "pr_summary.py"))
require = host["require"]
export = runpy.run_path(str(HERE / "export_sarif.py"))["export"]


def check_ref(target, report, api):
    repo, pr, _, _ = target
    ref = api(f"repos/{repo}/git/ref/pull/{pr}/merge")
    require(ref["object"]["sha"] == report["head_rev"],
            "GitHub merge differs from the tested merge. No head substitution.")


def publish(target, report, api, refresh, sleep=time.sleep):
    repo, pr, uid, _ = target
    root = f"repos/{repo}/code-scanning"
    ref = f"refs/pull/{pr}/merge"
    commit = report["head_rev"]
    check_ref(target, report, api)
    require(isinstance(report.get("violations"), list), "missing findings")
    output = export(report, uid)
    run = output["runs"][0]
    require(not run["properties"]["omitted"] and all("locations" in r for r in run["results"]),
            "incomplete or unmapped results")
    raw = json.dumps(output, allow_nan=False).encode()
    payload = dict(commit_sha=commit, ref=ref, tool_name="TrueGreen", validate=True,
                   sarif=base64.b64encode(gzip.compress(raw, mtime=0)).decode())
    require(refresh() == report, "evidence changed")
    check_ref(target, report, api)
    response = api(root + "/sarifs", "POST", payload)
    sid = str(UUID(response["id"]))
    print(f"Submitted {sid}. Processing unconfirmed.", file=sys.stderr)
    for _ in range(12):
        status = api(f"{root}/sarifs/{sid}")["processing_status"]
        if status == "complete":
            break
        require(status == "pending", "processing failed")
        sleep(5)
    else:
        raise ValueError("processing still pending")
    analyses = api(f"{root}/analyses?sarif_id={sid}")
    require(len(analyses) == 1, "missing or ambiguous analysis")
    analysis = analyses[0]
    require(analysis["sarif_id"] == sid and analysis["commit_sha"] == commit
            and analysis["ref"] == ref and analysis["tool"]["name"] == "TrueGreen"
            and analysis["category"] == "truegreen/matrix" and not analysis.get("error"),
            "analysis readback mismatch")
    check_ref(target, report, api)
    return sid


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--preview", action="store_true")
    mode.add_argument("--publish", action="store_true")
    parser.add_argument("--repo")
    parser.add_argument("--pr", type=int)
    parser.add_argument("--run", type=UUID)
    parser.add_argument("--attempt", type=int)
    args = parser.parse_args()
    if not (args.preview or args.publish):
        return
    require(all((args.repo, args.pr, args.run, args.attempt)), "missing target")
    target = args.repo, args.pr, str(args.run), args.attempt

    def refresh():
        return host["evidence"](*target)[2]

    report = refresh()
    if args.preview:
        check_ref(target, report, host["github"])
        print("Current PR merge matches the tested commit. No upload attempted.")
        return
    sid = publish(target, report, host["github"], refresh)
    print(f"Verified analysis for {report['head_rev']} from upload {sid}.")


if __name__ == "__main__":
    try:
        main()
    except host["StaleEvidence"] as exc:
        sys.exit(str(exc))
    except (KeyError, ValueError, AttributeError, TypeError, OSError, RecursionError,
            subprocess.SubprocessError) as exc:
        if type(exc) is ValueError and str(exc).startswith("GitHub merge differs"):
            sys.exit(str(exc))
        sys.exit("SARIF unverified. Check the run, merge and upload status before retrying.")
