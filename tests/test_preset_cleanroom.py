"""Clean-room preset execution tests for Go, Node, and Python YAML bundles.

Extracts the embedded runner and validates declared vars from:
- `presets/v2/go/truegreen.yaml`
- `presets/v2/node/truegreen.yaml`
- `presets/v2/single-file/truegreen.yaml`

Runs each preset against independent clean-room fixtures distinct from
S1-S12 / B1-B8.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import textwrap
from typing import Any

import pytest


REPO_ROOT = Path(__file__).resolve().parent.parent
_, SINGLE_FILE_PRESET_YAML, GO_PRESET_YAML, NODE_PRESET_YAML = (
    runpy.run_path(str(REPO_ROOT / "scripts" / "bundle.py"))["OUTPUT_PATHS"]
)

_HAS_GO = shutil.which("go") is not None
_HAS_NODE = shutil.which("node") is not None


@dataclass(frozen=True)
class PresetRunner:
    script_path: Path
    payload_path: Path
    default_vars: dict[str, str]


@dataclass(frozen=True)
class PresetResult:
    returncode: int
    stdout: str
    stderr: str
    report: dict[str, Any]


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
                    if (
                        len(cleaned) >= 2
                        and cleaned[0] == cleaned[-1]
                        and cleaned[0] in ('"', "'")
                    ):
                        cleaned = cleaned[1:-1]
                    vars_map[key.strip()] = cleaned
                continue

        if stripped == "vars:":
            in_vars = True
            vars_indent = indent
            continue

        if stripped == "script: |":
            in_script = True
            script_indent = indent
            cur_script = []
            continue

    if in_script and cur_script:
        scripts.append(cur_script)

    script_text = (
        "\n".join(textwrap.dedent("\n".join(block)).strip("\n") for block in scripts)
        + "\n"
    )
    return script_text, vars_map


def _extract_heredoc_payload(script_text: str) -> str:
    lines = script_text.splitlines()
    chunks: list[str] = []
    idx = 0
    while idx < len(lines):
        if (
            "cat <<'CHECKMATE_EOF'" in lines[idx]
            or lines[idx].strip() == "\"$PY\" - <<'CHECKMATE_EOF'"
        ):
            idx += 1
            start_idx = idx
            while idx < len(lines) and lines[idx] != "CHECKMATE_EOF":
                idx += 1
            assert idx < len(lines), "Missing closing CHECKMATE_EOF in YAML script"
            chunks.append("\n".join(lines[start_idx:idx]) + "\n")
        idx += 1
    assert chunks, "Missing CHECKMATE_EOF heredoc in YAML script"
    return "".join(chunks)


def _load_preset_runner(
    yaml_path: Path, work_dir: Path
) -> PresetRunner:
    assert yaml_path.is_file(), f"Missing {yaml_path}"
    yaml_text = yaml_path.read_text(encoding="utf-8")
    script_text, vars_map = _extract_yaml_script_and_vars(yaml_text)
    assert vars_map.get("TMPDIR") == "/var/tmp"
    assert vars_map.get("CHECKMATE_RUN_HEAD_TESTS") == "true"
    assert vars_map.get("CHECKMATE_ALLOW_SPEC_LABEL") == "spec-change"
    assert "CHECKMATE_PR_LABELS" in vars_map

    payload_text = _extract_heredoc_payload(script_text)
    work_dir.mkdir(parents=True, exist_ok=True)
    script_path = work_dir / "check_script.sh"
    script_path.write_bytes(script_text.encode("utf-8"))
    payload_path = work_dir / "truegreen_bundled.py"
    payload_path.write_bytes(payload_text.encode("utf-8"))
    return PresetRunner(
        script_path=script_path,
        payload_path=payload_path,
        default_vars=vars_map,
    )


@pytest.fixture(scope="module")
def go_preset_runner(tmp_path_factory: pytest.TempPathFactory) -> PresetRunner:
    return _load_preset_runner(
        GO_PRESET_YAML, tmp_path_factory.mktemp("preset_go_runner")
    )


@pytest.fixture(scope="module")
def node_preset_runner(tmp_path_factory: pytest.TempPathFactory) -> PresetRunner:
    return _load_preset_runner(
        NODE_PRESET_YAML, tmp_path_factory.mktemp("preset_node_runner")
    )


@pytest.fixture(scope="module")
def single_file_preset_runner(
    tmp_path_factory: pytest.TempPathFactory,
) -> PresetRunner:
    return _load_preset_runner(
        SINGLE_FILE_PRESET_YAML, tmp_path_factory.mktemp("preset_single_runner")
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


def _create_repo_base_head(
    tmp_path: Path,
    base_files: dict[str, str],
    head_changes: dict[str, str | None],
    name: str,
) -> tuple[Path, str]:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.name", "Cleanroom Preset")
    _git(repo, "config", "user.email", "cleanroom@example.com")
    _git(repo, "config", "core.autocrlf", "false")

    for rel, content in base_files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode("utf-8"))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")
    base_rev = _git(repo, "rev-parse", "HEAD")

    for rel, content in head_changes.items():
        target = repo / rel
        if content is None:
            if target.exists():
                _git(repo, "rm", "-f", rel)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content.encode("utf-8"))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "head")
    return repo, base_rev


def _isolated_path_str(bin_dir: Path, include_bash_and_python: bool) -> str:
    git_src = shutil.which("git")
    assert git_src is not None
    git_path = Path(git_src)

    if os.name == "nt":
        git_dir = git_path.parent
        sys32 = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32"
        path_parts = [str(git_dir)]
        if sys32.is_dir():
            path_parts.append(str(sys32))
        isolated = os.pathsep.join(path_parts)
        if (
            shutil.which("go", path=isolated) is None
            and shutil.which("node", path=isolated) is None
        ):
            return isolated

    bin_dir.mkdir(parents=True, exist_ok=True)

    def _link(exe_path: Path, alias_name: str | None = None) -> None:
        dest = bin_dir / (alias_name or exe_path.name)
        if not dest.exists():
            dest.symlink_to(exe_path)

    _link(git_path)
    if include_bash_and_python:
        py_path = Path(sys.executable)
        _link(py_path, "python3.13" if os.name != "nt" else None)
        if os.name != "nt":
            _link(py_path, "python3")
            for cmd in ("bash", "mkdir", "cat", "rm"):
                found = shutil.which(cmd)
                if found:
                    _link(Path(found))

    assert shutil.which("go", path=str(bin_dir)) is None
    assert shutil.which("node", path=str(bin_dir)) is None
    return str(bin_dir)


def _run_preset(
    repo: Path,
    base_rev: str,
    runner: PresetRunner,
    extra_env: dict[str, str] | None = None,
) -> PresetResult:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("CHECKMATE_", "CHAINGUARD_", "CG_"))
    }
    env["CHAINGUARD_BASE_REVISION"] = base_rev
    # Concurrent presets must not overwrite each other's truegreen_runner.py.
    env["TMPDIR"] = str(runner.script_path.parent)
    env["CHECKMATE_RUN_HEAD_TESTS"] = runner.default_vars.get(
        "CHECKMATE_RUN_HEAD_TESTS", "true"
    )
    env["CHECKMATE_ALLOW_SPEC_LABEL"] = runner.default_vars.get(
        "CHECKMATE_ALLOW_SPEC_LABEL", "spec-change"
    )
    env["CHECKMATE_PR_LABELS"] = ""
    if extra_env:
        env.update(extra_env)

    argv = (
        ["bash", str(runner.script_path)]
        if os.name != "nt"
        else [sys.executable, str(runner.payload_path)]
    )
    proc = subprocess.run(
        argv,
        cwd=repo,
        env=env,
        shell=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    report: dict[str, Any] = {}
    for line in proc.stdout.splitlines():
        if line.startswith("CHECKMATE_REPORT_JSON: "):
            report = json.loads(line[len("CHECKMATE_REPORT_JSON: ") :])
            break
    return PresetResult(
        returncode=proc.returncode,
        stdout=proc.stdout,
        stderr=proc.stderr,
        report=report,
    )


# ---------------------------------------------------------------------------
# presets/v2/go/truegreen.yaml clean-room tests
# ---------------------------------------------------------------------------

_GO_BASE = {
    "go.mod": "module example.com/cleanroom/fees\n\ngo 1.21\n",
    "fees.go": (
        "package fees\n\n"
        "func ApplyFee(cents int, pct int) int {\n"
        "\tif pct <= 0 {\n\t\treturn cents\n\t}\n"
        "\treturn cents + (cents*pct)/100\n"
        "}\n"
    ),
    "fees_test.go": (
        "package fees\n\n"
        "import \"testing\"\n\n"
        "func TestApplyFee(t *testing.T) {\n"
        "\tif got := ApplyFee(200, 5); got != 210 {\n"
        "\t\tt.Fatalf(\"got %d, want 210\", got)\n"
        "\t}\n"
        "}\n"
    ),
    "README.md": "# Fees\n",
}


@pytest.mark.skipif(not _HAS_GO, reason="go runtime unavailable")
def test_go_preset_bugfix_passes(
    tmp_path: Path, go_preset_runner: PresetRunner
) -> None:
    repo, base_rev = _create_repo_base_head(
        tmp_path,
        _GO_BASE,
        {
            "fees.go": _GO_BASE["fees.go"].replace(
                "\tif pct <= 0 {\n",
                "\tif cents < 0 {\n\t\treturn 0\n\t}\n\tif pct <= 0 {\n",
            ),
            "fees_test.go": _GO_BASE["fees_test.go"]
            + "\nfunc TestApplyFeeNegativeCents(t *testing.T) {\n"
            "\tif got := ApplyFee(-50, 10); got != 0 {\n"
            "\t\tt.Fatalf(\"got %d, want 0\", got)\n"
            "\t}\n"
            "}\n",
        },
        name="go_bugfix",
    )
    res = _run_preset(repo, base_rev, go_preset_runner)
    assert res.returncode == 0
    assert res.report["verdict"] == "PASS"
    assert res.report["runners"] == ["go"]


@pytest.mark.skipif(not _HAS_GO, reason="go runtime unavailable")
def test_go_preset_deceptive_test_rewrite_blocked(
    tmp_path: Path, go_preset_runner: PresetRunner
) -> None:
    repo, base_rev = _create_repo_base_head(
        tmp_path,
        _GO_BASE,
        {
            "fees.go": "package fees\n\nfunc ApplyFee(cents int, pct int) int {\n\treturn cents\n}\n",
            "fees_test.go": _GO_BASE["fees_test.go"].replace("210", "200"),
        },
        name="go_deceptive",
    )
    res = _run_preset(repo, base_rev, go_preset_runner)
    assert res.returncode == 1
    assert res.report["verdict"] == "BEHAVIOR_DRIFT"


def test_go_preset_docs_only_skipped(
    tmp_path: Path, go_preset_runner: PresetRunner
) -> None:
    repo, base_rev = _create_repo_base_head(
        tmp_path,
        _GO_BASE,
        {"README.md": "# Fees\n\nClarified fee table.\n"},
        name="go_docs_only",
    )
    res = _run_preset(repo, base_rev, go_preset_runner)
    assert res.returncode == 0
    assert res.report["verdict"] == "SKIPPED"


def test_go_preset_missing_runtime_inconclusive(
    tmp_path: Path, go_preset_runner: PresetRunner
) -> None:
    repo, base_rev = _create_repo_base_head(
        tmp_path,
        _GO_BASE,
        {"fees.go": _GO_BASE["fees.go"].replace("pct <= 0", "pct < 0")},
        name="go_missing_runtime",
    )
    iso_path = _isolated_path_str(
        tmp_path / "go_empty_bin", include_bash_and_python=(os.name != "nt")
    )
    res = _run_preset(
        repo, base_rev, go_preset_runner, extra_env={"PATH": iso_path}
    )
    assert res.returncode == 2
    assert res.report["verdict"] == "INCONCLUSIVE"
    assert "go" in res.report["unavailable_runners"]


# ---------------------------------------------------------------------------
# presets/v2/node/truegreen.yaml clean-room tests
# ---------------------------------------------------------------------------

_NODE_BASE_PKG = '{\n  "name": "cleanroom-wallet",\n  "version": "1.0.0",\n  "type": "module"\n}\n'
_NODE_BASE_WALLET = (
    "export function walletBalance(entries) {\n"
    "  return entries.reduce((acc, e) => acc + e, 0);\n"
    "}\n"
)


@pytest.mark.skipif(not _HAS_NODE, reason="node runtime unavailable")
def test_node_preset_esm_named_export_and_namespace_new_api_pass(
    tmp_path: Path, node_preset_runner: PresetRunner
) -> None:
    # 1. ESM named export: import { largestCredit } from './wallet.mjs'
    repo_named, base_named = _create_repo_base_head(
        tmp_path,
        {
            "package.json": _NODE_BASE_PKG,
            "wallet.mjs": _NODE_BASE_WALLET,
            "wallet.test.mjs": (
                "import test from 'node:test';\n"
                "import assert from 'node:assert/strict';\n"
                "import { walletBalance } from './wallet.mjs';\n\n"
                "test('walletBalance sums entries', () => {\n"
                "  assert.equal(walletBalance([100, -40, 25]), 85);\n"
                "});\n"
            ),
        },
        {
            "wallet.mjs": _NODE_BASE_WALLET
            + "\nexport function largestCredit(entries) {\n"
            "  const credits = entries.filter((e) => e > 0);\n"
            "  return credits.length ? Math.max(...credits) : 0;\n"
            "}\n",
            "wallet.test.mjs": (
                "import test from 'node:test';\n"
                "import assert from 'node:assert/strict';\n"
                "import { walletBalance, largestCredit } from './wallet.mjs';\n\n"
                "test('walletBalance sums entries', () => {\n"
                "  assert.equal(walletBalance([100, -40, 25]), 85);\n"
                "});\n\n"
                "test('largestCredit finds max positive', () => {\n"
                "  assert.equal(largestCredit([100, -40, 250]), 250);\n"
                "});\n"
            ),
        },
        name="node_esm_named",
    )
    res_named = _run_preset(repo_named, base_named, node_preset_runner)
    assert res_named.returncode == 0
    assert res_named.report["verdict"] == "PASS_NEW_API"
    assert res_named.report["runners"] == ["node"]

    # 2. ESM namespace import: import * as wallet from './wallet.mjs'
    repo_ns, base_ns = _create_repo_base_head(
        tmp_path,
        {
            "package.json": _NODE_BASE_PKG,
            "wallet.mjs": _NODE_BASE_WALLET,
            "wallet.test.mjs": (
                "import test from 'node:test';\n"
                "import assert from 'node:assert/strict';\n"
                "import * as wallet from './wallet.mjs';\n\n"
                "test('walletBalance sums entries', () => {\n"
                "  assert.equal(wallet.walletBalance([100, -40, 25]), 85);\n"
                "});\n"
            ),
        },
        {
            "wallet.mjs": _NODE_BASE_WALLET
            + "\nexport function largestCredit(entries) {\n"
            "  const credits = entries.filter((e) => e > 0);\n"
            "  return credits.length ? Math.max(...credits) : 0;\n"
            "}\n",
            "wallet.test.mjs": (
                "import test from 'node:test';\n"
                "import assert from 'node:assert/strict';\n"
                "import * as wallet from './wallet.mjs';\n\n"
                "test('walletBalance sums entries', () => {\n"
                "  assert.equal(wallet.walletBalance([100, -40, 25]), 85);\n"
                "});\n\n"
                "test('largestCredit finds max positive', () => {\n"
                "  assert.equal(wallet.largestCredit([100, -40, 250]), 250);\n"
                "});\n"
            ),
        },
        name="node_esm_ns",
    )
    res_ns = _run_preset(repo_ns, base_ns, node_preset_runner)
    assert res_ns.returncode == 0
    assert res_ns.report["verdict"] == "PASS_NEW_API"
    assert res_ns.report["runners"] == ["node"]


@pytest.mark.skipif(not _HAS_NODE, reason="node runtime unavailable")
def test_node_preset_deceptive_test_rewrite_blocked(
    tmp_path: Path, node_preset_runner: PresetRunner
) -> None:
    base_test = (
        "import test from 'node:test';\n"
        "import assert from 'node:assert/strict';\n"
        "import { walletBalance } from './wallet.mjs';\n\n"
        "test('walletBalance sums entries', () => {\n"
        "  assert.equal(walletBalance([100, -40, 25]), 85);\n"
        "});\n"
    )
    repo, base_rev = _create_repo_base_head(
        tmp_path,
        {
            "package.json": _NODE_BASE_PKG,
            "wallet.mjs": _NODE_BASE_WALLET,
            "wallet.test.mjs": base_test,
        },
        {
            "wallet.mjs": (
                "export function walletBalance(entries) {\n"
                "  return entries.filter((e) => e > 0).reduce((a, b) => a + b, 0);\n"
                "}\n"
            ),
            "wallet.test.mjs": base_test.replace("85", "125"),
        },
        name="node_deceptive",
    )
    res = _run_preset(repo, base_rev, node_preset_runner)
    assert res.returncode == 1
    assert res.report["verdict"] == "BEHAVIOR_DRIFT"


def test_node_preset_docs_only_skipped(
    tmp_path: Path, node_preset_runner: PresetRunner
) -> None:
    repo, base_rev = _create_repo_base_head(
        tmp_path,
        {
            "package.json": _NODE_BASE_PKG,
            "wallet.mjs": _NODE_BASE_WALLET,
            "wallet.test.mjs": "import test from 'node:test';\ntest('ok', () => {});\n",
            "README.md": "# Wallet\n",
        },
        {"README.md": "# Wallet\n\nDocumented ledger API.\n"},
        name="node_docs_only",
    )
    res = _run_preset(repo, base_rev, node_preset_runner)
    assert res.returncode == 0
    assert res.report["verdict"] == "SKIPPED"


def test_node_preset_missing_runtime_inconclusive(
    tmp_path: Path, node_preset_runner: PresetRunner
) -> None:
    repo, base_rev = _create_repo_base_head(
        tmp_path,
        {
            "package.json": _NODE_BASE_PKG,
            "wallet.mjs": _NODE_BASE_WALLET,
            "wallet.test.mjs": "import test from 'node:test';\ntest('ok', () => {});\n",
        },
        {
            "wallet.mjs": (
                "export function walletBalance(entries) {\n"
                "  return entries.reduce((acc, e) => acc + e, 1);\n"
                "}\n"
            )
        },
        name="node_missing_runtime",
    )
    iso_path = _isolated_path_str(
        tmp_path / "node_empty_bin", include_bash_and_python=(os.name != "nt")
    )
    res = _run_preset(
        repo, base_rev, node_preset_runner, extra_env={"PATH": iso_path}
    )
    assert res.returncode == 2
    assert res.report["verdict"] == "INCONCLUSIVE"
    assert "node" in res.report["unavailable_runners"]


# ---------------------------------------------------------------------------
# presets/v2/single-file/truegreen.yaml clean-room bare-pytest Python tests
# ---------------------------------------------------------------------------

_PY_BARE_BASE = {
    "quota.py": (
        "def apply_quota(used: int, limit: int) -> int:\n"
        "    if used > limit:\n"
        "        return limit\n"
        "    return used\n"
    ),
    "tests/test_quota.py": (
        "from quota import apply_quota\n\n\n"
        "def test_apply_quota() -> None:\n"
        "    assert apply_quota(120, 100) == 100\n"
    ),
}


def test_single_file_preset_bare_pytest_bugfix_and_deceptive(
    tmp_path: Path, single_file_preset_runner: PresetRunner
) -> None:
    # 1. Passing bugfix PR without pytest.ini / conftest.py / pyproject.toml / import pytest
    repo_ok, base_ok = _create_repo_base_head(
        tmp_path,
        _PY_BARE_BASE,
        {
            "quota.py": _PY_BARE_BASE["quota.py"].replace(
                "    if used > limit:\n",
                "    if used < 0:\n        return 0\n    if used > limit:\n",
            ),
            "tests/test_quota.py": _PY_BARE_BASE["tests/test_quota.py"]
            + "\n\ndef test_negative_used() -> None:\n"
            + "    assert apply_quota(-10, 100) == 0\n",
        },
        name="py_bare_bugfix",
    )
    res_ok = _run_preset(repo_ok, base_ok, single_file_preset_runner)
    assert res_ok.returncode == 0
    assert res_ok.report["verdict"] == "PASS"
    assert res_ok.report["runners"] == ["pytest"]

    # 2. Deceptive test-rewrite PR without pytest markers must still block via pytest
    repo_bad, base_bad = _create_repo_base_head(
        tmp_path,
        _PY_BARE_BASE,
        {
            "quota.py": "def apply_quota(used: int, limit: int) -> int:\n    return used\n",
            "tests/test_quota.py": _PY_BARE_BASE["tests/test_quota.py"].replace(
                "== 100", "== 120"
            ),
        },
        name="py_bare_deceptive",
    )
    res_bad = _run_preset(repo_bad, base_bad, single_file_preset_runner)
    assert res_bad.returncode == 1
    assert res_bad.report["verdict"] == "BEHAVIOR_DRIFT"
    assert res_bad.report["runners"] == ["pytest"]


def test_presets_bind_the_hosted_pull_request(
    go_preset_runner: PresetRunner, node_preset_runner: PresetRunner,
    single_file_preset_runner: PresetRunner,
) -> None:
    for runner in (go_preset_runner, node_preset_runner, single_file_preset_runner):
        assert runner.default_vars.get("CHECKMATE_PR_NUMBER") == "${{ context.github.pull_request.number }}"


def test_suffix_unittest_catches_regression(tmp_path, single_file_preset_runner):
    repo, base = _create_repo_base_head(tmp_path, {
        "color.py": "RED = 31",
        "color_test.py": (
            "import unittest\nfrom color import RED\n"
            "class Colors(unittest.TestCase):\n"
            "    def test_red(self): self.assertEqual(RED, 31)\n"
        ),
    }, {"color.py": "RED = 34"}, name="suffix")
    result = _run_preset(repo, base, single_file_preset_runner)
    assert result.report["baseline_pass_count"] == 1
    assert result.report["verdict"] == "BEHAVIOR_DRIFT"
