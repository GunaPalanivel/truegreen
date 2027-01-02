"""PR summary ownership and replay controls."""
import runpy
import subprocess
import sys
from pathlib import Path

import pytest


def test_pr_summary_disabled_by_default():
    path = Path(__file__).parents[1] / "scripts" / "pr_summary.py"
    result = subprocess.run([sys.executable, "-I", str(path)], capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert result.stdout == result.stderr == b""


def test_summary_reconciles_only_one_owned_comment():
    module = runpy.run_path(str(Path(__file__).parents[1] / "scripts" / "pr_summary.py"))
    repo = "team/project"
    prefix = f"repos/{repo}/issues/7/comments"
    issue = f"https://api.github.com/repos/{repo}/issues/7"
    body = module["MARKER"] + "\nfirst"
    rows = [dict(id=1, issue_url=issue, user={"id": 90}, body=body)]
    writes = []

    def api(path, method="GET", data=None):
        if method == "GET":
            if path.startswith(prefix):
                return [rows[:1], rows[1:]]
            return rows[-1]
        writes.append(method)
        if method == "POST":
            rows.append(dict(id=2, issue_url=issue, user={"id": 22}, body=data["body"]))
        else:
            assert path == f"repos/{repo}/issues/comments/2"
            rows[-1].update(data)
        return rows[-1]

    def publish(text):
        return module["upsert"](api, repo, 7, 22, text, lambda: None)

    assert publish(body) == publish(body) == 2
    assert publish(body + " updated") == 2
    assert writes == ["POST", "PATCH"]
    assert rows[0]["body"] == body
    checks = []
    module["upsert"](api, repo, 7, 22, body + " updated", lambda: checks.append(True))
    assert len(checks) == 2
    rows.append(dict(rows[-1], id=3))
    with pytest.raises(ValueError, match="duplicate"):
        publish(body)
    assert writes == ["POST", "PATCH"]


def test_summary_rejects_ambiguous_guest_output():
    module = runpy.run_path(str(Path(__file__).parents[1] / "scripts" / "pr_summary.py"))
    for text in ['{"exit_code":1,"exit_code":0}', '["a"]', '{"x":NaN}', '{"x":"' + "x"*16384 + '"}']:
        with pytest.raises(ValueError):
            module["parse_report"](text)


def test_preview_checks_hosted_run_and_refuses_stale_head(monkeypatch):
    import json

    module = runpy.run_path(str(Path(__file__).parents[1] / "scripts" / "pr_summary.py"))
    summary = module["summary"]
    repo, uid = "team/example", "343bf098-cbf2-4396-bae3-562f9b797945"
    base, head, merge, tree = (ch * 40 for ch in "abcd")
    run_name = "instances/org/runs/" + uid
    source = dict(repository="github.com/" + repo, github=dict(pullRequest="7"),
                  revision=merge, baseRevision=base)
    run = dict(name=run_name, sourceContext=source, phase="DONE", githubMergeTree=tree,
               trustedRevision=base, githubHeadRevision=head)
    job = dict(name="maker-checker", phase="DONE", currentAttempt=dict(number=1),
               logDigest="sha256:" + "e"*64, exitCode=1, outcome="OUTCOME_FAILED")
    workflow = dict(name=run_name + "/workflowRuns/id", workflow="truegreen", jobs=[job],
                    checkFiles={"maker-checker": ".chainguard/ci/truegreen.yaml"})
    report = dict(base_rev=base, head_rev=merge, approval=dict(candidate_rev=head),
                  verdict="BEHAVIOR_DRIFT", exit_code=1, violations=[{"message": "@owner"}])
    envelope = dict(workflow_run=workflow["name"], workflow="truegreen", check=job["name"],
                    attempt=1, log_digest=job["logDigest"])

    def read(*args):
        if args[2] == "describe":
            return json.dumps(dict(run=run, workflow_runs=[workflow]))
        excerpt = dict(envelope, type="excerpt", text="CHECKMATE_REPORT_JSON: " + json.dumps(report))
        counts = dict(envelope, type="summary", shown=1, total=1, truncated=False)
        return json.dumps(excerpt) + "\n" + json.dumps(counts)

    preview = "1" * 40
    branch = dict(sha=base)
    commit = dict(sha=preview, tree=dict(sha=tree), parents=[dict(sha=base), dict(sha=head)])
    ref = dict(sha=preview)
    pull = dict(state="open", merge_commit_sha=preview, base=dict(sha=base, ref="main"), head=dict(sha=head, repo=dict(full_name=repo)))

    def github(path):
        if "/contents/.chainguard/ci/truegreen.yaml?ref=" in path:
            return dict(sha="e"*40, type="file")
        if path.endswith("/git/ref/heads/main"):
            return dict(object=branch)
        if path.endswith("/git/ref/pull/7/merge"):
            return dict(object=ref)
        if path.endswith("/git/commits/" + preview):
            return commit
        if path.endswith("/pulls/7"):
            return pull
        check = dict(id=42, name=module["CHECK"], app=dict(id=module["APP"]), head_sha=head,
                     status="completed", external_id=json.dumps(dict(trigger="presubmit", run=run_name)))
        return dict(total_count=1, check_runs=[check])

    monkeypatch.setitem(summary.__globals__, "read", read)
    monkeypatch.setitem(summary.__globals__, "github", github)
    body, current = summary(repo, 7, uid, 1)
    assert head in body and merge in body and "@owner" not in body
    assert "did not specify" in body
    for obj, field, replacement in [
        (commit["tree"], "sha", "2"*40),
        (commit, "parents", list(reversed(commit["parents"]))),
        (commit, "parents", commit["parents"][:1]),
        (branch, "sha", "3"*40),
        (ref, "sha", "4"*40),
        (pull, "merge_commit_sha", None),
    ]:
        with monkeypatch.context() as patch:
            patch.setitem(obj, field, replacement)
            with pytest.raises(ValueError, match="stale"):
                current()
            with pytest.raises(ValueError, match="stale"):
                summary(repo, 7, uid, 1)
    for target, field, value in [(report, "verdict", "PASS"), (report, "verdict", "UNKNOWN"),
                                 (report, "head_rev", head), (report, "exit_code", 0),
                                 (envelope, "attempt", 2), (envelope, "log_digest", "other")]:
        with monkeypatch.context() as patch:
            patch.setitem(target, field, value)
            with pytest.raises(ValueError):
                summary(repo, 7, uid, 1)
    job.pop("exitCode")
    with pytest.raises(ValueError):
        summary(repo, 7, uid, 1)
    job["outcome"] = "OUTCOME_PASSED"
    report.update(verdict="PASS", exit_code=0, violations=[], cells=[dict(cell="3", status="SKIPPED")])
    body, current = summary(repo, 7, uid, 1)
    assert "e"*40 in body and "Skipped cells" in body and "3" in body
    job["outcome"] = "OUTCOME_FAILED"
    with pytest.raises(ValueError):
        summary(repo, 7, uid, 1)
    job["outcome"] = "OUTCOME_PASSED"
    pull["head"]["sha"] = "f"*40
    with pytest.raises(ValueError, match="stale"):
        current()


def test_disabled_summary_never_contacts_services(monkeypatch):
    import sys

    main = runpy.run_path(str(Path(__file__).parents[1] / "scripts" / "pr_summary.py"))["main"]
    monkeypatch.setattr(sys, "argv", ["pr_summary.py"])
    monkeypatch.setitem(main.__globals__, "read", lambda *args: pytest.fail("unexpected call"))
    assert main() is None


def test_repair_proof_only_pairs_matching_history(monkeypatch):
    import json
    module = runpy.run_path(str(Path(__file__).parents[1] / "scripts" / "pr_summary.py"))
    proof = module["behavior_proof"]
    base, head, prior, blob = [s * 40 for s in "abcd"]
    old = dict(base_rev=base, approval=dict(candidate_rev=prior),
               behavior=dict(expected="North South", observed="North  South", mode="advisory"))
    current = dict(verdict="PASS", behavior=dict(expected="North South", observed="North South", mode="advisory"))

    def api(url):
        if "/contents/" in url:
            return dict(sha=blob)
        if "/check-runs" not in url:
            return dict(parents=[dict(sha=prior)])
        return dict(total_count=1, check_runs=[dict(id=55, app=dict(id=module["APP"]),
                    head_sha=prior, name="presubmit / truegreen / maker-checker", conclusion="success",
                    pull_requests=[dict(number=3)], output=dict(text="CHECKMATE_REPORT_JSON: " + json.dumps(old)))])

    monkeypatch.setitem(proof.__globals__, "github", api)
    args = current, "org/repo", 3, base, head, "preset", blob, 77
    assert "/runs/55" in proof(*args) and "/runs/77" in proof(*args)
    old["base_rev"] = head
    assert "Regression" not in proof(*args)
    current["behavior"]["observed"] = "@owner`\n"
    body = proof(*args)
    assert "@owner" not in body and "\\u0060" in body
