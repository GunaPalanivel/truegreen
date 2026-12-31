"""Compare a reviewed upgrade manifest with Git blobs and live presubmit evidence.

Run from a trusted checkout. This command has no merge or approval operation.
"""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import quote
from uuid import UUID


CHECK = ".chainguard/ci/truegreen.yaml"
BUNDLES = [f"presets/v2/{name}/truegreen.yaml" for name in ("python", "single-file", "go", "node")]


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def read(*args):
    return subprocess.check_output(args, timeout=90)


def select_report(log, tested):
    reports = []
    for line in log.splitlines():
        if line.startswith("CHECKMATE_REPORT_JSON: "):
            report = json.loads(line.split(": ", 1)[1])
            if report["head_rev"] == tested:
                reports.append(report)
    require(len(reports) == 1, "missing or ambiguous tested merge report")
    return reports[0]


def check_findings(report, tests):
    require(report["exit_code"] == 1 and report["verdict"] == "HARNESS_INTEGRITY_VIOLATION",
            "unexpected checker outcome")
    require(not report.get("violations_truncated_count") and not report.get("cells_truncated_count"),
            "incomplete evidence")
    expected = [("4", "HARNESS_INTEGRITY_VIOLATION", CHECK, None)]
    expected.extend(("2", "BEHAVIOR_DRIFT", test.split("::")[0], test) for test in tests)
    actual = [(v["cell"], v["verdict"], v["file"], v["test_id"]) for v in report["violations"]]
    require(Counter(actual) == Counter(expected), "unexpected or missing findings")
    cells = {c["cell"]: c for c in report["cells"]}
    require(len(report["cells"]) == 5 and set(cells) == {"1", "2", "2b", "3", "4"},
            "incomplete or duplicate matrix cells")
    require(all(cells[key]["status"] == "PASS" for key in ("1", "2b", "3")),
            "baseline, bypass or regression check failed")
    require(cells["2"]["failed"] == len(tests) and
            cells["2"]["status"] == ("FAIL" if tests else "PASS"), "unmatched behavior drift")
    require(cells["4"]["status"] == "FAIL" and cells["4"]["passed"] > 0 and cells["4"]["failed"] == 0,
            "candidate tests missing or failing")


def verify_bundles(head, generator):
    require(read("git", "show", f"{head}:scripts/bundle.py") == generator,
            "generator differs from reviewed copy")
    protected = read("git", "ls-tree", "-r", head, CHECK, *BUNDLES, "scripts/bundle.py", "src/truegreen")
    require(all(line.startswith(b"100644 blob ") for line in protected.splitlines()),
            "unexpected generator, bundle or source file mode")
    paths = read("git", "ls-tree", "-r", "--name-only", head, ".chainguard").decode().splitlines()
    require(paths == [CHECK], "unexpected Check configuration")
    require(read("git", "show", f"{head}:{CHECK}") == read("git", "show", f"{head}:{BUNDLES[0]}"),
            "installed Check differs from the Python release")
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        script = root / "scripts/bundle.py"
        script.parent.mkdir()
        script.write_bytes(generator)
        files = read("git", "ls-tree", "-r", "--name-only", head, "src/truegreen")
        for name in files.decode().splitlines():
            require(re.fullmatch(r"src/truegreen/(adapters/)?[a-zA-Z0-9_]+\.py", name),
                    f"unexpected source path {name}")
            target = root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(read("git", "show", f"{head}:{name}"))
        read(sys.executable, "-I", "-S", str(script))
        for name in BUNDLES:
            rendered = (root / name).read_bytes()
            require(rendered == read("git", "show", f"{head}:{name}"), f"bundle mismatch {name}")
            read("chainctl", "checks", "validate", str(root / name))
            print(name, hashlib.sha256(rendered).hexdigest())


def check_review(reviews, reviewer_id, author_id, head):
    """Return the selected human's latest effective approval for this commit."""
    require(type(reviewer_id) is int and reviewer_id > 0 and reviewer_id != author_id,
            "select a reviewer other than the PR author")
    decisions = [
        row for row in reviews
        if (row.get("user") or {}).get("id") == reviewer_id
        and row["state"] not in {"COMMENTED", "PENDING"}
    ]
    require(decisions, "no decision from the selected reviewer")
    latest = max(decisions, key=lambda row: (row["submitted_at"], row["id"]))
    require(latest["user"]["type"] == "User" and latest["state"] == "APPROVED"
            and latest["commit_id"] == head, "no current independent approval for this commit")
    return latest["id"]


PRESUBMIT = "Chainguard Checks (presubmit)"
CHAINGUARD_APP = 210473


def check_presubmit(rules, checks, head, run_name):
    """Bind the hosted evidence to the active main rule and GitHub's latest check."""
    require(any(item["context"] == PRESUBMIT and item.get("integration_id") == CHAINGUARD_APP
                for rule in rules if rule["type"] == "required_status_checks"
                for item in rule["parameters"]["required_status_checks"]),
            "main does not require the Chainguard app presubmit")
    require(len(checks) == 1, "missing or ambiguous GitHub presubmit")
    check = checks[0]
    require(check["name"] == PRESUBMIT and check["app"]["id"] == CHAINGUARD_APP
            and check["head_sha"] == head and check["status"] == "completed"
            and check["conclusion"] == "failure", "unexpected GitHub presubmit")
    external = json.loads(check["external_id"])
    require(isinstance(external, dict) and external.get("trigger") == "presubmit"
            and external.get("run") == run_name, "GitHub points to a different Chainguard run")


def verify(plan, generator, reviewer_id=None):
    repo, number = plan["repository"], int(plan["pr"])
    base, head = plan["base"], plan["candidate"]
    run_id = str(UUID(plan["run"]))
    require(hashlib.sha256(generator).hexdigest() == plan["generator_sha256"],
            "unreviewed generator")

    def current():
        pr = json.loads(read("gh", "api", f"repos/{repo}/pulls/{number}"))
        require(pr["state"] == "open" and pr["base"]["ref"] == "main" and
                pr["base"]["sha"] == base and pr["head"]["sha"] == head, "stale upgrade plan")
        merge = pr["merge_commit_sha"]
        commit = json.loads(read("gh", "api", f"repos/{repo}/git/commits/{merge}"))
        require(commit["tree"]["sha"] == plan["tree"], "merge tree changed")

        rules = json.loads(read("gh", "api", f"repos/{repo}/rules/branches/main"))
        checks = json.loads(read("gh", "api", f"repos/{repo}/commits/{head}/check-runs"
                                 f"?filter=latest&app_id={CHAINGUARD_APP}&check_name={quote(PRESUBMIT)}"))
        require(checks["total_count"] == 1, "expected one current GitHub presubmit")
        check_presubmit(rules, checks["check_runs"], head, run["name"])
        return pr["user"]["id"]

    require(read("git", "rev-parse", head + "^{tree}").decode().strip() == plan["tree"],
            "candidate tree differs from tested tree")
    info = json.loads(read("chainctl", "checks", "describe", run_id, "-o", "json"))
    run = info["run"]
    src = run["sourceContext"]
    require(run["name"].endswith("/runs/" + run_id) and src["repository"] == "github.com/" + repo
            and int(src["github"]["pullRequest"]) == number and src["baseRevision"] == base
            and run["trustedRevision"] == base and run["githubHeadRevision"] == head
            and run["githubMergeTree"] == plan["tree"], "hosted run mismatch")
    author = current()
    jobs = [j for w in info["workflow_runs"] if w["workflow"] == "truegreen"
            for j in w["jobs"] if j["name"] == "maker-checker"]
    require(len(jobs) == 1 and jobs[0]["phase"] == "DONE" and int(jobs[0]["exitCode"]) == 1,
            "missing or unexpected maker-checker outcome")
    log = read("chainctl", "checks", "logs", run_id, "--check", "maker-checker").decode()
    report = select_report(log, src["revision"])
    require(report["base_rev"] == base and report["approval"]["candidate_rev"] == head,
            "report revision mismatch")
    check_findings(report, plan["changed_tests"])
    verify_bundles(head, generator)
    require(current() == author, "PR author changed")
    if reviewer_id is None:
        print(f"Evidence matched {head} on {base}. Presubmit still failed. No approval granted.")
        return
    pages = json.loads(read("gh", "api", "--paginate", "--slurp",
                            f"repos/{repo}/pulls/{number}/reviews?per_page=100"))
    review = check_review([row for page in pages for row in page], reviewer_id, author, head)
    require(current() == author, "PR changed during review verification")
    print(f"Evidence and independent review matched {head} on {base}. Presubmit still failed.")
    print(f"https://github.com/{repo}/pull/{number}#pullrequestreview-{review}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("reviewed_generator", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--reviewer-id", type=int, help="trusted GitHub account ID chosen outside the PR")
    mode.add_argument("--evidence-only", action="store_true", help="skip review lookup for diagnosis")
    args = parser.parse_args()
    try:
        verify(json.loads(args.manifest.read_bytes()), args.reviewed_generator.read_bytes(), args.reviewer_id)
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(f"Upgrade evidence rejected: {exc}")
