"""Preview or update one advisory PR comment from a trusted host outside the guest."""
import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote
from uuid import UUID

MARKER = "<!-- truegreen:pr-summary:v1 -->"
CHECK = "Chainguard Checks (presubmit)"
APP = 210473
VERDICTS = {
    0: {"PASS", "PASS_NEW_API", "SKIPPED"},
    1: {"BEHAVIOR_DRIFT", "TEST_TAMPER", "CONTRACT_BREAK", "RUBBER_STAMP_TEST",
        "TAUTOLOGICAL_TEST", "HARNESS_INTEGRITY_VIOLATION", "RUNTIME_BYPASS_RISK",
        "HEAD_BUILD_FAILED"},
    2: {"INCONCLUSIVE", "HARNESS_ERROR"},
}


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def parse_report(text):
    def unique(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs), "duplicate report field")
        return result

    def invalid(_):
        raise ValueError("invalid number")

    require(len(text.encode()) <= 16384, "oversize report")
    report = json.loads(text, object_pairs_hook=unique, parse_constant=invalid)
    require(isinstance(report, dict), "invalid guest report")
    return report


def upsert(api, repo, pr, owner, body, current):
    issue = f"https://api.github.com/repos/{repo}/issues/{pr}"
    collection = f"repos/{repo}/issues/{pr}/comments"

    def owned(row):
        return (row["user"]["id"] == owner and row["issue_url"] == issue
                and row["body"].partition("\n")[0].rstrip("\r") == MARKER)

    def matches():
        pages = api(collection + "?per_page=100")
        rows = [r for page in pages for r in page if owned(r)]
        require(len(rows) <= 1, "duplicate owned comments")
        return rows

    rows = matches()
    if rows:
        path = f"repos/{repo}/issues/comments/{int(rows[0]['id'])}"
        row = api(path)
        require(owned(row) and row["id"] == rows[0]["id"], "comment ownership changed")
        current()
        if row["body"] != body:
            row = api(path, "PATCH", {"body": body})
    else:
        current()
        row = api(collection, "POST", {"body": body})
    after = matches()
    require(after and after[0]["id"] == row["id"] and after[0]["body"] == body,
            "comment readback failed")
    current()
    return row["id"]


def read(*args, data=None):
    return subprocess.check_output(args, input=data, timeout=60).decode()


def github(path, method="GET", data=None):
    args = ["gh", "api", "--hostname", "github.com", "--method", method, path]
    if path.endswith("/comments?per_page=100"):
        args.extend(["--paginate", "--slurp"])
    if data is not None:
        args.extend(["--input", "-"])
    return json.loads(read(*args, data=json.dumps(data).encode() if data is not None else None))


def _public_value(value):
    require(type(value) is str and len(value) <= 96, "invalid observation")
    return json.dumps(value, ensure_ascii=True).replace("@", r"\u0040").replace("`", r"\u0060")


def behavior_proof(report, repo, pr, base, head, path, blob, check_id):
    pair = report.get("behavior")
    if not pair:
        return ""
    mode = pair["mode"]
    require(mode in ("advisory", "enforced"), "invalid contract mode")
    expected, observed = pair["expected"], pair["observed"]
    state = "mismatch" if expected != observed else "matched"
    proof = (f"Protected contract {state} ({mode})\n\nExpected `{_public_value(expected)}`  \n"
             f"Observed `{_public_value(observed)}`\n\n")
    if expected != observed or report["verdict"] != "PASS":
        return proof
    # Only an immediate predecessor on this PR with the same base and checker qualifies.
    parents = github(f"repos/{repo}/commits/{head}")["parents"]
    if len(parents) != 1:
        return proof
    prior = parents[0]["sha"]
    require(re.fullmatch("[0-9a-f]{40}", prior), "invalid parent")
    name = "presubmit / truegreen / maker-checker"
    runs = github(f"repos/{repo}/commits/{prior}/check-runs?filter=latest&app_id={APP}&check_name={quote(name)}")
    if runs["total_count"] != 1:
        return proof
    job, = runs["check_runs"]
    if not (job["app"]["id"] == APP and job["name"] == name and job["head_sha"] == prior
            and job["conclusion"] in ("failure", "success")
            and any(p["number"] == pr for p in job["pull_requests"])):
        return proof
    prefix = "CHECKMATE_REPORT_JSON: "
    lines = [s[len(prefix):] for s in (job["output"]["text"] or "").splitlines() if s.startswith(prefix)]
    if len(lines) != 1:
        return proof
    old = parse_report(lines[0])
    prev = old.get("behavior") or {}
    if (old.get("base_rev") != base or (old.get("approval") or {}).get("candidate_rev") != prior
            or prev.get("expected") != expected or prev.get("mode") != mode
            or not isinstance(prev.get("observed"), str) or prev["observed"] == expected
            or github(f"repos/{repo}/contents/{path}?ref={prior}")["sha"] != blob):
        return proof
    return (proof + f"[Regression](https://github.com/{repo}/runs/{int(job['id'])}) "
            f"observed `{_public_value(prev['observed'])}`. "
            f"[Repair](https://github.com/{repo}/runs/{check_id}) matched the base.\n\n")



class StaleEvidence(ValueError):
    """Only validated revision IDs and fixed messages may reach the terminal."""


def verify_merge(repo, pr, base, head, tree):
    root = f"repos/{repo}"
    pull = github(f"{root}/pulls/{pr}")
    require(pull["state"] == "open" and pull["head"]["repo"]["full_name"] == repo,
            "closed PR or unsupported fork")

    def compare(label, tested, live):
        if not isinstance(live, str) or not re.fullmatch("[0-9a-f]{40}", live):
            raise StaleEvidence(f"stale evidence: {label} unavailable. Wait for GitHub and retry.")
        if tested != live:
            raise StaleEvidence(f"stale evidence: {label} tested {tested}, current {live}. "
                                "Require a new presubmit on the current merge.")

    branch = quote(pull["base"]["ref"], safe="/")
    tip = github(f"{root}/git/ref/heads/{branch}")["object"]["sha"]
    compare("base", base, tip)
    compare("PR base", base, pull["base"]["sha"])
    compare("candidate", head, pull["head"]["sha"])
    merge = github(f"{root}/git/ref/pull/{pr}/merge")["object"]["sha"]
    require(re.fullmatch("[0-9a-f]{40}", merge), "invalid merge ref")
    compare("merge ref", merge, pull.get("merge_commit_sha"))
    commit = github(f"{root}/git/commits/{merge}")
    compare("merge commit", merge, commit["sha"])
    if len(commit["parents"]) != 2:
        raise StaleEvidence("stale evidence: expected a two-parent GitHub merge.")
    compare("first parent", base, commit["parents"][0]["sha"])
    compare("second parent", head, commit["parents"][1]["sha"])
    compare("merge tree", tree, commit["tree"]["sha"])
    return pull


def evidence(repo, pr, uid, attempt):
    require(re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repo)
            and repo.split("/")[1] not in {".", ".."} and pr > 0 and attempt > 0,
            "invalid target")
    info = json.loads(read("chainctl", "checks", "describe", uid, "-o", "json"))
    run = info["run"]
    source = run["sourceContext"]
    base, merge = source["baseRevision"], source["revision"]
    head = run["githubHeadRevision"]
    require(all(re.fullmatch("[a-f0-9]{40}", sha) for sha in (base, merge, head, run["githubMergeTree"]))
            and source["repository"] == "github.com/" + repo
            and int(source["github"]["pullRequest"]) == pr and run["trustedRevision"] == base
            and run["phase"] == "DONE" and run["name"].endswith("/runs/" + uid),
            "wrong or incomplete run")
    workflow, = [w for w in info["workflow_runs"] if w["workflow"] == "truegreen"]
    job, = [j for j in workflow["jobs"] if j["name"] == "maker-checker"]
    require(job["phase"] == "DONE" and int(job["currentAttempt"]["number"]) == attempt
            and re.fullmatch("sha256:[0-9a-f]{64}", job["logDigest"]), "wrong job attempt")
    raw = read("chainctl", "checks", "logs", uid, "--workflow", "truegreen",
               "--check", "maker-checker", "--attempt", str(attempt), "--grep",
               "^CHECKMATE_REPORT_JSON: ", "--max", "2", "-o", "json")
    excerpt, counts = map(json.loads, raw.splitlines())
    for row in (excerpt, counts):
        require(row["workflow_run"] == workflow["name"] and row["workflow"] == "truegreen"
                and row["check"] == "maker-checker" and row["attempt"] == attempt
                and row["log_digest"] == job["logDigest"], "wrong log identity")
    require(excerpt["type"] == "excerpt" and counts["type"] == "summary"
            and counts["shown"] == counts["total"] == 1 and counts["truncated"] is False,
            "missing or ambiguous report")
    prefix = "CHECKMATE_REPORT_JSON: "
    require(excerpt["text"].startswith(prefix), "missing report marker")
    report = parse_report(excerpt["text"][len(prefix):])
    verdict = report["verdict"]
    # Successful protobuf responses omit the default integer value.
    code = job.get("exitCode", 0 if job.get("outcome") == "OUTCOME_PASSED" else None)
    require(type(code) is int and job.get("outcome") ==
            ("OUTCOME_PASSED" if code == 0 else "OUTCOME_FAILED"), "inconsistent job outcome")
    require(report["base_rev"] == base and report["head_rev"] == merge
            and report["approval"]["candidate_rev"] == head
            and type(report["exit_code"]) is int and report["exit_code"] == code
            and verdict in VERDICTS.get(report["exit_code"], set()), "inconsistent report")
    omissions = "The report did not specify an omission count."
    if "violations_truncated_count" in report:
        omitted = report["violations_truncated_count"]
        require(type(omitted) is int and omitted >= 0, "invalid omission count")
        omissions = f"The report omitted {omitted} findings."

    def current():
        result = github(f"repos/{repo}/commits/{head}/check-runs?filter=latest"
                        f"&app_id={APP}&check_name={quote(CHECK)}")
        check, = result["check_runs"]
        external = json.loads(check["external_id"])
        require(result["total_count"] == 1 and check["app"]["id"] == APP
                and check["head_sha"] == head and check["name"] == CHECK
                and check["status"] == "completed" and external["trigger"] == "presubmit"
                and external["run"] == run["name"], "stale presubmit")
        verify_merge(repo, pr, base, head, run["githubMergeTree"])
        return int(check["id"])

    path = workflow["checkFiles"]["maker-checker"]
    require(path in (".chainguard/ci/truegreen.yaml", ".chainguard/truegreen.yaml"),
            "unknown preset path")
    def preset(rev):
        item = github(f"repos/{repo}/contents/{path}?ref={rev}")
        require(item["type"] == "file" and re.fullmatch("[a-f0-9]{40}", item["sha"]),
                "invalid preset")
        return item["sha"]

    blob = preset(base)
    require(blob == preset(head), "changed preset")
    skipped = [cell["cell"] for cell in report.get("cells", []) if cell["status"] == "SKIPPED"]
    require(all(key in ("1", "2", "2b", "3", "4") for key in skipped), "invalid cell")
    scope = "Skipped cells " + ", ".join(skipped) + ". " if skipped else ""
    check_id = current()
    detail = check_id
    if report.get("behavior"):
        name = "presubmit / truegreen / maker-checker"
        jobs = github(f"repos/{repo}/commits/{head}/check-runs?filter=latest&app_id={APP}&check_name={quote(name)}")
        job_record, = jobs["check_runs"]
        require(jobs["total_count"] == 1 and job_record["name"] == name
                and job_record["app"]["id"] == APP and job_record["head_sha"] == head
                and json.loads(job_record["external_id"])["run"] == run["name"],
                "unmatched detailed job")
        detail = int(job_record["id"])
    proof = behavior_proof(report, repo, pr, base, head, path, blob, detail)
    for cell in report.get("cells", []):
        if cell.get("cell") == "4" and cell.get("status") != "SKIPPED":
            counts = [cell.get(k) for k in ("passed", "failed", "skipped")]
            require(all(type(x) is int and x >= 0 for x in counts), "invalid counts")
            proof += f"Candidate tests passed {counts[0]}, failed {counts[1]}, skipped {counts[2]}.\n\n"
    body = (f"{MARKER}\n### TrueGreen advisory\n\n"
            f"The guest reported `{verdict}` for [this presubmit](https://github.com/{repo}/runs/{check_id}). "
            f"{scope}{omissions}\n\n"
            f"{proof}Base `{base}` | Candidate `{head}` | Tested merge `{merge}`\n\n"
            f"Verified merge tree `{run['githubMergeTree']}` | Preset blob `{blob}` | Run `{uid}` | Attempt {attempt}. This summary grants no approval.")
    return body, current, report


def summary(repo, pr, uid, attempt):
    body, current, _ = evidence(repo, pr, uid, attempt)
    return body, current


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--preview", action="store_true")
    mode.add_argument("--publish", action="store_true")
    parser.add_argument("--repo")
    parser.add_argument("--pr", type=int)
    parser.add_argument("--run", type=UUID)
    parser.add_argument("--attempt", type=int)
    parser.add_argument("--author-id", type=int)
    args = parser.parse_args()
    if not (args.preview or args.publish):
        return
    require(all([args.repo, args.pr, args.run, args.attempt]), "missing target")
    target = (args.repo, args.pr, str(args.run), args.attempt)
    body, _ = summary(*target)
    if args.preview:
        print(body)
        return
    require(args.author_id and args.author_id > 0 and github("user")["id"] == args.author_id,
            "publisher identity mismatch")
    def current():
        latest, _ = summary(*target)
        require(latest == body, "run changed during publication")

    lock = Path.home() / (".truegreen-" + args.repo.lower().replace("/", "-") + f"-{args.pr}.lock")
    lock.mkdir()
    try:
        print(upsert(github, args.repo, args.pr, args.author_id, body, current))
    finally:
        lock.rmdir()


if __name__ == "__main__":
    try:
        main()
    except StaleEvidence as exc:
        sys.exit(str(exc))
    except (KeyError, ValueError, TypeError, OSError, RecursionError, subprocess.SubprocessError):
        sys.exit("Summary unavailable. Check current evidence and comment state before retrying.")
