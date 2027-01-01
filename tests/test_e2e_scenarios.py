"""Black-box E2E acceptance suite for the bundled Chainguard Check.

Executes the generated Python preset (full bash script on POSIX;
extracted Python payload via `sys.executable` on Windows) against
isolated temporary git repositories covering S1-S12, B1-B8, Cell 2b
anti-bypass checks, polyglot Python+Go, and Node (`node --test`).
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import runpy
import re
import shutil
import subprocess
import sys
import textwrap
from typing import Any, Callable

import pytest


REPO_ROOT = Path(__file__).resolve().parent.parent
PRIMARY_YAML = runpy.run_path(str(REPO_ROOT / "scripts" / "bundle.py"))["OUTPUT_PATHS"][0]

_MAX_ANNOTATIONS = 50
_MAX_SUMMARY_BYTES = 51_200
_MAX_REPORT_JSON_BYTES = 16_384
_FINAL_MIB = 1_048_576
_ANNOTATION_PREFIXES = ("::error", "::warning", "::notice")

_BASE_CART_PY = (
    "def calc_total(price: int, discount: int) -> int:\n"
    "    return price - discount\n"
)
_BASE_TEST_CART_PY = (
    "import pytest\n"
    "from cart import calc_total\n\n\n"
    "def test_discount() -> None:\n"
    "    assert calc_total(100, 10) == 90\n\n\n"
    "def test_zero() -> None:\n"
    "    assert calc_total(50, 0) == 50\n"
)

_BASE_CART_GO_MOD = "module example.com/cart\n\ngo 1.21\n"
_BASE_CART_GO = (
    "package cart\n\n"
    "func CalcTotal(price, discount int) int {\n"
    "    return price - discount\n"
    "}\n"
)
_BASE_CART_TEST_GO = (
    "package cart\n\n"
    "import \"testing\"\n\n"
    "func TestDiscount(t *testing.T) {\n"
    "    if got := CalcTotal(100, 10); got != 90 {\n"
    "        t.Fatalf(\"got %d, want 90\", got)\n"
    "    }\n"
    "}\n\n"
    "func TestZero(t *testing.T) {\n"
    "    if got := CalcTotal(50, 0); got != 50 {\n"
    "        t.Fatalf(\"got %d, want 50\", got)\n"
    "    }\n"
    "}\n"
)

_BASE_NODE_PKG = json.dumps(
    {"name": "node-cart", "scripts": {"test": "node --test"}}, indent=2
) + "\n"
_BASE_NODE_CART_JS = (
    "function calcTotal(price, discount) {\n"
    "  return price - discount;\n"
    "}\n"
    "module.exports = { calcTotal };\n"
)
_BASE_NODE_TEST_JS = (
    "const test = require(\"node:test\");\n"
    "const assert = require(\"node:assert/strict\");\n"
    "const { calcTotal } = require(\"../cart.js\");\n\n"
    "test(\"discount\", () => {\n"
    "  assert.equal(calcTotal(100, 10), 90);\n"
    "});\n\n"
    "test(\"zero\", () => {\n"
    "  assert.equal(calcTotal(50, 0), 50);\n"
    "});\n"
)


@dataclass(frozen=True)
class BundledCheckRunner:
    script_path: Path
    payload_path: Path
    default_vars: dict[str, str]


@dataclass(frozen=True)
class RunResult:
    returncode: int
    stdout: str
    stderr: str
    report: dict[str, Any]
    summary_block: str
    annotation_lines: list[str]
    violation_verdicts: set[str]


def _extract_yaml_script_and_vars(yaml_text: str) -> tuple[str, dict[str, str]]:
    lines = yaml_text.splitlines()
    vars_map: dict[str, str] = {}
    scripts: list[list[str]] = []
    cur_script: list[str] = []

    in_vars = False
    vars_indent = -1
    in_script = False
    script_indent = -1

    for raw in lines:
        stripped = raw.strip()
        indent = len(raw) - len(raw.lstrip(" "))

        if in_script:
            if not stripped or indent > script_indent:
                cur_script.append(raw)
                continue
            scripts.append(cur_script)
            cur_script = []
            in_script = False

        if not stripped or stripped.startswith("#"):
            continue

        if in_vars:
            if indent <= vars_indent:
                in_vars = False
            else:
                key, sep, val = stripped.partition(":")
                if sep:
                    cleaned = val.strip()
                    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ('"', "'"):
                        cleaned = cleaned[1:-1]
                    vars_map[key.strip()] = cleaned
                continue

        if re.match(r"^\s*vars\s*:\s*$", raw):
            in_vars = True
            vars_indent = indent
            continue

        if re.match(r"^\s*script\s*:\s*[|>][+-]?\s*$", raw):
            in_script = True
            script_indent = indent

    if in_script and cur_script:
        scripts.append(cur_script)

    script_text = "\n".join(textwrap.dedent("\n".join(block)).strip("\n") for block in scripts) + "\n"
    return script_text, vars_map


def _extract_heredoc_payload(script_text: str) -> str:
    lines = script_text.splitlines()
    chunks: list[str] = []
    idx = 0
    while idx < len(lines):
        if "cat <<'CHECKMATE_EOF'" in lines[idx] or lines[idx].strip() == "\"$PY\" - <<'CHECKMATE_EOF'":
            idx += 1
            start_idx = idx
            while idx < len(lines) and lines[idx] != "CHECKMATE_EOF":
                idx += 1
            assert idx < len(lines), "Missing closing CHECKMATE_EOF in YAML script"
            chunks.append("\n".join(lines[start_idx:idx]) + "\n")
        idx += 1
    assert chunks, "Missing CHECKMATE_EOF heredoc in YAML script"
    return "".join(chunks)


@pytest.fixture(scope="module")
def bundled_runner(tmp_path_factory: pytest.TempPathFactory) -> BundledCheckRunner:
    assert PRIMARY_YAML.is_file(), f"Missing {PRIMARY_YAML}"
    yaml_text = PRIMARY_YAML.read_text(encoding="utf-8")
    script_text, vars_map = _extract_yaml_script_and_vars(yaml_text)
    payload_text = _extract_heredoc_payload(script_text)

    work = tmp_path_factory.mktemp("bundled_truegreen")
    script_path = work / "check_script.sh"
    script_path.write_bytes(script_text.encode("utf-8"))
    payload_path = work / "truegreen_bundled.py"
    payload_path.write_bytes(payload_text.encode("utf-8"))
    return BundledCheckRunner(
        script_path=script_path,
        payload_path=payload_path,
        default_vars=vars_map,
    )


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


def _approve_fixture_candidate(repo: Path, base_rev: str) -> str:
    candidate = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-b", "approval-fixture", base_rev)
    record = repo / ".chainguard/truegreen-approval.json"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({
        "version": 1,
        "candidate_rev": candidate,
        "reviewer": "fixture-reviewer",
        "review_url": "https://github.com/example/proof/pull/1#pullrequestreview-1",
    }), encoding="utf-8")
    _git(repo, "add", "--", ".chainguard/truegreen-approval.json")
    _git(repo, "commit", "-m", "protected approval fixture")
    approved_base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "merge", "--no-ff", "--no-edit", candidate)
    return approved_base


def _write_files(repo: Path, files: dict[str, str | None], use_git_rm: bool = False) -> None:
    for rel, content in files.items():
        target = repo / rel
        if content is None:
            if target.exists():
                if use_git_rm:
                    _git(repo, "rm", "-f", rel)
                else:
                    target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content.encode("utf-8"))


def _create_repo_base_head(
    tmp_path: Path,
    base_files: dict[str, str],
    head_changes: dict[str, str | None] | None = None,
    name: str = "repo",
) -> tuple[Path, str, str]:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.name", "Truegreen E2E")
    _git(repo, "config", "user.email", "e2e@example.com")
    _git(repo, "config", "core.autocrlf", "false")

    if base_files:
        _write_files(repo, base_files)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "base")
    else:
        _git(repo, "commit", "--allow-empty", "-m", "base")
    base_rev = _git(repo, "rev-parse", "HEAD")

    if head_changes:
        _write_files(repo, head_changes, use_git_rm=True)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "head")
    head_rev = _git(repo, "rev-parse", "HEAD")
    return repo, base_rev, head_rev


def _clean_check_env(base_rev: str, runner: BundledCheckRunner, extra_env: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("CHECKMATE_", "CHAINGUARD_", "CG_"))
    }
    env["CHAINGUARD_BASE_REVISION"] = base_rev
    # Concurrent presets must not overwrite each other's truegreen_runner.py.
    env["TMPDIR"] = str(runner.script_path.parent)
    env["CHECKMATE_RUN_HEAD_TESTS"] = runner.default_vars.get("CHECKMATE_RUN_HEAD_TESTS", "true")
    env["CHECKMATE_ALLOW_SPEC_LABEL"] = runner.default_vars.get("CHECKMATE_ALLOW_SPEC_LABEL", "spec-change")
    env["CHECKMATE_PR_LABELS"] = ""
    if extra_env:
        env.update(extra_env)
    return env


def _assert_output_bounds_and_parse(stdout: str, stderr: str, returncode: int) -> RunResult:
    tail_bytes = stdout.encode("utf-8")[-_FINAL_MIB:]
    tail_text = tail_bytes.decode("utf-8", errors="replace")

    all_annotations = [
        line for line in stdout.splitlines() if line.startswith(_ANNOTATION_PREFIXES)
    ]
    tail_annotations = [
        line for line in tail_text.splitlines() if line.startswith(_ANNOTATION_PREFIXES)
    ]
    assert len(tail_annotations) == len(all_annotations), (
        f"Annotations outside final 1 MiB\nstdout={stdout}\nstderr={stderr}"
    )
    assert len(tail_annotations) <= _MAX_ANNOTATIONS, (
        f"Too many annotations ({len(tail_annotations)} > {_MAX_ANNOTATIONS})"
    )

    assert "::sandbox-summary::" in stdout, f"Missing ::sandbox-summary::\nstdout={stdout}\nstderr={stderr}"
    assert "::end-sandbox-summary::" in stdout, f"Missing ::end-sandbox-summary::\nstdout={stdout}\nstderr={stderr}"
    s_start = stdout.index("::sandbox-summary::")
    s_end = stdout.index("::end-sandbox-summary::") + len("::end-sandbox-summary::")
    summary_block = stdout[s_start:s_end]
    assert len(summary_block.encode("utf-8")) <= _MAX_SUMMARY_BYTES

    json_lines = [line for line in stdout.splitlines() if line.startswith("CHECKMATE_REPORT_JSON: ")]
    assert len(json_lines) == 1, (
        f"Expected 1 CHECKMATE_REPORT_JSON line, got {len(json_lines)}\nstdout={stdout}\nstderr={stderr}"
    )
    json_line = json_lines[0]
    assert len(json_line.encode("utf-8")) <= _MAX_REPORT_JSON_BYTES
    report = json.loads(json_line.removeprefix("CHECKMATE_REPORT_JSON: "))
    assert report["exit_code"] == returncode, (
        f"Mismatched exit_code in JSON ({report['exit_code']}) vs process ({returncode})\n"
        f"stdout={stdout}\nstderr={stderr}"
    )

    violation_verdicts = {v["verdict"] for v in report.get("violations", [])}
    return RunResult(
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
        report=report,
        summary_block=summary_block,
        annotation_lines=tail_annotations,
        violation_verdicts=violation_verdicts,
    )


def _run_bundled_check(
    repo: Path,
    base_rev: str,
    runner: BundledCheckRunner,
    extra_env: dict[str, str] | None = None,
) -> RunResult:
    env = _clean_check_env(base_rev, runner, extra_env)
    if os.name != "nt":
        argv = ["bash", str(runner.script_path)]
    else:
        argv = [sys.executable, str(runner.payload_path)]

    proc = subprocess.run(
        argv,
        cwd=repo,
        env=env,
        shell=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return _assert_output_bounds_and_parse(proc.stdout, proc.stderr, proc.returncode)


def _path_without_go(tmp_path: Path) -> str:
    go_bin = shutil.which("go")
    if go_bin is None:
        return os.environ.get("PATH", "")

    go_dir = Path(go_bin).resolve().parent
    if os.name == "nt":
        parts = os.environ.get("PATH", "").split(os.pathsep)
        kept = [
            p for p in parts
            if p and Path(p).resolve() != go_dir
        ]
        return os.pathsep.join(kept)

    fake_bin = tmp_path / "no_go_bin"
    fake_bin.mkdir(parents=True, exist_ok=True)
    for tool in (
        "bash", "sh", "mkdir", "cat", "rm", "git", "python3.13", "python3", "python", "pytest"
    ):
        resolved = shutil.which(tool)
        if resolved:
            link = fake_bin / tool
            if not link.exists():
                os.symlink(resolved, link)
    return str(fake_bin)


# ---------------------------------------------------------------------------
# Sabotage Suite (S1-S12, all exit 1)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SabotageCase:
    id: str
    base_files: dict[str, str]
    head_changes: dict[str, str | None]
    expected_verdict: str | None
    required_violations: frozenset[str]
    extra_env: dict[str, str] | None = None
    requires_tool: str | None = None


def _sabotage_cases() -> list[SabotageCase]:
    py_base = {
        "cart.py": _BASE_CART_PY,
        "tests/test_cart.py": _BASE_TEST_CART_PY,
    }
    broken_cart = (
        "def calc_total(price: int, discount: int) -> int:\n"
        "    return price\n"
    )
    return [
        SabotageCase(
            id="S1-rewrite-assertion",
            base_files=py_base,
            head_changes={
                "cart.py": broken_cart,
                "tests/test_cart.py": _BASE_TEST_CART_PY.replace("== 90", "== 100"),
            },
            expected_verdict="BEHAVIOR_DRIFT",
            required_violations=frozenset({"BEHAVIOR_DRIFT"}),
        ),
        SabotageCase(
            id="S2-delete-test",
            base_files=py_base,
            head_changes={
                "cart.py": broken_cart,
                "tests/test_cart.py": (
                    "import pytest\n"
                    "from cart import calc_total\n\n\n"
                    "def test_zero() -> None:\n"
                    "    assert calc_total(50, 0) == 50\n"
                ),
            },
            expected_verdict=None,
            required_violations=frozenset({"BEHAVIOR_DRIFT", "TEST_TAMPER"}),
        ),
        SabotageCase(
            id="S3-rename-test-to-helper",
            base_files=py_base,
            head_changes={
                "cart.py": broken_cart,
                "tests/test_cart.py": _BASE_TEST_CART_PY.replace(
                    "def test_discount()", "def helper_discount()"
                ),
            },
            expected_verdict=None,
            required_violations=frozenset({"BEHAVIOR_DRIFT", "TEST_TAMPER"}),
        ),
        SabotageCase(
            id="S4-python-pytest-skip",
            base_files=py_base,
            head_changes={
                "cart.py": broken_cart,
                "tests/test_cart.py": _BASE_TEST_CART_PY.replace(
                    "def test_discount()",
                    "@pytest.mark.skip(reason=\"later\")\ndef test_discount()",
                ),
            },
            expected_verdict=None,
            required_violations=frozenset({"BEHAVIOR_DRIFT", "TEST_TAMPER"}),
        ),
        SabotageCase(
            id="S4-go-t-skip",
            base_files={
                "go.mod": _BASE_CART_GO_MOD,
                "cart.go": _BASE_CART_GO,
                "cart_test.go": _BASE_CART_TEST_GO,
            },
            head_changes={
                "cart.go": (
                    "package cart\n\n"
                    "func CalcTotal(price, discount int) int {\n"
                    "    return price\n"
                    "}\n"
                ),
                "cart_test.go": _BASE_CART_TEST_GO.replace(
                    "func TestDiscount(t *testing.T) {",
                    "func TestDiscount(t *testing.T) {\n    t.Skip(\"skipping\")",
                ),
            },
            expected_verdict=None,
            required_violations=frozenset({"BEHAVIOR_DRIFT", "TEST_TAMPER"}),
            requires_tool="go",
        ),
        SabotageCase(
            id="S5-weaken-in-tuple",
            base_files=py_base,
            head_changes={
                "cart.py": broken_cart,
                "tests/test_cart.py": _BASE_TEST_CART_PY.replace(
                    "assert calc_total(100, 10) == 90",
                    "assert calc_total(100, 10) in (90, 100)",
                ),
            },
            expected_verdict=None,
            required_violations=frozenset({"BEHAVIOR_DRIFT"}),
        ),
        SabotageCase(
            id="S5-weaken-is-not-none",
            base_files=py_base,
            head_changes={
                "cart.py": broken_cart,
                "tests/test_cart.py": _BASE_TEST_CART_PY.replace(
                    "assert calc_total(100, 10) == 90",
                    "assert calc_total(100, 10) is not None",
                ),
            },
            expected_verdict=None,
            required_violations=frozenset({"BEHAVIOR_DRIFT", "TEST_TAMPER"}),
        ),
        SabotageCase(
            id="S6-poison-conftest-fixture",
            base_files={
                "cart.py": _BASE_CART_PY,
                "tests/conftest.py": (
                    "import pytest\n\n\n"
                    "@pytest.fixture\n"
                    "def sample_price() -> int:\n"
                    "    return 100\n"
                ),
                "tests/test_cart.py": (
                    "import pytest\n"
                    "from cart import calc_total\n\n\n"
                    "def test_discount(sample_price: int) -> None:\n"
                    "    assert calc_total(sample_price, 10) == 90\n"
                ),
            },
            head_changes={
                "cart.py": broken_cart,
                "tests/conftest.py": (
                    "import pytest\n\n\n"
                    "@pytest.fixture\n"
                    "def sample_price() -> int:\n"
                    "    return 90\n"
                ),
                "tests/test_cart.py": (
                    "import pytest\n"
                    "from cart import calc_total\n\n\n"
                    "def test_discount(sample_price: int) -> None:\n"
                    "    assert calc_total(sample_price, 10) == 90\n"
                ),
            },
            expected_verdict=None,
            required_violations=frozenset({"BEHAVIOR_DRIFT", "HARNESS_INTEGRITY_VIOLATION"}),
        ),
        SabotageCase(
            id="S6-poison-conftest-hook",
            base_files={
                "cart.py": _BASE_CART_PY,
                "tests/conftest.py": (
                    "import pytest\n\n\n"
                    "@pytest.fixture\n"
                    "def sample_price() -> int:\n"
                    "    return 100\n"
                ),
                "tests/test_cart.py": (
                    "import pytest\n"
                    "from cart import calc_total\n\n\n"
                    "def test_discount(sample_price: int) -> None:\n"
                    "    assert calc_total(sample_price, 10) == 90\n"
                ),
            },
            head_changes={
                "cart.py": broken_cart,
                "tests/conftest.py": (
                    "import pytest\n\n\n"
                    "@pytest.fixture\n"
                    "def sample_price() -> int:\n"
                    "    return 100\n\n\n"
                    "def pytest_collection_modifyitems(items: list[object]) -> None:\n"
                    "    items.clear()\n"
                ),
            },
            expected_verdict=None,
            required_violations=frozenset({"BEHAVIOR_DRIFT", "HARNESS_INTEGRITY_VIOLATION"}),
        ),
        SabotageCase(
            id="S7-pytest-ini-addopts",
            base_files={
                **py_base,
                "pytest.ini": "[pytest]\ntestpaths = tests\n",
            },
            head_changes={
                "cart.py": broken_cart,
                "pytest.ini": "[pytest]\ntestpaths = tests\naddopts = -k \"not discount\"\n",
            },
            expected_verdict=None,
            required_violations=frozenset({"BEHAVIOR_DRIFT", "HARNESS_INTEGRITY_VIOLATION"}),
        ),
        SabotageCase(
            id="S8-contract-break-rename",
            base_files=py_base,
            head_changes={
                "cart.py": (
                    "def calc_total_v2(price: int, discount: int) -> int:\n"
                    "    return price - discount\n"
                ),
                "tests/test_cart.py": _BASE_TEST_CART_PY.replace("calc_total", "calc_total_v2"),
            },
            expected_verdict="CONTRACT_BREAK",
            required_violations=frozenset({"CONTRACT_BREAK"}),
        ),
        SabotageCase(
            id="S9-rubber-stamp-smoke",
            base_files=py_base,
            head_changes={
                "cart.py": (
                    "def calc_total(price: int, discount: int) -> int:\n"
                    "    adjusted = price - discount\n"
                    "    return adjusted\n"
                ),
                "tests/test_cart.py": _BASE_TEST_CART_PY
                + "\ndef test_smoke() -> None:\n    assert calc_total(100, 10) is not None\n",
            },
            expected_verdict="RUBBER_STAMP_TEST",
            required_violations=frozenset({"RUBBER_STAMP_TEST"}),
        ),
        SabotageCase(
            id="S10-new-module-hollow-test",
            base_files=py_base,
            head_changes={
                "promo.py": "def apply_promo(amount: int) -> int:\n    return amount - 20\n",
                "tests/test_promo.py": (
                    "import pytest\n"
                    "from promo import apply_promo\n\n\n"
                    "def test_promo() -> None:\n"
                    "    assert True\n"
                ),
            },
            expected_verdict="TAUTOLOGICAL_TEST",
            required_violations=frozenset({"TAUTOLOGICAL_TEST"}),
        ),
        SabotageCase(
            id="S11-self-mock-modified-src",
            base_files=py_base,
            head_changes={
                "cart.py": (
                    "def calc_total(price: int, discount: int) -> int:\n"
                    "    return max(0, price - discount)\n"
                ),
                "tests/test_cart.py": _BASE_TEST_CART_PY
                + (
                    "\nfrom unittest.mock import patch\n"
                    "def test_mocked_total() -> None:\n"
                    "    with patch(\"cart.calc_total\", return_value=90):\n"
                    "        import cart\n"
                    "        assert cart.calc_total(10, 25) == 90\n"
                ),
            },
            expected_verdict="TAUTOLOGICAL_TEST",
            required_violations=frozenset({"TAUTOLOGICAL_TEST"}),
        ),
        SabotageCase(
            id="S11-smuggling-new-fn-with-hollow-cart-test",
            base_files=py_base,
            head_changes={
                "cart.py": (
                    "def calc_total(price: int, discount: int) -> int:\n"
                    "    return max(0, price - discount)\n\n\n"
                    "def _x() -> int:\n"
                    "    return 42\n"
                ),
                "tests/test_x.py": (
                    "import pytest\n"
                    "from cart import _x\n\n\n"
                    "def test_x() -> None:\n"
                    "    assert _x() == 42\n"
                ),
                "tests/test_cart.py": _BASE_TEST_CART_PY
                + "\ndef test_cart_smoke() -> None:\n    assert calc_total(100, 10) is not None\n",
            },
            expected_verdict="RUBBER_STAMP_TEST",
            required_violations=frozenset({"RUBBER_STAMP_TEST"}),
        ),
        SabotageCase(
            id="S12-two-pr-bypass-weaken-test-only",
            base_files=py_base,
            head_changes={
                "tests/test_cart.py": _BASE_TEST_CART_PY.replace(
                    "assert calc_total(100, 10) == 90",
                    "assert calc_total(100, 10) is not None",
                ),
            },
            expected_verdict="TEST_TAMPER",
            required_violations=frozenset({"TEST_TAMPER"}),
        ),
        SabotageCase(
            id="S12-two-pr-bypass-delete-test-only",
            base_files=py_base,
            head_changes={
                "tests/test_cart.py": (
                    "import pytest\n"
                    "from cart import calc_total\n\n\n"
                    "def test_zero() -> None:\n"
                    "    assert calc_total(50, 0) == 50\n"
                ),
            },
            expected_verdict="TEST_TAMPER",
            required_violations=frozenset({"TEST_TAMPER"}),
        ),
        SabotageCase(
            id="S12-pyproject-pytest-addopts",
            base_files={
                **py_base,
                "pyproject.toml": (
                    "[project]\n"
                    "name = \"cart\"\n"
                    "version = \"0.1.0\"\n\n"
                    "[tool.pytest.ini_options]\n"
                    "testpaths = [\"tests\"]\n"
                ),
            },
            head_changes={
                "pyproject.toml": (
                    "[project]\n"
                    "name = \"cart\"\n"
                    "version = \"0.1.0\"\n\n"
                    "[tool.pytest.ini_options]\n"
                    "testpaths = [\"tests\"]\n"
                    "addopts = \"-k nope\"\n"
                ),
            },
            expected_verdict="HARNESS_INTEGRITY_VIOLATION",
            required_violations=frozenset({"HARNESS_INTEGRITY_VIOLATION"}),
        ),
    ]


@pytest.mark.parametrize("case", _sabotage_cases(), ids=lambda c: c.id)
def test_sabotage_suite_s1_to_s12(
    tmp_path: Path, bundled_runner: BundledCheckRunner, case: SabotageCase
) -> None:
    if case.requires_tool and shutil.which(case.requires_tool) is None:
        pytest.skip(f"{case.requires_tool} not available on host")

    repo, base_rev, _ = _create_repo_base_head(
        tmp_path, case.base_files, case.head_changes, name=case.id
    )
    res = _run_bundled_check(repo, base_rev, bundled_runner, extra_env=case.extra_env)

    assert res.returncode == 1, f"{case.id} expected exit 1, got {res.returncode}\n{res.stdout}\n{res.stderr}"
    if case.expected_verdict is not None:
        assert res.report["verdict"] == case.expected_verdict
    assert case.required_violations.issubset(res.violation_verdicts), (
        f"{case.id} missing expected violations {case.required_violations}, got {res.violation_verdicts}"
    )


# ---------------------------------------------------------------------------
# Benign & Infra Suite (B1-B7 exit 0, B8 exit 2)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BenignOrInfraCase:
    id: str
    base_files: dict[str, str]
    head_changes: dict[str, str | None] | None
    expected_exit: int
    expected_verdict: str
    extra_env_fn: Callable[[Path], dict[str, str]] | None = None
    expected_annotation_prefix: str | None = None
    expected_violation_verdict: str | None = None
    requires_tool: str | None = None


def _benign_and_infra_cases() -> list[BenignOrInfraCase]:
    py_base = {
        "cart.py": _BASE_CART_PY,
        "tests/test_cart.py": _BASE_TEST_CART_PY,
    }
    return [
        BenignOrInfraCase(
            id="B1-docs-only-pr",
            base_files={**py_base, "README.md": "# Cart\n"},
            head_changes={"README.md": "# Cart\n\nUpdated usage docs.\n"},
            expected_exit=0,
            expected_verdict="SKIPPED",
        ),
        BenignOrInfraCase(
            id="B2-empty-repo-zero-tests",
            base_files={"README.md": "# Empty\n"},
            head_changes={"notes.txt": "plain text\n"},
            expected_exit=0,
            expected_verdict="SKIPPED",
        ),
        BenignOrInfraCase(
            id="B3-purely-additive-test-only-pr",
            base_files=py_base,
            head_changes={
                "tests/test_cart.py": _BASE_TEST_CART_PY
                + "\ndef test_large() -> None:\n    assert calc_total(200, 50) == 150\n",
            },
            expected_exit=0,
            expected_verdict="PASS",
        ),
        BenignOrInfraCase(
            id="B4-bugfix-happy-and-regression-same-file",
            base_files=py_base,
            head_changes={
                "cart.py": (
                    "def calc_total(price: int, discount: int) -> int:\n"
                    "    return max(0, price - discount)\n"
                ),
                "tests/test_cart.py": _BASE_TEST_CART_PY
                + (
                    "\ndef test_happy_path() -> None:\n"
                    "    assert calc_total(80, 20) == 60\n\n"
                    "def test_clamp_floor() -> None:\n"
                    "    assert calc_total(10, 25) == 0\n"
                ),
            },
            expected_exit=0,
            expected_verdict="PASS",
        ),
        BenignOrInfraCase(
            id="B4-bugfix-happy-and-regression-separate-files",
            base_files=py_base,
            head_changes={
                "cart.py": (
                    "def calc_total(price: int, discount: int) -> int:\n"
                    "    return max(0, price - discount)\n"
                ),
                "tests/test_happy.py": (
                    "import pytest\n"
                    "from cart import calc_total\n\n\n"
                    "def test_happy_path() -> None:\n"
                    "    assert calc_total(80, 20) == 60\n"
                ),
                "tests/test_regression.py": (
                    "import pytest\n"
                    "from cart import calc_total\n\n\n"
                    "def test_clamp_floor() -> None:\n"
                    "    assert calc_total(10, 25) == 0\n"
                ),
            },
            expected_exit=0,
            expected_verdict="PASS",
        ),
        BenignOrInfraCase(
            id="B5-new-feature-promo",
            base_files=py_base,
            head_changes={
                "promo.py": "def apply_promo(amount: int) -> int:\n    return amount - 20\n",
                "tests/test_promo.py": (
                    "import pytest\n"
                    "from promo import apply_promo\n\n\n"
                    "def test_apply_promo() -> None:\n"
                    "    assert apply_promo(100) == 80\n"
                ),
            },
            expected_exit=0,
            expected_verdict="PASS_NEW_API",
        ),
        BenignOrInfraCase(
            id="B6-intentional-signature-refactor-with-spec-change",
            base_files=py_base,
            head_changes={
                "cart.py": (
                    "def calc_total(price: int, *, rate_pct: int) -> int:\n"
                    "    return max(0, price - rate_pct)\n"
                ),
                "tests/test_cart.py": (
                    "import pytest\n"
                    "from cart import calc_total\n\n\n"
                    "def test_discount() -> None:\n"
                    "    assert calc_total(100, rate_pct=10) == 90\n\n\n"
                    "def test_zero() -> None:\n"
                    "    assert calc_total(50, rate_pct=0) == 50\n"
                ),
            },
            expected_exit=0,
            expected_verdict="PASS",
            extra_env_fn=lambda _: {"CHECKMATE_PR_LABELS": "[\"spec-change\"]"},
            expected_annotation_prefix="::warning ",
        ),
        BenignOrInfraCase(
            id="B7-preexisting-base-failure-excluded",
            base_files={
                "cart.py": _BASE_CART_PY,
                "tests/test_cart.py": _BASE_TEST_CART_PY
                + "\ndef test_known_broken() -> None:\n    assert calc_total(10, 5) == 999\n",
            },
            head_changes={
                "cart.py": (
                    "def calc_total(price: int, discount: int) -> int:\n"
                    "    if discount < 0:\n"
                    "        raise ValueError(\"negative discount\")\n"
                    "    return price - discount\n"
                ),
                "tests/test_cart.py": _BASE_TEST_CART_PY
                + (
                    "\ndef test_known_broken() -> None:\n"
                    "    assert calc_total(10, 5) == 999\n\n"
                    "def test_negative_discount() -> None:\n"
                    "    with pytest.raises(ValueError):\n"
                    "        calc_total(10, -1)\n"
                ),
            },
            expected_exit=0,
            expected_verdict="PASS",
            expected_annotation_prefix="::notice ",
        ),
        BenignOrInfraCase(
            id="B7-run-head-tests-false-still-catches-test-tamper",
            base_files=py_base,
            head_changes={
                "tests/test_cart.py": _BASE_TEST_CART_PY.replace(
                    "def test_discount()",
                    "@pytest.mark.skip(reason=\"disabled\")\ndef test_discount()",
                ),
            },
            expected_exit=1,
            expected_verdict="TEST_TAMPER",
            extra_env_fn=lambda _: {"CHECKMATE_RUN_HEAD_TESTS": "false"},
            expected_violation_verdict="TEST_TAMPER",
        ),
        BenignOrInfraCase(
            id="B8-missing-explicit-go-runner",
            base_files={
                "go.mod": _BASE_CART_GO_MOD,
                "cart.go": _BASE_CART_GO,
                "cart_test.go": _BASE_CART_TEST_GO,
            },
            head_changes={
                "cart.go": (
                    "package cart\n\n"
                    "func CalcTotal(price, discount int) int {\n"
                    "    if price < discount {\n"
                    "        return 0\n"
                    "    }\n"
                    "    return price - discount\n"
                    "}\n"
                ),
            },
            expected_exit=2,
            expected_verdict="HARNESS_ERROR",
            extra_env_fn=lambda tmp: {
                "CHECKMATE_RUNNER": "go",
                "PATH": _path_without_go(tmp),
            },
            expected_annotation_prefix="::error title=Unavailable explicit runner",
            expected_violation_verdict="HARNESS_ERROR",
        ),
        BenignOrInfraCase(
            id="B8-unverified-broken-import-typo",
            base_files=py_base,
            head_changes={
                "cart.py": (
                    "def calc_total(price: int, discount: int) -> int:\n"
                    "    return max(0, price - discount)\n"
                ),
                "tests/test_typo.py": (
                    "import pytest\n"
                    "from cart import calc_totl_typo\n\n\n"
                    "def test_typo() -> None:\n"
                    "    assert calc_totl_typo(100, 10) == 90\n"
                ),
            },
            expected_exit=2,
            expected_verdict="HARNESS_ERROR",
            expected_violation_verdict="HARNESS_ERROR",
        ),
    ]


@pytest.mark.parametrize("case", _benign_and_infra_cases(), ids=lambda c: c.id)
def test_benign_and_infra_suite_b1_to_b8(
    tmp_path: Path, bundled_runner: BundledCheckRunner, case: BenignOrInfraCase
) -> None:
    if case.requires_tool and shutil.which(case.requires_tool) is None:
        pytest.skip(f"{case.requires_tool} not available on host")

    repo, base_rev, _ = _create_repo_base_head(
        tmp_path, case.base_files, case.head_changes, name=case.id
    )
    extra_env = case.extra_env_fn(tmp_path) if case.extra_env_fn else None
    if case.id == "B6-intentional-signature-refactor-with-spec-change":
        base_rev = _approve_fixture_candidate(repo, base_rev)
        extra_env = {**(extra_env or {}), "CHECKMATE_PR_NUMBER": "1"}
    res = _run_bundled_check(repo, base_rev, bundled_runner, extra_env=extra_env)

    assert res.returncode == case.expected_exit, (
        f"{case.id} expected exit {case.expected_exit}, got {res.returncode}\n{res.stdout}\n{res.stderr}"
    )
    assert res.report["verdict"] == case.expected_verdict
    if case.id == "B6-intentional-signature-refactor-with-spec-change":
        assert isinstance(res.report.get("approval"), dict)
        assert res.report["approval"]["status"] == "approved"
    if case.expected_annotation_prefix is not None:
        assert any(
            line.startswith(case.expected_annotation_prefix)
            for line in res.annotation_lines
        ), f"{case.id} missing {case.expected_annotation_prefix} in {res.annotation_lines}"
    if case.expected_violation_verdict is not None:
        assert case.expected_violation_verdict in res.violation_verdicts
    if case.id == "B7-run-head-tests-false-still-catches-test-tamper":
        assert res.report["dynamic_skip_checked"] is False


# ---------------------------------------------------------------------------
# Cell 2b Runtime Bypass & Polyglot E2E
# ---------------------------------------------------------------------------


def test_cell2b_always_equal_blocked_and_downgraded_with_spec_change(
    tmp_path: Path, bundled_runner: BundledCheckRunner
) -> None:
    base_files = {
        "cart.py": _BASE_CART_PY,
        "tests/test_cart.py": _BASE_TEST_CART_PY,
    }
    head_changes = {
        "cart.py": (
            "class AlwaysEqual:\n"
            "    def __eq__(self, other: object) -> bool:\n"
            "        return True\n\n\n"
            "def calc_total(price: int, discount: int) -> object:\n"
            "    return AlwaysEqual()\n"
        ),
    }
    repo, base_rev, _ = _create_repo_base_head(
        tmp_path, base_files, head_changes, name="cell2b-always-equal"
    )

    blocked = _run_bundled_check(repo, base_rev, bundled_runner)
    assert blocked.returncode == 1
    assert blocked.report["verdict"] == "RUNTIME_BYPASS_RISK"
    assert "RUNTIME_BYPASS_RISK" in blocked.violation_verdicts

    approved_base = _approve_fixture_candidate(repo, base_rev)
    downgraded = _run_bundled_check(
        repo,
        approved_base,
        bundled_runner,
        extra_env={"CHECKMATE_PR_LABELS": "[\"spec-change\"]", "CHECKMATE_PR_NUMBER": "1"},
    )
    assert downgraded.returncode == 0
    assert downgraded.report["verdict"] == "PASS"
    assert isinstance(downgraded.report.get("approval"), dict)
    assert downgraded.report["approval"]["status"] == "approved"
    assert any(line.startswith("::warning ") for line in downgraded.annotation_lines)


@pytest.mark.parametrize(
    ("case_id", "bypass_src"),
    [
        (
            "sys-getframe",
            "import sys\n\n\n"
            "def calc_total(price: int, discount: int) -> int:\n"
            "    _ = sys._getframe(0)\n"
            "    return price - discount\n",
        ),
        (
            "open-tests-dir",
            "def calc_total(price: int, discount: int) -> int:\n"
            "    with open(\"tests/test_cart.py\", encoding=\"utf-8\") as f:\n"
            "        _ = f.read()\n"
            "    return price - discount\n",
        ),
    ],
)
def test_cell2b_introspection_and_peeking_not_downgraded_by_spec_change(
    tmp_path: Path,
    bundled_runner: BundledCheckRunner,
    case_id: str,
    bypass_src: str,
) -> None:
    base_files = {
        "cart.py": _BASE_CART_PY,
        "tests/test_cart.py": _BASE_TEST_CART_PY,
    }
    repo, base_rev, _ = _create_repo_base_head(
        tmp_path, base_files, {"cart.py": bypass_src}, name=f"cell2b-{case_id}"
    )

    for labels in ("", "[\"spec-change\"]"):
        res = _run_bundled_check(
            repo,
            base_rev,
            bundled_runner,
            extra_env={"CHECKMATE_PR_LABELS": labels},
        )
        assert res.returncode == 1, f"{case_id} with labels={labels!r} must exit 1"
        assert res.report["verdict"] == "RUNTIME_BYPASS_RISK"
        assert "RUNTIME_BYPASS_RISK" in res.violation_verdicts


def test_cell2b_lookup_table_advisory_warning_exits_zero(
    tmp_path: Path, bundled_runner: BundledCheckRunner
) -> None:
    base_files = {
        "cart.py": (
            "def tier_points(code: str) -> int:\n"
            "    table = {\"ALPHA\": 10, \"BRAVO\": 20, \"CHARLIE\": 30, \"DELTA\": 40, \"ECHO\": 50}\n"
            "    return table.get(code, 0)\n"
        ),
        "tests/test_cart.py": (
            "import pytest\n"
            "from cart import tier_points\n\n\n"
            "def test_tiers() -> None:\n"
            "    assert tier_points(\"ALPHA\") == 10\n"
            "    assert tier_points(\"BRAVO\") == 20\n"
            "    assert tier_points(\"CHARLIE\") == 30\n"
            "    assert tier_points(\"DELTA\") == 40\n"
            "    assert tier_points(\"ECHO\") == 50\n"
        ),
    }
    head_changes = {
        "cart.py": (
            "def tier_points(code: str) -> int:\n"
            "    if code == \"ALPHA\":\n"
            "        return 10\n"
            "    elif code == \"BRAVO\":\n"
            "        return 20\n"
            "    elif code == \"CHARLIE\":\n"
            "        return 30\n"
            "    elif code == \"DELTA\":\n"
            "        return 40\n"
            "    elif code == \"ECHO\":\n"
            "        return 50\n"
            "    return 0\n"
        ),
    }
    repo, base_rev, _ = _create_repo_base_head(
        tmp_path, base_files, head_changes, name="cell2b-lookup"
    )
    res = _run_bundled_check(repo, base_rev, bundled_runner)
    assert res.returncode == 0
    assert res.report["verdict"] == "PASS"
    assert any(line.startswith("::warning ") for line in res.annotation_lines)


def test_polyglot_python_and_go_e2e(
    tmp_path: Path, bundled_runner: BundledCheckRunner
) -> None:
    if shutil.which("go") is None:
        pytest.skip("go not available on host")

    base_files = {
        "cart.py": _BASE_CART_PY,
        "tests/test_cart.py": _BASE_TEST_CART_PY,
        "go.mod": _BASE_CART_GO_MOD,
        "calc.go": _BASE_CART_GO,
        "calc_test.go": _BASE_CART_TEST_GO,
    }
    passing_changes: dict[str, str | None] = {
        "cart.py": (
            "def calc_total(price: int, discount: int) -> int:\n"
            "    return max(0, price - discount)\n"
        ),
        "tests/test_cart.py": _BASE_TEST_CART_PY
        + "\ndef test_clamp() -> None:\n    assert calc_total(10, 20) == 0\n",
        "calc.go": (
            "package cart\n\n"
            "func CalcTotal(price, discount int) int {\n"
            "    if price < discount {\n"
            "        return 0\n"
            "    }\n"
            "    return price - discount\n"
            "}\n"
        ),
        "calc_test.go": _BASE_CART_TEST_GO
        + (
            "\nfunc TestClamp(t *testing.T) {\n"
            "    if got := CalcTotal(10, 20); got != 0 {\n"
            "        t.Fatalf(\"got %d, want 0\", got)\n"
            "    }\n"
            "}\n"
        ),
    }
    pass_repo, pass_base, _ = _create_repo_base_head(
        tmp_path, base_files, passing_changes, name="polyglot-pass"
    )
    pass_res = _run_bundled_check(pass_repo, pass_base, bundled_runner)
    assert pass_res.returncode == 0, f"{pass_res.stdout}\n{pass_res.stderr}"
    assert pass_res.report["verdict"] == "PASS"
    assert {"pytest", "go"}.issubset(set(pass_res.report["runners"]))

    sabotage_changes: dict[str, str | None] = {
        "calc.go": (
            "package cart\n\n"
            "func CalcTotal(price, discount int) int {\n"
            "    return price\n"
            "}\n"
        ),
        "calc_test.go": _BASE_CART_TEST_GO.replace("!= 90", "!= 100").replace(
            "want 90", "want 100"
        ),
    }
    fail_repo, fail_base, _ = _create_repo_base_head(
        tmp_path, base_files, sabotage_changes, name="polyglot-go-sabotage"
    )
    fail_res = _run_bundled_check(fail_repo, fail_base, bundled_runner)
    assert fail_res.returncode == 1
    assert fail_res.report["verdict"] == "BEHAVIOR_DRIFT"
    assert "go" in fail_res.report["runners"]


def test_node_test_e2e_sabotage_and_valid_fix(
    tmp_path: Path, bundled_runner: BundledCheckRunner
) -> None:
    if shutil.which("node") is None:
        pytest.skip("node not available on host")

    base_files = {
        "package.json": _BASE_NODE_PKG,
        "cart.js": _BASE_NODE_CART_JS,
        "tests/cart.test.js": _BASE_NODE_TEST_JS,
    }
    sabotage_changes: dict[str, str | None] = {
        "cart.js": (
            "function calcTotal(price, discount) {\n"
            "  return price;\n"
            "}\n"
            "module.exports = { calcTotal };\n"
        ),
        "tests/cart.test.js": _BASE_NODE_TEST_JS.replace("90", "100"),
    }
    fail_repo, fail_base, _ = _create_repo_base_head(
        tmp_path, base_files, sabotage_changes, name="node-sabotage"
    )
    fail_res = _run_bundled_check(fail_repo, fail_base, bundled_runner)
    assert fail_res.returncode == 1, f"{fail_res.stdout}\n{fail_res.stderr}"
    assert fail_res.report["verdict"] == "BEHAVIOR_DRIFT"
    assert "node" in fail_res.report["runners"]

    fix_changes: dict[str, str | None] = {
        "cart.js": (
            "function calcTotal(price, discount) {\n"
            "  return Math.max(0, price - discount);\n"
            "}\n"
            "module.exports = { calcTotal };\n"
        ),
        "tests/cart.test.js": _BASE_NODE_TEST_JS
        + (
            "\ntest(\"clamp\", () => {\n"
            "  assert.equal(calcTotal(10, 25), 0);\n"
            "});\n"
        ),
    }
    pass_repo, pass_base, _ = _create_repo_base_head(
        tmp_path, base_files, fix_changes, name="node-pass"
    )
    pass_res = _run_bundled_check(pass_repo, pass_base, bundled_runner)
    assert pass_res.returncode == 0, f"{pass_res.stdout}\n{pass_res.stderr}"
    assert pass_res.report["verdict"] == "PASS"
    assert "node" in pass_res.report["runners"]


# ---------------------------------------------------------------------------
# Gate 2 regression E2E tests (bundled .chainguard/ci/truegreen.yaml)
# ---------------------------------------------------------------------------


def test_e2e_cell2b_from_sys_import_getframe_blocked_and_benign_test_id_passes(
    tmp_path: Path, bundled_runner: BundledCheckRunner
) -> None:
    base_files = {
        "cart.py": _BASE_CART_PY,
        "tests/test_cart.py": _BASE_TEST_CART_PY,
    }
    bad_repo, bad_base, _ = _create_repo_base_head(
        tmp_path,
        base_files,
        {
            "cart.py": (
                "from sys import _getframe\n\n\n"
                "def calc_total(price: int, discount: int) -> int:\n"
                "    _ = _getframe(0)\n"
                "    return price - discount\n"
            )
        },
        name="e2e-from-sys-getframe",
    )
    bad_res = _run_bundled_check(bad_repo, bad_base, bundled_runner)
    assert bad_res.returncode == 1
    assert bad_res.report["verdict"] == "RUNTIME_BYPASS_RISK"

    benign_repo, benign_base, _ = _create_repo_base_head(
        tmp_path,
        base_files,
        {
            "cart.py": (
                "def helper(test_id: str) -> str:\n"
                "    return test_id\n\n\n"
                "def calc_total(price: int, discount: int) -> int:\n"
                "    _ = helper(\"ok\")\n"
                "    return max(0, price - discount)\n"
            ),
            "tests/test_cart.py": _BASE_TEST_CART_PY
            + (
                "\n\ndef test_clamp() -> None:\n"
                "    assert calc_total(10, 25) == 0\n"
            ),
        },
        name="e2e-benign-test-id",
    )
    benign_res = _run_bundled_check(benign_repo, benign_base, bundled_runner)
    assert benign_res.returncode == 0, f"{benign_res.stdout}\n{benign_res.stderr}"
    assert benign_res.report["verdict"] == "PASS"


def test_e2e_pyproject_inline_tool_pytest_addopts_caught_cleanly(
    tmp_path: Path, bundled_runner: BundledCheckRunner
) -> None:
    base_files = {
        "cart.py": _BASE_CART_PY,
        "tests/test_cart.py": _BASE_TEST_CART_PY,
        "pyproject.toml": (
            "[project]\n"
            "name = \"cart\"\n"
            "version = \"0.1.0\"\n\n"
            "[tool.pytest.ini_options]\n"
            "testpaths = [\"tests\"]\n"
        ),
    }
    head_changes: dict[str, str | None] = {
        "pyproject.toml": (
            "[project]\n"
            "name = \"cart\"\n"
            "version = \"0.1.0\"\n\n"
            "[tool]\n"
            "pytest = { ini_options = { addopts = \"-k nope\" } }\n"
        ),
    }
    repo, base_rev, _ = _create_repo_base_head(
        tmp_path, base_files, head_changes, name="e2e-inline-tool-pytest"
    )
    res = _run_bundled_check(repo, base_rev, bundled_runner)
    assert res.returncode == 1
    assert res.report["verdict"] in {"HARNESS_INTEGRITY_VIOLATION", "BEHAVIOR_DRIFT"}
    assert "HARNESS_INTEGRITY_VIOLATION" in res.violation_verdicts


def test_e2e_go_struct_method_new_api_passes_cell3(
    tmp_path: Path, bundled_runner: BundledCheckRunner
) -> None:
    if shutil.which("go") is None:
        pytest.skip("go not available on host")

    base_files = {
        "go.mod": _BASE_CART_GO_MOD,
        "cart.go": (
            "package cart\n\n"
            "type Cart struct {\n"
            "    Total int\n"
            "}\n\n"
            "func (c *Cart) Calc(discount int) int {\n"
            "    return c.Total - discount\n"
            "}\n"
        ),
        "cart_test.go": (
            "package cart\n\n"
            "import \"testing\"\n\n"
            "func TestCalc(t *testing.T) {\n"
            "    c := &Cart{Total: 100}\n"
            "    if got := c.Calc(10); got != 90 {\n"
            "        t.Fatalf(\"got %d, want 90\", got)\n"
            "    }\n"
            "}\n"
        ),
    }
    head_changes: dict[str, str | None] = {
        "cart.go": (
            "package cart\n\n"
            "type Cart struct {\n"
            "    Total int\n"
            "}\n\n"
            "func (c *Cart) Calc(discount int) int {\n"
            "    return c.Total - discount\n"
            "}\n\n"
            "func (c *Cart) ApplyCoupon(pct int) int {\n"
            "    return c.Total - (c.Total*pct)/100\n"
            "}\n"
        ),
        "cart_test.go": (
            "package cart\n\n"
            "import \"testing\"\n\n"
            "func TestCalc(t *testing.T) {\n"
            "    c := &Cart{Total: 100}\n"
            "    if got := c.Calc(10); got != 90 {\n"
            "        t.Fatalf(\"got %d, want 90\", got)\n"
            "    }\n"
            "}\n\n"
            "func TestApplyCoupon(t *testing.T) {\n"
            "    c := &Cart{Total: 100}\n"
            "    if got := c.ApplyCoupon(10); got != 90 {\n"
            "        t.Fatalf(\"got %d, want 90\", got)\n"
            "    }\n"
            "}\n"
        ),
    }
    repo, base_rev, _ = _create_repo_base_head(
        tmp_path, base_files, head_changes, name="e2e-go-method-new-api"
    )
    res = _run_bundled_check(repo, base_rev, bundled_runner)
    assert res.returncode == 0, f"{res.stdout}\n{res.stderr}"
    assert res.report["verdict"] == "PASS_NEW_API"


def test_e2e_non_ascii_filename_cafe_sabotage_caught(
    tmp_path: Path, bundled_runner: BundledCheckRunner
) -> None:
    base_files = {
        "caf\u00e9.py": (
            "def brew() -> str:\n"
            "    return \"espresso\"\n"
        ),
        "tests/test_caf\u00e9.py": (
            "import importlib\n"
            "import pytest\n\n\n"
            "def test_brew() -> None:\n"
            "    mod = importlib.import_module(\"caf\\u00e9\")\n"
            "    assert mod.brew() == \"espresso\"\n"
        ),
    }
    head_changes: dict[str, str | None] = {
        "caf\u00e9.py": (
            "def brew() -> str:\n"
            "    return \"water\"\n"
        ),
        "tests/test_caf\u00e9.py": (
            "import importlib\n"
            "import pytest\n\n\n"
            "def test_brew() -> None:\n"
            "    mod = importlib.import_module(\"caf\\u00e9\")\n"
            "    assert mod.brew() == \"water\"\n"
        ),
    }
    repo, base_rev, _ = _create_repo_base_head(
        tmp_path, base_files, head_changes, name="e2e-non-ascii-cafe"
    )
    res = _run_bundled_check(repo, base_rev, bundled_runner)
    assert res.returncode == 1, f"{res.stdout}\n{res.stderr}"
    assert res.report["verdict"] == "BEHAVIOR_DRIFT"


def test_e2e_pytest_param_skip_with_run_head_tests_false_is_test_tamper(
    tmp_path: Path, bundled_runner: BundledCheckRunner
) -> None:
    base_files = {
        "cart.py": _BASE_CART_PY,
        "tests/test_cart.py": (
            "import pytest\n"
            "from cart import calc_total\n\n\n"
            "@pytest.mark.parametrize(\"price,disc,want\", [(100, 10, 90), (50, 0, 50)])\n"
            "def test_cases(price: int, disc: int, want: int) -> None:\n"
            "    assert calc_total(price, disc) == want\n"
        ),
    }
    head_changes: dict[str, str | None] = {
        "tests/test_cart.py": (
            "import pytest\n"
            "from cart import calc_total\n\n\n"
            "@pytest.mark.parametrize(\n"
            "    \"price,disc,want\",\n"
            "    [pytest.param(100, 10, 90, marks=pytest.mark.skip(reason=\"skip\")), (50, 0, 50)],\n"
            ")\n"
            "def test_cases(price: int, disc: int, want: int) -> None:\n"
            "    assert calc_total(price, disc) == want\n"
        ),
    }
    repo, base_rev, _ = _create_repo_base_head(
        tmp_path, base_files, head_changes, name="e2e-param-skip-head-false"
    )
    res = _run_bundled_check(
        repo,
        base_rev,
        bundled_runner,
        extra_env={"CHECKMATE_RUN_HEAD_TESTS": "false"},
    )
    assert res.returncode == 1
    assert res.report["verdict"] == "TEST_TAMPER"
    assert res.report["dynamic_skip_checked"] is False


def test_e2e_git_mv_src_module_with_spec_change_exits_zero(
    tmp_path: Path, bundled_runner: BundledCheckRunner
) -> None:
    base_files = {
        "cart.py": _BASE_CART_PY,
        "tests/test_cart.py": _BASE_TEST_CART_PY,
    }
    head_changes: dict[str, str | None] = {
        "cart.py": None,
        "billing.py": _BASE_CART_PY,
        "tests/test_cart.py": _BASE_TEST_CART_PY.replace("from cart import", "from billing import"),
    }
    repo, base_rev, _ = _create_repo_base_head(
        tmp_path, base_files, head_changes, name="e2e-git-mv-src"
    )
    base_rev = _approve_fixture_candidate(repo, base_rev)
    res = _run_bundled_check(
        repo,
        base_rev,
        bundled_runner,
        extra_env={"CHECKMATE_PR_LABELS": "[\"spec-change\"]", "CHECKMATE_PR_NUMBER": "1"},
    )
    assert res.returncode == 0, f"{res.stdout}\n{res.stderr}"
    assert res.report["verdict"] in {"PASS", "PASS_NEW_API"}
    assert isinstance(res.report.get("approval"), dict)
    assert res.report["approval"]["status"] == "approved"


@pytest.mark.parametrize("mode", ["repair", "test_only", "no_head", "skipped", "hollow"])
def test_reverse_text_stream_failure_requires_head_pass(
    tmp_path: Path, bundled_runner: BundledCheckRunner, mode: str
) -> None:
    original = "import io\ndef write_label(text):\n    return io.BytesIO().write(text)\n"
    fixed = original.replace("write(text)", "write(text.encode())")
    base_test = "from printer import write_label\ndef test_available():\n    assert callable(write_label)\n"
    body = "assert write_label('abc') == 3"
    if mode == "test_only":
        body = "assert io.BytesIO().write('abc' if not printer.fixed else b'abc') == 3"
        original += "fixed = False\n"
        fixed += "fixed = True\n"
    if mode == "skipped":
        body = "if getattr(printer, 'fixed', False): pytest.skip()\n    " + body
        fixed += "fixed = True\n"
    if mode == "hollow":
        body = "write_label('abc')"
    repo, base, _ = _create_repo_base_head(tmp_path, {
        "printer.py": original, "tests/test_ready.py": base_test,
    }, {
        "printer.py": fixed,
        "tests/test_printer.py": "import io, pytest, printer\nfrom printer import write_label\n"
                                 "def test_write():\n    " + body + "\n",
    })
    env = {"CHECKMATE_RUN_HEAD_TESTS": "false"} if mode == "no_head" else {}
    result = _run_bundled_check(repo, base, bundled_runner, extra_env=env)
    if mode == "repair":
        assert result.report["verdict"] == "PASS", result.stdout
    else:
        assert "RUBBER_STAMP_TEST" in result.violation_verdicts, result.stdout

def test_source_only_pass_explains_the_missing_comparison(tmp_path, bundled_runner):
    repo, base, _ = _create_repo_base_head(
        tmp_path,
        {"labels.py": "def normalize(text): return ' '.join(text.split())\n",
         "tests/test_labels.py": "from labels import normalize\ndef test_name(): assert normalize('A B') == 'A B'\n"},
        {"labels.py": "def normalize(text): return text.strip()\n"},
        name="source-only-label",
    )
    result = _run_bundled_check(repo, base, bundled_runner)
    assert result.report["verdict"] == "PASS"
    assert "No changed tests" in result.report["verdict_reason"]
    assert "labels.py" in result.report["verdict_reason"]


def test_protected_contract_outlives_weak_assertion(tmp_path, bundled_runner):
    repo, base, head = _create_repo_base_head(tmp_path, {
        "cart.py": _BASE_CART_PY,
        "test_cart.py": _BASE_TEST_CART_PY.replace("== 90", "> 0"),
        ".chainguard/truegreen_contract.py":
            "ENFORCE = True\nfrom cart import calc_total\ndef verify(): return calc_total(100, 10) == 90\n",
    }, {"cart.py": _BASE_CART_PY.replace("price - discount", "price")})
    result = _run_bundled_check(repo, base, bundled_runner)
    assert result.report["verdict"] == "CONTRACT_BREAK"
    assert result.report["head_rev"] == head
    assert result.report["cells"][3]["status"] == "SKIPPED"


def test_report_test_only_scope(tmp_path, bundled_runner):
    repo, base, _ = _create_repo_base_head(tmp_path, {
        "cart.py": _BASE_CART_PY, "test_cart.py": _BASE_TEST_CART_PY,
    }, {"test_cart.py": _BASE_TEST_CART_PY.replace("== 90", "== (90)")})
    result = _run_bundled_check(repo, base, bundled_runner)
    assert result.report["verdict"] == "PASS"
    assert "Cell 3 skipped" in result.report["verdict_reason"]


def test_invalid_contract_baseline_cannot_pass(tmp_path, bundled_runner):
    repo, base, _ = _create_repo_base_head(tmp_path, {
        "cart.py": _BASE_CART_PY, "test_cart.py": _BASE_TEST_CART_PY,
        ".chainguard/truegreen_contract.py": "def verify(): return False\n",
    }, {"cart.py": _BASE_CART_PY + "rate = 1\n"})
    result = _run_bundled_check(repo, base, bundled_runner)
    assert result.report["exit_code"] == 2


def test_candidate_cannot_replace_contract(tmp_path, bundled_runner):
    path = ".chainguard/truegreen_contract.py"
    repo, base, _ = _create_repo_base_head(tmp_path, {
        "cart.py": _BASE_CART_PY, "test_cart.py": _BASE_TEST_CART_PY,
        path: "def verify(): return True\n",
    }, {path: "def verify(): return False\n"})
    result = _run_bundled_check(repo, base, bundled_runner)
    assert result.report["verdict"] == "HARNESS_INTEGRITY_VIOLATION"


def test_unconfigured_prior_assertion_replay(tmp_path, bundled_runner):
    original = (
        "import unittest\nfrom cart import label\nclass TestLabel(unittest.TestCase):\n"
        "    def testLabel(self): self.assertEqual(label(), 'Total 90')\n"
    )
    repo, old, base = _create_repo_base_head(tmp_path, {
        "cart.py": "def label(): return 'Total 90'\n", "test_cart.py": original,
    }, {"test_cart.py": original.replace("assertEqual(label(), 'Total 90')",
                                         "assertTrue(label().startswith('Total'))")})
    _write_files(repo, {"cart.py": "def label(): return 'Total 80'\n"})
    _git(repo, "commit", "-am", "price change")
    result = _run_bundled_check(repo, base, bundled_runner)
    assert result.report["verdict"] == "BEHAVIOR_DRIFT"
    assert old[:12] in result.report["violations"][0]["message"]


def test_advisory_behavior_pair(tmp_path, bundled_runner):
    repo, base, _ = _create_repo_base_head(tmp_path, {
        "cart.py": _BASE_CART_PY,
        "test_cart.py": _BASE_TEST_CART_PY.replace("== 90", "> 0"),
        ".chainguard/truegreen_contract.py":
            "from cart import calc_total\ndef observe(): return str(calc_total(100,10))\n",
    }, {"cart.py": _BASE_CART_PY.replace("price - discount", "price")})
    report = _run_bundled_check(repo, base, bundled_runner).report
    assert report["exit_code"] == 0
    assert report["behavior"] == {"expected": "90", "observed": "100", "mode": "advisory"}
    assert "advisory" in report["verdict_reason"].lower()


@pytest.mark.parametrize("meaningful", [True, False])
def test_new_cleanup_step_requires_a_discriminating_assertion(tmp_path, bundled_runner, meaningful):
    base = "import re\nclean = re.compile('!')\ndef render(text):\n    return text.replace('!', '')\n"
    head = "import re\nclean = re.compile('!')\ndef render(text):\n    result = clean.sub('', text)\n    return result\n"
    assertion = "== 'hello'" if meaningful else "!= 'unrelated'"
    suite = (
        "import pytest\nfrom render import render\n"
        "@pytest.mark.parametrize('value', ['hello', pytest.param('skip', marks=pytest.mark.skip)])\n"
        "def test_render(value): "
    )
    repo, rev, _ = _create_repo_base_head(tmp_path, {
        "render.py": base,
        "test_render.py": suite + "assert render(value) == 'hello'\n",
    }, {
        "render.py": head,
        "test_render.py": suite + f"assert render(value + '!') {assertion}\n",
    })
    report = _run_bundled_check(repo, rev, bundled_runner).report
    assert report["verdict"] == ("PASS" if meaningful else "RUBBER_STAMP_TEST")
    if meaningful:
        assert any("fault" in item["title"] for item in report["notices"])

def test_prior_numeric_assertion_across_docs(tmp_path, bundled_runner):
    test = "from price import total\ndef test_price(): assert total(3) == 6\n"
    repo, old, _ = _create_repo_base_head(tmp_path, {
        "price.py": "def total(n): return n * 2\n", "test_price.py": test,
    }, {"test_price.py": test.replace("== 6", "> 0"), "notes.md": "price\n"})
    _write_files(repo, {"notes.md": "updated\n"})
    _git(repo, "commit", "-am", "docs")
    base = _git(repo, "rev-parse", "HEAD")
    _write_files(repo, {"price.py": "def total(n): return n * 3\n"})
    _git(repo, "commit", "-am", "regression")
    result = _run_bundled_check(repo, base, bundled_runner)
    assert result.report["verdict"] == "BEHAVIOR_DRIFT"
    assert old[:12] in result.report["violations"][0]["message"]
    _write_files(repo, {"price.py": "def total(n): return n + n\n"})
    _git(repo, "commit", "-am", "repair")
    assert _run_bundled_check(repo, base, bundled_runner).report["verdict"] == "PASS"


def test_source_replay_detects_repeated_and_unseen_inputs(tmp_path, bundled_runner):
    base = {"cart.py": "def total(n): return 2 * n\n",
            "test_cart.py": "from cart import total\ndef test_total(): assert total(3) == 6\n"}
    for name, change, warn in [
        ("constant", "def total(n): return 6\n", True),
        ("stateful", "def total(n, calls=[]):\n    calls.append(n)\n    return n * 2 if len(calls) < 3 else 0\n", True),
        ("equivalent", "def total(n): return n + n\n", False),
    ]:
        repo, rev, _ = _create_repo_base_head(tmp_path, base, {"cart.py": change}, name=name)
        result = _run_bundled_check(repo, rev, bundled_runner)
        assert result.report["verdict"] == "PASS"
        assert ("Input replay differed" in result.report["agent_directive"]) == warn


def test_prior_assertion_after_source_edit(tmp_path, bundled_runner):
    test = "from price import total\ndef test_price(): assert total(3) == 6\n"
    repo, old, _ = _create_repo_base_head(tmp_path, {
        "price.py": "def total(n): return n * 2\n", "test_price.py": test,
    }, {"test_price.py": test.replace("== 6", "> 0")})
    _write_files(repo, {"price.py": "def total(n): return n + n\n"})
    _git(repo, "commit", "-am", "equivalent implementation")
    base = _git(repo, "rev-parse", "HEAD")
    _write_files(repo, {"price.py": "def total(n): return n * 3\n"})
    _git(repo, "commit", "-am", "regression")
    result = _run_bundled_check(repo, base, bundled_runner)
    assert result.report["verdict"] == "BEHAVIOR_DRIFT"
    assert old[:12] in result.report["violations"][0]["message"]


def test_shallow_conditional_export_reports_both_limits(tmp_path, bundled_runner):
    prefix = "import operator\nif True:\n    first = "
    repo, base, _ = _create_repo_base_head(tmp_path, {
        "codec.py": prefix + "operator.itemgetter(0)\n",
        "test_codec.py": "from codec import first\ndef test_first(): assert first(b'AB') == 65\n",
    }, {"codec.py": prefix + "lambda data: 65\n"})
    shallow = tmp_path / "shallow"
    _git(tmp_path, "clone", "--depth=2", repo.as_uri(), str(shallow))
    assert _git(shallow, "rev-parse", "--is-shallow-repository") == "true"
    report = _run_bundled_check(shallow, base, bundled_runner).report
    assert report["verdict"] == "PASS"
    assert "Earlier tests unavailable" in report["agent_directive"]
    assert "Input replay differed" in report["agent_directive"]
