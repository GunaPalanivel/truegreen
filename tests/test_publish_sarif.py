import base64
import gzip
import json
from pathlib import Path
import runpy
import subprocess
import sys

import pytest


def test_publish_sarif_disabled_by_default():
    path = Path(__file__).parents[1] / "scripts" / "publish_sarif.py"
    result = subprocess.run([sys.executable, "-I", str(path)], capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert result.stdout == result.stderr == b""


def test_sarif_requires_exact_merge_and_processed_analysis():
    script = runpy.run_path(str(Path(__file__).parents[1] / "scripts/publish_sarif.py"))
    upload = script["publish"]
    uid = "343bf098-cbf2-4396-bae3-562f9b797945"
    target = ("org/project", 3, uid, 1)
    base, head, merge = (c * 40 for c in "abc")
    report = dict(base_rev=base, head_rev=merge, verdict="PASS", exit_code=0,
                  approval=dict(candidate_rev=head), violations=[])
    ref = "refs/pull/3/merge"
    visible = {"object": {"sha": head}}
    analysis = dict(ref=ref, commit_sha=merge, tool=dict(name="TrueGreen"),
                    category="truegreen/matrix", sarif_id=uid, error="")
    posts = []
    status = ["pending", "complete"]

    def api(path, method="GET", data=None):
        if path.endswith("git/ref/pull/3/merge"):
            return visible
        if method == "POST":
            posts.append(data)
            return dict(id=uid)
        if path.endswith("/sarifs/" + uid):
            return dict(processing_status=status.pop(0))
        assert path.endswith("/analyses?sarif_id=" + uid)
        return [analysis]

    def send():
        return upload(target, report, api, lambda: report, lambda _: None)

    with pytest.raises(ValueError, match="merge"):
        send()
    assert not posts
    visible["object"]["sha"] = merge
    with pytest.raises(ValueError, match="changed"):
        upload(target, report, api, lambda: dict(report, head_rev=head))
    with pytest.raises(ValueError, match="incomplete"):
        upload(target, dict(report, violations_truncated_count=1), api, lambda: report)
    assert not posts
    assert send() == uid
    payload, = posts
    assert payload["commit_sha"] == merge and payload["ref"] == ref
    output = json.loads(gzip.decompress(base64.b64decode(payload["sarif"])))
    assert output["runs"][0]["properties"]["candidate_rev"] == head
    for outcome in [["failed"], ["pending"] * 12]:
        status[:] = outcome
        with pytest.raises(ValueError):
            send()
    status[:] = ["complete"]
    analysis["commit_sha"] = head
    with pytest.raises(ValueError, match="analysis"):
        send()
    assert len(posts) == 4


def test_sarif_disabled_does_not_read_or_write(monkeypatch):
    import sys

    script = runpy.run_path(str(Path(__file__).parents[1] / "scripts/publish_sarif.py"))
    monkeypatch.setattr(sys, "argv", ["publish_sarif.py"])
    monkeypatch.setitem(script["host"], "evidence", lambda *args: pytest.fail("unexpected read"))
    monkeypatch.setitem(script["host"], "github", lambda *args: pytest.fail("unexpected request"))
    script["main"]()
