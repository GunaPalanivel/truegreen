"""Replay a committed v2 preset from the root of a downstream checkout."""

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from bundle import OUTPUT_TARGETS, build_bundled_python, render_yaml_bundle


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", help="commit containing the installed preset")
    args = parser.parse_args()
    paths = (".chainguard/ci/truegreen.yaml", ".chainguard/truegreen.yaml")
    try:
        if git("rev-parse", "--show-prefix").strip():
            parser.error("run from the downstream repository root")
        base, head = [
            git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()
            for ref in (args.base, "HEAD")
        ]
        entries = git("ls-tree", base, "--", *paths).splitlines()
        if len(entries) != 1 or not entries[0].startswith(b"100644 blob "):
            parser.error("commit exactly one regular TrueGreen preset on the base")
        if git("ls-tree", head, "--", *paths).splitlines() != entries:
            parser.error("preset changed between base and HEAD")
        path = entries[0].split(b"\t", 1)[1].decode()
        data = git("show", f"{base}:{path}")
    except subprocess.CalledProcessError:
        parser.error("check the repository and fetch both revisions")

    # Never run shell commands supplied by the downstream checkout.
    for target, packages, note in OUTPUT_TARGETS:
        if data == render_yaml_bundle(packages, note).encode():
            print(f"Matched {target.parent.name} preset at {path}", flush=True)
            break
    else:
        parser.error("base preset does not match this TrueGreen release")

    env = {k: v for k, v in os.environ.items() if not k.startswith(("CHECKMATE_", "CHAINGUARD_"))}
    env.update(CHAINGUARD_BASE_REVISION=base, CHECKMATE_HEAD_REF=head)
    with tempfile.TemporaryDirectory() as temp:
        runner = Path(temp) / "truegreen_runner.py"
        runner.write_text(build_bundled_python(), encoding="utf-8", newline="\n")
        return subprocess.run([sys.executable, "-I", str(runner)], env=env).returncode


if __name__ == "__main__":
    sys.exit(main())
