"""Black-box acceptance and sync tests for Step 5:
bundle compiler, Chainguard Check YAML layout/schema, and CLI smoke test.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
import json
import os
from pathlib import Path
import runpy
import re
import subprocess
import sys
import textwrap

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
BUNDLE_SCRIPT = REPO_ROOT / "scripts" / "bundle.py"
CHAINGUARD_DIR = REPO_ROOT / ".chainguard"
YAML_PATHS = runpy.run_path(str(REPO_ROOT / "scripts" / "bundle.py"))["OUTPUT_PATHS"]
PRIMARY_YAML, PRESET_YAML, GO_PRESET_YAML, NODE_PRESET_YAML = YAML_PATHS

FORBIDDEN_YAML_KEYS = frozenset({"docs", "network", "jobs", "on", "runs-on"})
ALLOWED_TOP_LEVEL_KEYS = frozenset({"version", "environment", "checks"})
EXPECTED_PACKAGES_BY_YAML = {
    PRIMARY_YAML: ("bash", "git", "python-3.13", "py3.13-pytest"),
    PRESET_YAML: ("bash", "git", "python-3.13", "py3.13-pytest"),
    GO_PRESET_YAML: ("bash", "git", "python-3.13", "go"),
    NODE_PRESET_YAML: ("bash", "git", "python-3.13", "nodejs-22"),
}
STDLIB_MODULES = frozenset(sys.stdlib_module_names) | {"__future__"}

BLOCK_SCALAR_KEY_RE = re.compile(
    r"^(?P<indent>\s*)(?P<key>[A-Za-z_][A-Za-z0-9_-]*)\s*:\s*[|>][+-]?\s*(?:#.*)?$"
)
MAPPING_KEY_RE = re.compile(
    r"^(?P<indent>\s*)(?:-\s+)?(?P<key>[A-Za-z_][A-Za-z0-9_-]*)\s*:(?:\s+(?P<val>.*)|\s*)$"
)
TOP_LEVEL_KEY_RE = re.compile(
    r"^(?P<key>[A-Za-z_][A-Za-z0-9_-]*)\s*:(?:\s+(?P<val>.*)|\s*)$"
)


@dataclass(frozen=True)
class ParsedCheckStep:
    name: str
    shell: str
    script_text: str


@dataclass(frozen=True)
class ParsedCheckYaml:
    top_level_keys: list[str]
    version_raw: str
    all_yaml_keys: set[str]
    packages: list[str]
    maker_checker_keys: dict[str, str]
    vars_map: dict[str, str]
    steps: list[ParsedCheckStep]
    script_text: str


def _strip_inline_comment(val: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(val):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or val[idx - 1].isspace():
                return val[:idx].rstrip()
    return val.strip()


def _unquote(val: str) -> str:
    stripped = _strip_inline_comment(val)
    if len(stripped) >= 2 and stripped[0] == stripped[-1] and stripped[0] in ('"', "'"):
        return stripped[1:-1]
    return stripped


def _parse_check_yaml(yaml_text: str) -> ParsedCheckYaml:
    lines = yaml_text.splitlines()
    top_level_keys: list[str] = []
    version_raw = ""
    all_yaml_keys: set[str] = set()
    packages: list[str] = []
    maker_checker_keys: dict[str, str] = {}
    vars_map: dict[str, str] = {}
    script_lines: list[str] = []

    in_block_scalar = False
    block_scalar_key = ""
    block_scalar_indent = -1

    section = ""
    in_packages = False
    packages_indent = -1
    in_flow_packages = False

    in_maker_checker = False
    mc_indent = -1
    in_vars = False
    vars_indent = -1
    in_steps = False
    steps_indent = -1
    cur_step_name = ""
    cur_step_shell = ""
    raw_steps: list[tuple[str, str, list[str]]] = []
    cur_step_lines: list[str] = []

    for raw_line in lines:
        stripped = raw_line.strip()
        indent = len(raw_line) - len(raw_line.lstrip(" "))

        if in_block_scalar:
            if not stripped or indent > block_scalar_indent:
                if block_scalar_key == "script":
                    if in_steps:
                        cur_step_lines.append(raw_line)
                    else:
                        script_lines.append(raw_line)
                continue
            if block_scalar_key == "script" and in_steps:
                raw_steps.append((cur_step_name, cur_step_shell, cur_step_lines))
                cur_step_lines = []
            in_block_scalar = False
            block_scalar_key = ""
            block_scalar_indent = -1

        if not stripped or stripped.startswith("#"):
            continue

        if in_flow_packages:
            part = _strip_inline_comment(stripped)
            if "]" in part:
                before_close = part.split("]", 1)[0]
                for item in before_close.split(","):
                    cleaned = _unquote(item)
                    if cleaned:
                        packages.append(cleaned)
                in_flow_packages = False
            else:
                for item in part.split(","):
                    cleaned = _unquote(item)
                    if cleaned:
                        packages.append(cleaned)
            continue

        if in_packages and indent <= packages_indent and not stripped.startswith("- "):
            in_packages = False

        if in_vars and indent <= vars_indent:
            in_vars = False

        if in_steps and indent <= steps_indent and not stripped.startswith("- "):
            in_steps = False

        if in_maker_checker and indent <= mc_indent:
            in_maker_checker = False
            in_vars = False
            in_steps = False

        if indent == 0:
            top_m = TOP_LEVEL_KEY_RE.match(raw_line)
            if top_m:
                key = top_m.group("key")
                val = _strip_inline_comment(top_m.group("val") or "")
                top_level_keys.append(key)
                all_yaml_keys.add(key)
                section = key
                if key == "version":
                    version_raw = val
            continue

        block_m = BLOCK_SCALAR_KEY_RE.match(raw_line)
        if block_m:
            key = block_m.group("key")
            all_yaml_keys.add(key)
            if section == "checks" and in_maker_checker and not in_steps and indent > mc_indent:
                maker_checker_keys[key] = raw_line
            in_block_scalar = True
            block_scalar_key = key
            block_scalar_indent = indent
            continue

        if in_packages and section == "environment":
            if stripped.startswith("- "):
                item = _unquote(stripped[2:])
                if item:
                    packages.append(item)
                continue

        map_m = MAPPING_KEY_RE.match(raw_line)
        if map_m:
            key = map_m.group("key")
            val = _strip_inline_comment(map_m.group("val") or "")
            all_yaml_keys.add(key)

            if section == "environment" and key == "packages":
                if val.startswith("["):
                    if "]" in val:
                        inner = val[1 : val.index("]")]
                        for item in inner.split(","):
                            cleaned = _unquote(item)
                            if cleaned:
                                packages.append(cleaned)
                    else:
                        inner = val[1:]
                        for item in inner.split(","):
                            cleaned = _unquote(item)
                            if cleaned:
                                packages.append(cleaned)
                        in_flow_packages = True
                else:
                    in_packages = True
                    packages_indent = indent
                continue

            if section == "checks":
                if key == "maker-checker" and not in_maker_checker:
                    in_maker_checker = True
                    mc_indent = indent
                    continue
                if in_maker_checker:
                    if in_steps and indent > steps_indent:
                        if key == "name":
                            cur_step_name = _unquote(val)
                        elif key == "shell":
                            cur_step_shell = _unquote(val)
                    elif in_vars and indent > vars_indent:
                        vars_map[key] = val
                    elif key == "vars":
                        maker_checker_keys[key] = val
                        in_vars = True
                        vars_indent = indent
                    elif key == "steps":
                        maker_checker_keys[key] = val
                        in_steps = True
                        steps_indent = indent
                    elif indent > mc_indent:
                        maker_checker_keys[key] = val

    if in_block_scalar and block_scalar_key == "script" and in_steps:
        raw_steps.append((cur_step_name, cur_step_shell, cur_step_lines))

    steps = [
        ParsedCheckStep(
            name=name,
            shell=shell,
            script_text=textwrap.dedent("\n".join(slines)).strip("\n") + "\n",
        )
        for name, shell, slines in raw_steps
    ]
    script_text = (
        "\n".join(s.script_text.rstrip("\n") for s in steps)
        if steps
        else textwrap.dedent("\n".join(script_lines)).strip("\n")
    )
    return ParsedCheckYaml(
        top_level_keys=top_level_keys,
        version_raw=version_raw,
        all_yaml_keys=all_yaml_keys,
        packages=packages,
        maker_checker_keys=maker_checker_keys,
        vars_map=vars_map,
        steps=steps,
        script_text=script_text,
    )


def _extract_python_payload_from_steps(steps: list[ParsedCheckStep]) -> str:
    chunks: list[str] = []
    for step in steps:
        if not step.name.startswith("load-"):
            continue
        lines = step.script_text.splitlines()
        start_idx = None
        end_idx = None
        for idx, line in enumerate(lines):
            if "cat <<'CHECKMATE_EOF'" in line:
                start_idx = idx + 1
                break
        assert start_idx is not None, f"Missing heredoc opener in step {step.name}"
        for idx in range(len(lines) - 1, start_idx - 1, -1):
            if lines[idx] == "CHECKMATE_EOF":
                end_idx = idx
                break
        assert end_idx is not None, f"Missing closing CHECKMATE_EOF in step {step.name}"
        assert end_idx == len(lines) - 1, f"Step {step.name} must end with CHECKMATE_EOF"
        payload_lines = lines[start_idx:end_idx]
        assert "CHECKMATE_EOF" not in payload_lines, f"Payload contains CHECKMATE_EOF in {step.name}"
        chunks.append("\n".join(payload_lines) + "\n")
    assert chunks, "Expected at least one load-* step"
    return "".join(chunks)


def _has_main_guard(tree: ast.Module) -> bool:
    for node in tree.body:
        if not isinstance(node, ast.If):
            continue
        test = node.test
        if not isinstance(test, ast.Compare) or len(test.ops) != 1 or len(test.comparators) != 1:
            continue
        if not isinstance(test.ops[0], ast.Eq):
            continue
        left, right = test.left, test.comparators[0]
        is_name_eq_main = (
            isinstance(left, ast.Name)
            and left.id == "__name__"
            and isinstance(right, ast.Constant)
            and right.value == "__main__"
        )
        is_main_eq_name = (
            isinstance(right, ast.Name)
            and right.id == "__name__"
            and isinstance(left, ast.Constant)
            and left.value == "__main__"
        )
        if is_name_eq_main or is_main_eq_name:
            return True
    return False


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        shell=False,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _parse_report_json(stdout: str) -> tuple[str, dict[str, object]]:
    matches = [line for line in stdout.splitlines() if line.startswith("CHECKMATE_REPORT_JSON: ")]
    assert len(matches) == 1, f"Expected exactly 1 CHECKMATE_REPORT_JSON line, got {len(matches)}"
    line = matches[0]
    assert len(line.encode("utf-8")) <= 16_384
    payload = json.loads(line.removeprefix("CHECKMATE_REPORT_JSON: "))
    return line, payload


# ---------------------------------------------------------------------------
# 1. scripts/bundle.py --check
# ---------------------------------------------------------------------------


def test_bundle_check_exits_zero() -> None:
    assert BUNDLE_SCRIPT.is_file(), f"Missing {BUNDLE_SCRIPT}"
    proc = subprocess.run(
        [sys.executable, str(BUNDLE_SCRIPT), "--check"],
        cwd=REPO_ROOT,
        shell=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"bundle.py --check failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"


# ---------------------------------------------------------------------------
# 2. .chainguard/ layout hygiene
# ---------------------------------------------------------------------------


def test_chainguard_layout_contains_only_ci_truegreen_yaml() -> None:
    assert CHAINGUARD_DIR.is_dir(), f"Missing {CHAINGUARD_DIR}"
    files = sorted(p.relative_to(REPO_ROOT).as_posix() for p in CHAINGUARD_DIR.rglob("*") if p.is_file())
    dirs = sorted(p.relative_to(REPO_ROOT).as_posix() for p in CHAINGUARD_DIR.rglob("*") if p.is_dir())
    assert files == [".chainguard/ci/truegreen.yaml"]
    assert dirs == [".chainguard/ci"]


# ---------------------------------------------------------------------------
# 3. YAML hygiene, Chainguard Checks schema, and Python payload checks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "yaml_path",
    YAML_PATHS,
    ids=["chainguard-ci", "preset-single-file", "preset-go", "preset-node"],
)
def test_check_yaml_hygiene_and_schema(yaml_path: Path) -> None:
    assert yaml_path.is_file(), f"Missing {yaml_path}"
    raw_bytes = yaml_path.read_bytes()
    assert b"\r" not in raw_bytes, f"CR byte found in {yaml_path}; expected strict LF"
    text = raw_bytes.decode("utf-8")
    assert "\u2014" not in text, f"U+2014 em dash found in {yaml_path}"

    parsed = _parse_check_yaml(text)

    assert set(parsed.top_level_keys) == ALLOWED_TOP_LEVEL_KEYS
    assert parsed.version_raw == "1"

    forbidden_found = parsed.all_yaml_keys & FORBIDDEN_YAML_KEYS
    assert not forbidden_found, f"Forbidden YAML keys in {yaml_path}: {sorted(forbidden_found)}"

    for pkg in EXPECTED_PACKAGES_BY_YAML[yaml_path]:
        assert pkg in parsed.packages, f"Missing package {pkg!r} in {yaml_path}: {parsed.packages}"

    assert "maker-checker" in parsed.all_yaml_keys
    assert _unquote(parsed.maker_checker_keys.get("timeout", "")) == "10m"

    assert _unquote(parsed.vars_map.get("TMPDIR", "")) == "/var/tmp"
    assert "CHECKMATE_PR_LABELS" in parsed.vars_map
    assert "context.github.pull_request.labels" in parsed.vars_map["CHECKMATE_PR_LABELS"]
    assert parsed.vars_map.get("CHECKMATE_RUN_HEAD_TESTS") in ('"true"', "'true'")
    assert parsed.vars_map.get("CHECKMATE_ALLOW_SPEC_LABEL") in ('"spec-change"', "'spec-change'")

    assert len(parsed.steps) >= 2
    for step in parsed.steps:
        assert step.shell == "bash", f"Step {step.name} must use shell: bash"
        assert len(step.script_text.encode("utf-8")) <= 65_536, (
            f"Step {step.name} exceeds 64 KiB safety limit below Linux MAX_ARG_STRLEN"
        )

    run_step = parsed.steps[-1]
    assert run_step.name == "run"
    assert "set -o pipefail" in run_step.script_text
    assert "PY=$(command -v python3.13 || command -v python3)" in run_step.script_text

    payload = _extract_python_payload_from_steps(parsed.steps)
    tree = ast.parse(payload, filename=str(yaml_path))
    assert _has_main_guard(tree), f"Missing `if __name__ == '__main__':` in {yaml_path} payload"

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top_mod = alias.name.split(".")[0]
                assert top_mod != "truegreen", f"Intra-package import leaked into bundle: {alias.name}"
                assert top_mod in STDLIB_MODULES, f"Non-stdlib import in bundle: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"Relative import leaked into bundle: level={node.level}, module={node.module}"
            assert node.module is not None
            top_mod = node.module.split(".")[0]
            assert top_mod != "truegreen", f"Intra-package import leaked into bundle: {node.module}"
            assert top_mod in STDLIB_MODULES, f"Non-stdlib import in bundle: {node.module}"


def test_all_yamls_share_identical_bundled_payload() -> None:
    primary_payload = _extract_python_payload_from_steps(_parse_check_yaml(PRIMARY_YAML.read_text(encoding="utf-8")).steps)
    for other_yaml in YAML_PATHS[1:]:
        other_payload = _extract_python_payload_from_steps(_parse_check_yaml(other_yaml.read_text(encoding="utf-8")).steps)
        assert other_payload == primary_payload, f"Payload drift in {other_yaml}"


# ---------------------------------------------------------------------------
# 4. python -m truegreen CLI smoke test in a temp empty git repo
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("with_empty_commit", "expected_exit", "expected_verdict"),
    [
        (False, 2, "INCONCLUSIVE"),
        (True, 0, "SKIPPED"),
    ],
    ids=["unborn-head", "same-empty-commit"],
)
def test_cli_smoke_empty_git_repo_handles_refs(
    tmp_path: Path,
    with_empty_commit: bool,
    expected_exit: int,
    expected_verdict: str,
) -> None:
    repo = tmp_path / "empty_repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")

    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("CHECKMATE_") and not k.startswith("CHAINGUARD_") and not k.startswith("CG_")
    }
    src_path = str(REPO_ROOT / "src")
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{src_path}{os.pathsep}{existing_pp}" if existing_pp else src_path

    if with_empty_commit:
        _git(repo, "commit", "--allow-empty", "-m", "initial empty commit")
        base_rev = _git(repo, "rev-parse", "HEAD")
        env["CHAINGUARD_BASE_REVISION"] = base_rev
    else:
        env["CHAINGUARD_BASE_REVISION"] = ""

    proc = subprocess.run(
        [sys.executable, "-m", "truegreen"],
        cwd=repo,
        env=env,
        shell=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == expected_exit, f"CLI failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"

    assert "::sandbox-summary::" in proc.stdout
    assert "::end-sandbox-summary::" in proc.stdout
    summary_start = proc.stdout.index("::sandbox-summary::")
    summary_end = proc.stdout.index("::end-sandbox-summary::") + len("::end-sandbox-summary::")
    summary_block = proc.stdout[summary_start:summary_end]
    assert len(summary_block.encode("utf-8")) <= 51_200

    _, report = _parse_report_json(proc.stdout)
    assert report["verdict"] == expected_verdict
    assert report["exit_code"] == expected_exit

def test_release_outputs_are_separate_from_repository_ci():
    expected = tuple(REPO_ROOT / "presets" / "v2" / name / "truegreen.yaml"
                     for name in ("python", "single-file", "go", "node"))
    assert runpy.run_path(str(BUNDLE_SCRIPT))["OUTPUT_PATHS"] == expected
    for path in expected:
        assert path.is_file()
        assert 'CHECKMATE_PR_NUMBER:' in path.read_text(encoding="utf-8")
