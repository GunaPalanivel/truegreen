"""Compare one pytest assertion against one deliberate fault in an isolated checkout."""
import argparse
import re
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.etree import ElementTree

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from truegreen.git_ops import classify_path, export_archive_tree
from truegreen.models import FileSurface


def git(*args):
    return subprocess.check_output(["git", *args]).decode().strip()


def observe(revision, target, source, replacement):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "snapshot"
        export_archive_tree(Path.cwd(), revision, root)
        if replacement is not None:
            file = root / source
            if not file.resolve().is_relative_to(root.resolve()) or file.is_symlink():
                raise ValueError("invalid source path")
            file.write_bytes(replacement)
        xml = Path(tmp) / "result.xml"
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "--junitxml", str(xml), "--", target],
            cwd=root, stdout=subprocess.DEVNULL, timeout=60,
        )
        cases = ElementTree.parse(xml).findall(".//testcase")
        if len(cases) == 1:
            case = cases[0]
            if case.find("error") is None and case.find("skipped") is None:
                failure = case.find("failure")
                if failure is None and result.returncode == 0:
                    return "pass"
                if (failure is not None and result.returncode == 1
                        and re.search(r"(?m)^E\s+(AssertionError|assert )", failure.text or "")):
                    return "assertion"
        raise ValueError("expected exactly one passing test or assertion failure")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base")
    parser.add_argument("candidate")
    parser.add_argument("fault", help="base plus one deliberate source edit")
    parser.add_argument("target", help="one pytest node ID")
    args = parser.parse_args()
    base, candidate, fault = [
        git("rev-parse", "--verify", "--end-of-options", rev + "^{commit}")
        for rev in (args.base, args.candidate, args.fault)
    ]
    test = args.target.split("::")[0]
    source = git("diff", "--name-only", base, fault)
    if (git("diff", "--name-only", base, candidate) != test
            or classify_path(test) != FileSurface.TEST or not test.endswith(".py")
            or "\n" in source or classify_path(source) != FileSurface.SRC
            or not source.endswith(".py") or ".." in Path(test).parts or Path(test).is_absolute()):
        raise ValueError("expected one edited Python test file and one separate Python fault")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "fault"
        export_archive_tree(Path.cwd(), fault, root)
        file = root / source
        if not file.resolve().is_relative_to(root.resolve()) or file.is_symlink():
            raise ValueError("invalid fault path")
        mutated = file.read_bytes()
    outcomes = [observe(rev, args.target, source, change)
                for rev in (base, candidate) for change in (None, mutated)]
    print(json.dumps(dict(base=base, candidate=candidate, fault=fault,
                          target=args.target, outcomes=outcomes)))
    if outcomes[:3] != ["pass", "assertion", "pass"]:
        return 2
    return int(outcomes[3] == "pass")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, ElementTree.ParseError, subprocess.SubprocessError) as exc:
        print(f"Inconclusive: {exc}", file=sys.stderr)
        sys.exit(2)
