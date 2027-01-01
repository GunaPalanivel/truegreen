"""Black-box unit and integration tests for Step 4 polyglot runner adapters."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
import venv

import pytest

from truegreen.adapters import select_adapters
from truegreen.adapters.base import (
    base_test_id,
    classify_failure_kind,
    normalize_test_id,
    parse_junit_xml,
    resolve_python_executable,
)
from truegreen.adapters.generic_cmd import GenericCmdAdapter
from truegreen.adapters.go_runner import GoTestAdapter
from truegreen.adapters.node_runner import NodeTestAdapter
from truegreen.adapters.python_runner import (
    PythonPytestAdapter,
    PythonUnittestAdapter,
)
from truegreen.config import build_child_env
from truegreen.git_ops import ChangedFile
from truegreen.models import FailureKind, FileSurface


def _write_tree(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode("utf-8"))
    return root


def _host_env(tmp_path: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    return build_child_env(os.environ, tmp_path, extra=extra)


def _changed(path: str, surface: FileSurface, status: str = "M") -> ChangedFile:
    return ChangedFile(status=status, path=path, old_path=None, surface=surface)


def _create_bare_venv(venv_dir: Path) -> Path:
    venv.EnvBuilder(with_pip=False).create(venv_dir)
    bin_name = "Scripts" if os.name == "nt" else "bin"
    return venv_dir / bin_name


# ---------------------------------------------------------------------------
# truegreen.adapters.base
# ---------------------------------------------------------------------------


def test_normalize_test_id_drive_case_slashes_and_dot_prefix(tmp_path: Path) -> None:
    wt_dir = tmp_path / "wt_cell"
    wt_dir.mkdir(parents=True, exist_ok=True)

    raw_str = str(wt_dir.resolve())
    flipped_prefix = (
        raw_str[0].swapcase() + raw_str[1:]
        if len(raw_str) >= 2 and raw_str[1] == ":"
        else raw_str
    )

    with_wt = f"{flipped_prefix}\\tests\\sub\\test_math.py::TestCalc::test_add[1-2]"
    assert normalize_test_id(with_wt, wt_dir) == (
        "tests/sub/test_math.py::TestCalc::test_add[1-2]"
    )

    with_dot = ".\\tests\\test_unit.py::test_plain"
    assert normalize_test_id(with_dot, wt_dir) == "tests/test_unit.py::test_plain"

    with_fwd_dot = "./pkg/mod_test.go::TestAdd"
    assert normalize_test_id(with_fwd_dot, wt_dir) == "pkg/mod_test.go::TestAdd"


@pytest.mark.parametrize(
    ("full_id", "expected_base"),
    [
        ("tests/test_a.py::test_param[1-2]", "tests/test_a.py::test_param"),
        (
            "tests/test_a.py::TestSuite::test_param[alpha/beta]",
            "tests/test_a.py::TestSuite::test_param",
        ),
        ("pkg/sub::TestFoo/subcase", "pkg/sub::TestFoo"),
        ("pkg/sub::TestFoo/sub_1/nested", "pkg/sub::TestFoo"),
        ("tests/test_a.py::test_plain", "tests/test_a.py::test_plain"),
        ("pkg::TestPlain", "pkg::TestPlain"),
    ],
)
def test_base_test_id_strips_pytest_params_and_go_subtests(
    full_id: str, expected_base: str
) -> None:
    assert base_test_id(full_id) == expected_base


def test_resolve_python_executable_prefers_venv_on_path_over_sys_executable(
    tmp_path: Path,
) -> None:
    venv_bin = _create_bare_venv(tmp_path / "venv")
    resolved = Path(resolve_python_executable({"PATH": str(venv_bin)}))
    assert resolved.exists()
    assert resolved.parent.resolve() == venv_bin.resolve()

    fallback = resolve_python_executable({"PATH": ""})
    assert Path(fallback).resolve() == Path(sys.executable).resolve()


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("AssertionError: assert 3 == 4", FailureKind.ASSERTION),
        (
            "ImportError: cannot import name 'apply_promo' from 'cart'",
            FailureKind.MISSING_SYMBOL,
        ),
        (
            "ModuleNotFoundError: No module named 'missing_pkg'",
            FailureKind.MISSING_SYMBOL,
        ),
        (
            "AttributeError: module 'cart' has no attribute 'discount'",
            FailureKind.MISSING_SYMBOL,
        ),
        ("NameError: name 'compute_tax' is not defined", FailureKind.MISSING_SYMBOL),
        ("undefined: ComputeTax", FailureKind.MISSING_SYMBOL),
        (
            "TypeError: total() takes 1 positional argument but 2 were given",
            FailureKind.SIGNATURE,
        ),
        (
            "TypeError: total() got an unexpected keyword argument 'coupon'",
            FailureKind.SIGNATURE,
        ),
        (
            "cannot use x (variable of type string) as int value",
            FailureKind.SIGNATURE,
        ),
        ("not enough arguments in call to Total", FailureKind.SIGNATURE),
        ("SyntaxError: invalid syntax", FailureKind.SYNTAX),
        ("IndentationError: unexpected indent", FailureKind.SYNTAX),
        ("RuntimeError: unexpected internal failure", FailureKind.OTHER),
    ],
)
def test_classify_failure_kind(message: str, expected: FailureKind) -> None:
    kind, sym = classify_failure_kind(message)
    assert kind == expected
    if expected == FailureKind.MISSING_SYMBOL:
        assert sym is not None and sym != ""


def test_parse_junit_xml_cases_and_module_collection_error(tmp_path: Path) -> None:
    wt_dir = tmp_path / "wt"
    wt_dir.mkdir()
    junit_path = tmp_path / "junit.xml"
    junit_path.write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<testsuites>
  <testsuite name="pytest" tests="4" failures="1" errors="1" skipped="1">
    <testcase classname="tests.test_cart" name="test_pass" time="0.001"/>
    <testcase classname="tests.test_cart" name="test_fail" time="0.002">
      <failure message="assert 10 == 20">AssertionError: assert 10 == 20</failure>
    </testcase>
    <testcase classname="tests.test_cart" name="test_skip" time="0.000">
      <skipped message="not applicable"/>
    </testcase>
    <testcase classname="" name="tests.test_new_api" time="0.000">
      <error message="collection failure">ImportError: cannot import name 'apply_promo' from 'cart'</error>
    </testcase>
  </testsuite>
</testsuites>
""",
        encoding="utf-8",
    )

    results = parse_junit_xml(junit_path, wt_dir)
    assert len(results) == 4

    by_status = {r.status: r for r in results}
    assert by_status["passed"].scope == "test"
    assert by_status["failed"].failure_kind == FailureKind.ASSERTION
    assert by_status["skipped"].scope == "test"

    errors = [r for r in results if r.status == "error"]
    assert len(errors) == 1
    err = errors[0]
    assert err.scope == "module"
    assert err.failure_kind == FailureKind.MISSING_SYMBOL
    assert err.missing_symbol in {"apply_promo", "cart.apply_promo"}


# ---------------------------------------------------------------------------
# truegreen.adapters.python_runner
# ---------------------------------------------------------------------------


def test_python_pytest_adapter_detection_and_unittest_exclusion(
    tmp_path: Path,
) -> None:
    pytest_adapter = PythonPytestAdapter()
    unittest_adapter = PythonUnittestAdapter()

    # 1. Pure unittest project -> only PythonUnittestAdapter detects
    unit_wt = _write_tree(
        tmp_path / "unit_proj",
        {
            "calc.py": "def add(a, b):\n    return a + b\n",
            "tests/test_calc.py": (
                "import unittest\n"
                "from calc import add\n\n"
                "class TestCalc(unittest.TestCase):\n"
                "    def test_add(self):\n"
                "        self.assertEqual(add(1, 2), 3)\n"
            ),
        },
    )
    unit_changed = [_changed("tests/test_calc.py", FileSurface.TEST)]
    assert pytest_adapter.detect(unit_wt, unit_changed) is False
    assert unittest_adapter.detect(unit_wt, unit_changed) is True

    # 2. Each pytest indicator activates PythonPytestAdapter and suppresses unittest
    indicators = {
        "ini": {"pytest.ini": "[pytest]\ntestpaths = tests\n"},
        "conftest": {"tests/conftest.py": "import pytest\n"},
        "pyproject": {"pyproject.toml": "[tool.pytest.ini_options]\ntestpaths = ['tests']\n"},
        "import": {
            "tests/test_calc.py": (
                "import pytest\n\n"
                "def test_ok():\n"
                "    assert True\n"
            )
        },
    }
    for label, extra_files in indicators.items():
        proj = _write_tree(
            tmp_path / f"pytest_{label}",
            {
                "tests/test_calc.py": "def test_ok():\n    assert 1 == 1\n",
                **extra_files,
            },
        )
        changed = [_changed("tests/test_calc.py", FileSurface.TEST)]
        assert pytest_adapter.detect(proj, changed) is True, label
        assert unittest_adapter.detect(proj, changed) is False, label


def test_python_pytest_adapter_real_run_collection_error_and_exit_5(
    tmp_path: Path,
) -> None:
    adapter = PythonPytestAdapter()
    env = _host_env(tmp_path)

    wt = _write_tree(
        tmp_path / "py_proj",
        {
            "pytest.ini": "[pytest]\ntestpaths = tests\n",
            "cart.py": "def total(x):\n    return x\n",
            "tests/test_cart.py": (
                "import pytest\n"
                "from cart import total\n\n"
                "@pytest.mark.parametrize('val', [1, 2])\n"
                "def test_total_ok(val):\n"
                "    assert total(val) == val\n\n"
                "def test_total_fail():\n"
                "    assert total(5) == 99\n"
            ),
            "tests/test_broken_import.py": (
                "from cart import apply_coupon\n\n"
                "def test_coupon():\n"
                "    assert apply_coupon(10) == 9\n"
            ),
        },
    )

    avail, reason = adapter.is_available(wt)
    assert avail is True, reason

    # With broken module present, --continue-on-collection-errors still runs valid tests
    results = adapter.run(wt, env, timeout=30)
    passed = [r for r in results if r.status == "passed"]
    failed = [r for r in results if r.status == "failed"]
    errors = [r for r in results if r.status == "error"]

    assert {r.test_id for r in passed} == {
        "tests/test_cart.py::test_total_ok[1]",
        "tests/test_cart.py::test_total_ok[2]",
    }
    assert len(failed) == 1
    assert failed[0].test_id == "tests/test_cart.py::test_total_fail"
    assert failed[0].failure_kind == FailureKind.ASSERTION

    assert len(errors) == 1
    assert errors[0].scope == "module"
    assert errors[0].failure_kind == FailureKind.MISSING_SYMBOL
    assert errors[0].missing_symbol in {"apply_coupon", "cart.apply_coupon"}

    # collect_test_ids on clean tree
    (wt / "tests/test_broken_import.py").unlink()
    collected, err = adapter.collect_test_ids(wt, env, timeout=30)
    assert err is None
    assert "tests/test_cart.py::test_total_ok[1]" in collected
    assert "tests/test_cart.py::test_total_fail" in collected

    # Exit code 5 (NO_TESTS_COLLECTED) -> []
    empty_wt = _write_tree(
        tmp_path / "empty_pytest",
        {"pytest.ini": "[pytest]\ntestpaths = tests\n", "tests/.keep": ""},
    )
    assert adapter.run(empty_wt, env, timeout=30) == []


def test_python_pytest_adapter_never_falls_back_to_unittest_when_pytest_missing(
    tmp_path: Path,
) -> None:
    venv_bin = _create_bare_venv(tmp_path / "no_pytest_venv")
    # Isolated env whose PATH contains only the bare venv without pytest
    isolated_env = build_child_env({"PATH": str(venv_bin)}, tmp_path)

    wt = _write_tree(
        tmp_path / "pytest_required",
        {
            "pytest.ini": "[pytest]\ntestpaths = tests\n",
            "tests/test_unit_style.py": (
                "import unittest\n\n"
                "class TestSample(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertEqual(1, 1)\n"
            ),
        },
    )
    changed = [_changed("tests/test_unit_style.py", FileSurface.TEST)]

    adapters = select_adapters(wt, changed, runner_pref="auto")
    assert len(adapters) == 1
    assert isinstance(adapters[0], PythonPytestAdapter)

    results = adapters[0].run(wt, isolated_env, timeout=30)
    assert len(results) == 1
    assert results[0].scope == "module"
    assert results[0].status == "error"
    assert results[0].failure_kind == FailureKind.INFRA


def test_python_unittest_adapter_discover_and_failed_test_import_error(
    tmp_path: Path,
) -> None:
    adapter = PythonUnittestAdapter()
    env = _host_env(tmp_path)

    wt = _write_tree(
        tmp_path / "unittest_proj",
        {
            "calc.py": "def mul(a, b):\n    return a * b\n",
            "tests/__init__.py": "",
            "tests/test_calc.py": (
                "import unittest\n"
                "from calc import mul\n\n"
                "class TestCalc(unittest.TestCase):\n"
                "    def test_mul_ok(self):\n"
                "        self.assertEqual(mul(2, 3), 6)\n\n"
                "    def test_mul_fail(self):\n"
                "        self.assertEqual(mul(2, 3), 7)\n"
            ),
        },
    )

    avail, reason = adapter.is_available(wt)
    assert avail is True, reason

    collected, err = adapter.collect_test_ids(wt, env, timeout=30)
    assert err is None
    assert "tests/test_calc.py::TestCalc::test_mul_ok" in collected
    assert "tests/test_calc.py::TestCalc::test_mul_fail" in collected

    results = adapter.run(wt, env, timeout=30)
    by_id = {r.test_id: r for r in results}
    assert by_id["tests/test_calc.py::TestCalc::test_mul_ok"].status == "passed"
    assert by_id["tests/test_calc.py::TestCalc::test_mul_fail"].status == "failed"
    assert (
        by_id["tests/test_calc.py::TestCalc::test_mul_fail"].failure_kind
        == FailureKind.ASSERTION
    )

    # Broken import triggers unittest _FailedTest -> scope="module" + missing_symbol
    (wt / "tests/test_missing_sym.py").write_text(
        "import unittest\nfrom calc import missing_fn\n\n"
        "class TestMissing(unittest.TestCase):\n"
        "    def test_x(self):\n"
        "        self.assertEqual(missing_fn(), 1)\n",
        encoding="utf-8",
    )
    err_results = adapter.run(wt, env, timeout=30)
    mod_errors = [
        r for r in err_results if r.scope == "module" and r.status in {"error", "failed"}
    ]
    assert len(mod_errors) == 1
    assert mod_errors[0].failure_kind == FailureKind.MISSING_SYMBOL
    assert mod_errors[0].missing_symbol in {"missing_fn", "calc.missing_fn"}


# ---------------------------------------------------------------------------
# truegreen.adapters.go_runner
# ---------------------------------------------------------------------------


def test_go_inventory_parses_examples_without_a_toolchain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    wt = _write_tree(
        tmp_path / "go_inventory",
        {"go.mod": "module example.com/demo\n\ngo 1.21\n"},
    )
    env = _host_env(tmp_path)
    monkeypatch.setattr(
        "truegreen.adapters.go_runner._go_find_executable", lambda env: "go"
    )
    monkeypatch.setattr(
        "truegreen.adapters.go_runner.subprocess.run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0], 0,
            stdout="TestAdd\nExampleAdd\nExampleAdd_negative\nok\texample.com/demo\t0.001s\n",
            stderr="",
        ),
    )

    collected, err = GoTestAdapter().collect_test_ids(wt, env, timeout=60)
    assert err is None
    assert collected == {".::TestAdd", ".::ExampleAdd", ".::ExampleAdd_negative"}


@pytest.mark.skipif(shutil.which("go") is None, reason="go toolchain not installed")
def test_go_inventory_includes_executed_examples(tmp_path: Path) -> None:
    adapter = GoTestAdapter()
    env = _host_env(tmp_path)
    wt = _write_tree(
        tmp_path / "go_examples",
        {
            "go.mod": "module example.com/demo\n\ngo 1.21\n",
            "calc.go": "package demo\n\nfunc Add(a, b int) int { return a + b }\n",
            "calc_test.go": (
                'package demo\n\nimport "testing"\n\n'
                'func TestAdd(t *testing.T) {\n'
                '    if Add(2, 3) != 5 { t.Fatal("bad sum") }\n'
                '}\n'
            ),
            "example_test.go": (
                'package demo\n\nimport "fmt"\n\n'
                'func ExampleAdd() {\n'
                '    fmt.Println(Add(2, 3))\n'
                '    // Output: 5\n'
                '}\n\n'
                'func ExampleAdd_negative() {\n'
                '    fmt.Println(Add(-2, -3))\n'
                '    // Output: -5\n'
                '}\n'
            ),
        },
    )
    example_ids = {".::ExampleAdd", ".::ExampleAdd_negative"}
    from truegreen.config import compute_cell_timeout

    # A cold Go cache includes compilation of the standard library.
    results = adapter.run(wt, env, timeout=compute_cell_timeout(None, 4))
    assert not [r for r in results if r.failure_kind == FailureKind.INFRA], results
    assert example_ids <= {r.test_id for r in results if r.status == "passed"}

    collected, err = adapter.collect_test_ids(wt, env, timeout=60)
    assert err is None
    assert example_ids <= collected

    (wt / "example_test.go").unlink()
    after_deletion, err = adapter.collect_test_ids(wt, env, timeout=60)
    assert err is None
    assert ".::TestAdd" in after_deletion
    assert not (example_ids & after_deletion)


@pytest.mark.skipif(shutil.which("go") is None, reason="go toolchain not installed")
def test_go_test_adapter_real_json_subtests_target_run_and_compile_error(
    tmp_path: Path,
) -> None:
    adapter = GoTestAdapter()
    env = _host_env(tmp_path)

    # Needs go.mod AND *_test.go
    no_test = _write_tree(
        tmp_path / "go_no_tests",
        {"go.mod": "module example.com/notest\n\ngo 1.21\n", "main.go": "package main\n"},
    )
    assert adapter.detect(no_test, [_changed("main.go", FileSurface.SRC)]) is False

    wt = _write_tree(
        tmp_path / "go_proj",
        {
            "go.mod": "module example.com/demo\n\ngo 1.21\n",
            "mathpkg/calc.go": (
                "package mathpkg\n\n"
                "func Add(a, b int) int { return a + b }\n"
            ),
            "mathpkg/calc_test.go": (
                'package mathpkg\n\n'
                'import "testing"\n\n'
                'func TestAdd(t *testing.T) {\n'
                '    if Add(2, 3) != 5 {\n'
                '        t.Fatalf("expected 5")\n'
                '    }\n'
                '}\n\n'
                'func TestSub(t *testing.T) {\n'
                '    t.Fatalf("intentional failure")\n'
                '}\n\n'
                'func TestTable(t *testing.T) {\n'
                '    t.Run("sub_ok", func(t *testing.T) {\n'
                '        if Add(1, 1) != 2 { t.Fatal("bad") }\n'
                '    })\n'
                '    t.Run("sub_fail", func(t *testing.T) {\n'
                '        t.Fatalf("subtest failed")\n'
                '    })\n'
                '}\n'
            ),
        },
    )

    assert adapter.detect(wt, [_changed("mathpkg/calc_test.go", FileSurface.TEST)]) is True
    avail, reason = adapter.is_available(wt)
    assert avail is True, reason

    collected, err = adapter.collect_test_ids(wt, env, timeout=60)
    assert err is None
    assert "mathpkg::TestAdd" in collected
    assert "mathpkg::TestSub" in collected
    assert "mathpkg::TestTable" in collected

    results = adapter.run(wt, env, timeout=60)
    by_id = {r.test_id: r for r in results}
    assert by_id["mathpkg::TestAdd"].status == "passed"
    assert by_id["mathpkg::TestSub"].status == "failed"

    sub_fail_ids = [
        tid for tid in by_id if tid.startswith("mathpkg::TestTable/sub_fail")
    ]
    assert sub_fail_ids, f"expected TestTable/sub_fail result, got {list(by_id)}"
    assert base_test_id(sub_fail_ids[0]) == "mathpkg::TestTable"
    assert by_id[sub_fail_ids[0]].status == "failed"

    # Targeted target_tests (-run) runs only TestAdd
    targeted = adapter.run(wt, env, timeout=60, target_tests=["mathpkg::TestAdd"])
    assert len(targeted) == 1
    assert targeted[0].test_id == "mathpkg::TestAdd"
    assert targeted[0].status == "passed"

    # Compile error (build-output / build-fail / fail without Test) -> scope="package" + missing_symbol
    (wt / "mathpkg/broken_test.go").write_text(
        'package mathpkg\n\n'
        'import "testing"\n\n'
        'func TestNewPromo(t *testing.T) {\n'
        '    if ApplyPromo(100) != 90 {\n'
        '        t.Fatal("bad")\n'
        '    }\n'
        '}\n',
        encoding="utf-8",
    )
    build_results = adapter.run(wt, env, timeout=60)
    pkg_errors = [
        r
        for r in build_results
        if r.scope == "package" and r.status in {"error", "failed"}
    ]
    assert len(pkg_errors) >= 1
    assert any(
        r.failure_kind == FailureKind.MISSING_SYMBOL
        and r.missing_symbol == "ApplyPromo"
        for r in pkg_errors
    )


# ---------------------------------------------------------------------------
# truegreen.adapters.node_runner
# ---------------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("node") is None, reason="node runtime not installed")
def test_node_test_adapter_real_tap_v13_and_ansi_stripping(tmp_path: Path) -> None:
    adapter = NodeTestAdapter()
    env = _host_env(tmp_path)

    wt = _write_tree(
        tmp_path / "node_proj",
        {
            "package.json": json.dumps(
                {"name": "node-demo", "scripts": {"test": "node --test"}}
            ),
            "tests/math.test.js": (
                'const test = require("node:test");\n'
                'const assert = require("node:assert/strict");\n\n'
                'test("adds numbers", () => {\n'
                '  assert.equal(1 + 2, 3);\n'
                '});\n\n'
                'test("fails with ansi diagnostic", () => {\n'
                '  assert.equal(1, 2, "\\x1b[31mred mismatch\\x1b[0m");\n'
                '});\n'
            ),
        },
    )

    assert adapter.detect(wt, [_changed("tests/math.test.js", FileSurface.TEST)]) is True
    avail, reason = adapter.is_available(wt)
    assert avail is True, reason

    collected, err = adapter.collect_test_ids(wt, env, timeout=30)
    assert err is None
    assert len(collected) >= 2

    results = adapter.run(wt, env, timeout=30)
    passed = [r for r in results if r.status == "passed"]
    failed = [r for r in results if r.status == "failed"]

    assert any("adds numbers" in r.test_id for r in passed)
    assert len(failed) >= 1
    ansi_fail = next(r for r in failed if "fails with ansi diagnostic" in r.test_id)
    assert "\x1b[" not in ansi_fail.message
    assert "red mismatch" in ansi_fail.message


@pytest.mark.parametrize("declared_tool", ["jest", "vitest"])
def test_node_test_adapter_refuses_fallback_when_jest_or_vitest_missing_and_never_calls_npx(
    tmp_path: Path, declared_tool: str
) -> None:
    adapter = NodeTestAdapter()
    sentinel = tmp_path / f"npx_called_{declared_tool}.txt"
    trap_bin = tmp_path / "trap_bin"
    trap_bin.mkdir()

    # Put a trap npx on PATH to prove npx is never invoked
    if os.name == "nt":
        (trap_bin / "npx.cmd").write_text(
            f'@echo off\necho invoked > "{sentinel}"\nexit /b 99\n',
            encoding="utf-8",
        )
    else:
        trap = trap_bin / "npx"
        trap.write_text(
            f'#!/bin/sh\necho invoked > "{sentinel}"\nexit 99\n',
            encoding="utf-8",
        )
        trap.chmod(0o755)

    wt = _write_tree(
        tmp_path / f"node_{declared_tool}",
        {
            "package.json": json.dumps(
                {
                    "name": f"{declared_tool}-proj",
                    "devDependencies": {declared_tool: "^1.0.0"},
                    "scripts": {"test": declared_tool},
                }
            ),
            "tests/app.test.js": (
                "test('works', () => { expect(1).toBe(1); });\n"
            ),
        },
    )

    assert adapter.detect(wt, [_changed("tests/app.test.js", FileSurface.TEST)]) is True
    avail, reason = adapter.is_available(wt)
    assert avail is False
    assert reason is not None
    if shutil.which("node") is None:
        assert reason == adapter.wolfi_package
    else:
        assert declared_tool in reason.lower()

    env = _host_env(
        tmp_path,
        extra={"PATH": f"{trap_bin}{os.pathsep}{os.environ.get('PATH', '')}"},
    )
    results = adapter.run(wt, env, timeout=30)
    assert not sentinel.exists(), "npx must never be invoked"
    assert len(results) >= 1
    assert any(r.failure_kind == FailureKind.INFRA for r in results)


# ---------------------------------------------------------------------------
# truegreen.adapters.generic_cmd
# ---------------------------------------------------------------------------


def test_generic_cmd_adapter_shell_false_exit_code_junit_and_missing_binary(
    tmp_path: Path,
) -> None:
    env = _host_env(tmp_path)
    py_exe = Path(sys.executable).as_posix()

    # 1. shell=False + shlex.split: shell metacharacters are passed as literal argv
    wt_pass = _write_tree(
        tmp_path / "cmd_pass",
        {
            "capture_argv.py": (
                "import pathlib, sys\n"
                "pathlib.Path('argv.txt').write_text('|'.join(sys.argv[1:]), encoding='utf-8')\n"
            ),
        },
    )
    cmd_literal_args = f'"{py_exe}" capture_argv.py ok && echo should_not_exec'
    adapter_pass = GenericCmdAdapter(cmd_literal_args)
    assert adapter_pass.detect(wt_pass, []) is True
    assert adapter_pass.is_available(wt_pass) == (True, None)
    res_pass = adapter_pass.run(wt_pass, env, timeout=30)
    assert (wt_pass / "argv.txt").read_text(encoding="utf-8") == (
        "ok|&&|echo|should_not_exec"
    )
    assert len(res_pass) >= 1
    assert all(r.status == "passed" for r in res_pass)

    # 2. Exit-code failure mode
    wt_fail = _write_tree(
        tmp_path / "cmd_fail",
        {"fail_exit.py": "import sys\nsys.exit(1)\n"},
    )
    adapter_fail = GenericCmdAdapter(f'"{py_exe}" fail_exit.py')
    res_fail = adapter_fail.run(wt_fail, env, timeout=30)
    assert len(res_fail) >= 1
    assert any(r.status in {"failed", "error"} for r in res_fail)

    # 3. Optional junit_path mode
    wt_junit = _write_tree(
        tmp_path / "cmd_junit",
        {
            "write_junit.py": (
                "import pathlib, sys\n"
                "p = pathlib.Path('reports/junit.xml')\n"
                "p.parent.mkdir(parents=True, exist_ok=True)\n"
                "p.write_text(\n"
                "    '<testsuite tests=\"2\" failures=\"1\">'\n"
                "    '<testcase classname=\"suite\" name=\"test_ok\"/>'\n"
                "    '<testcase classname=\"suite\" name=\"test_bad\">'\n"
                "    '<failure message=\"bad\">AssertionError: bad</failure>'\n"
                "    '</testcase></testsuite>',\n"
                "    encoding='utf-8',\n"
                ")\n"
                "sys.exit(1)\n"
            ),
        },
    )
    adapter_junit = GenericCmdAdapter(
        f'"{py_exe}" write_junit.py',
        "reports/junit.xml",
    )
    res_junit = adapter_junit.run(wt_junit, env, timeout=30)
    by_status = {r.status: r for r in res_junit}
    assert "passed" in by_status
    assert by_status["failed"].failure_kind == FailureKind.ASSERTION

    # 4. Missing binary -> unavailable + INFRA
    adapter_missing = GenericCmdAdapter("nonexistent_truegreen_cmd_xyz --check")
    avail, reason = adapter_missing.is_available(wt_pass)
    assert avail is False
    assert reason is not None
    res_missing = adapter_missing.run(wt_pass, env, timeout=30)
    assert len(res_missing) == 1
    assert res_missing[0].failure_kind == FailureKind.INFRA


# ---------------------------------------------------------------------------
# truegreen.adapters.select_adapters
# ---------------------------------------------------------------------------


def test_select_adapters_polyglot_auto_and_explicit_runner_pref(
    tmp_path: Path,
) -> None:
    wt = _write_tree(
        tmp_path / "polyglot",
        {
            "pytest.ini": "[pytest]\ntestpaths = tests\n",
            "tests/test_py.py": "def test_py():\n    assert True\n",
            "go.mod": "module example.com/poly\n\ngo 1.21\n",
            "pkg/calc_test.go": (
                'package pkg\nimport "testing"\n'
                "func TestGo(t *testing.T) {}\n"
            ),
        },
    )
    changed = [
        _changed("tests/test_py.py", FileSurface.TEST),
        _changed("pkg/calc_test.go", FileSurface.TEST),
    ]

    auto_adapters = select_adapters(wt, changed, runner_pref="auto")
    assert any(isinstance(a, PythonPytestAdapter) for a in auto_adapters)
    assert any(isinstance(a, GoTestAdapter) for a in auto_adapters)
    assert len(auto_adapters) == 2

    go_only = select_adapters(wt, changed, runner_pref="go")
    assert len(go_only) == 1
    assert isinstance(go_only[0], GoTestAdapter)

    py_only = select_adapters(wt, changed, runner_pref="pytest")
    assert len(py_only) == 1
    assert isinstance(py_only[0], PythonPytestAdapter)

    cmd_only = select_adapters(
        wt, changed, runner_pref="auto", test_cmd="python -c 'pass'"
    )
    assert len(cmd_only) == 1
    assert isinstance(cmd_only[0], GenericCmdAdapter)


# ---------------------------------------------------------------------------
# Gate 2 regression tests (adapters)
# ---------------------------------------------------------------------------


def test_classify_failure_kind_go_got_want_and_method_undefined() -> None:
    kind_assert, sym_assert = classify_failure_kind("calc_test.go:21: got -10, want 0")
    assert kind_assert == FailureKind.ASSERTION
    assert sym_assert is None

    kind_sym, sym_name = classify_failure_kind(
        "c.ApplyCoupon undefined (type *Cart has no field or method ApplyCoupon)"
    )
    assert kind_sym == FailureKind.MISSING_SYMBOL
    assert sym_name == "ApplyCoupon"


@pytest.mark.parametrize(
    "msg",
    [
        "clamp_test.go:37: Normalize(5, 5, 5) = NaN, want 0.0",
        "clamp_test.go:13: ClampInt(15, 0, 10) = 0, want 10",
        "=== RUN   TestClampInt\n    clamp_test.go:13: ClampInt(15, 0, 10) = 0, want 10\n--- FAIL: TestClampInt (0.00s)",
    ],
)
def test_classify_failure_kind_go_idiomatic_eq_want(msg: str) -> None:
    kind, sym = classify_failure_kind(msg)
    assert kind == FailureKind.ASSERTION
    assert sym is None


def test_base_test_id_pytest_param_containing_double_colon() -> None:
    assert (
        base_test_id("tests/test_x.py::test_fn[a::b]", "pytest")
        == "tests/test_x.py::test_fn"
    )


def test_resolve_python_executable_prefers_virtual_env_and_path_order(
    tmp_path: Path,
) -> None:
    def _make_exe(directory: Path, name: str) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / (f"{name}.exe" if os.name == "nt" else name)
        target.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        if os.name != "nt":
            target.chmod(0o755)
        return target

    venv_dir = tmp_path / "venv"
    venv_sub = "Scripts" if os.name == "nt" else "bin"
    venv_py = _make_exe(venv_dir / venv_sub, "python")

    first_dir = tmp_path / "first_bin"
    second_dir = tmp_path / "second_bin"
    first_py = _make_exe(first_dir, "python")
    _make_exe(second_dir, "python3.13")

    # 1. PATH directory order wins over later python3.13
    resolved_path = resolve_python_executable(
        {"PATH": f"{first_dir}{os.pathsep}{second_dir}"}
    )
    assert Path(resolved_path).resolve() == first_py.resolve()

    # 2. VIRTUAL_ENV takes precedence over PATH
    resolved_venv = resolve_python_executable(
        {
            "VIRTUAL_ENV": str(venv_dir),
            "PATH": f"{first_dir}{os.pathsep}{second_dir}",
        }
    )
    assert Path(resolved_venv).resolve() == venv_py.resolve()


def test_pytest_assertion_keeps_quoted_node_diagnostic_out_of_verdict(tmp_path: Path) -> None:
    wt_dir = _write_tree(
        tmp_path / "child",
        {
            "test_regression.py": (
                "def test_parser_assertion():\n"
                "    diagnostic = \"The requested module './ledger.js' does not provide "
                "an export named 'largestCredit'\"\n"
                "    assert diagnostic.startswith('unexpected')\n\n"
                "def test_genuine_missing_symbol():\n"
                "    return absent_export()\n"
            ),
        },
    )
    results = PythonPytestAdapter().run(wt_dir, _host_env(tmp_path), timeout=30)
    by_id = {result.test_id: result for result in results}
    assertion = by_id["test_regression.py::test_parser_assertion"]
    assert assertion.failure_kind == FailureKind.ASSERTION
    assert assertion.missing_symbol is None
    missing = by_id["test_regression.py::test_genuine_missing_symbol"]
    assert missing.failure_kind == FailureKind.MISSING_SYMBOL
    assert missing.missing_symbol == "absent_export"


def test_parse_junit_xml_resolves_classname_pytest_collection_error(
    tmp_path: Path,
) -> None:
    wt_dir = _write_tree(
        tmp_path / "wt",
        {"tests/test_new_api.py": "from cart import missing_fn\n"},
    )
    junit_path = tmp_path / "junit.xml"
    junit_path.write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<testsuites>
  <testsuite name="pytest" tests="1" errors="1">
    <testcase classname="pytest" name="tests.test_new_api" time="0.000">
      <error message="collection failure">ImportError: cannot import name 'missing_fn' from 'cart'</error>
    </testcase>
  </testsuite>
</testsuites>
""",
        encoding="utf-8",
    )
    results = parse_junit_xml(junit_path, wt_dir)
    assert len(results) == 1
    err = results[0]
    assert err.scope == "module"
    assert err.file == "tests/test_new_api.py"
    assert err.failure_kind == FailureKind.MISSING_SYMBOL
    assert err.missing_symbol == "cart.missing_fn"


def test_adapters_respect_explicit_empty_path_without_parent_leak(
    tmp_path: Path,
) -> None:
    wt_go = _write_tree(
        tmp_path / "go_repo",
        {
            "go.mod": "module example.com/demo\n\ngo 1.21\n",
            "calc_test.go": 'package demo\nimport "testing"\nfunc TestA(t *testing.T) {}\n',
        },
    )
    wt_node = _write_tree(
        tmp_path / "node_repo",
        {
            "package.json": '{"name": "demo", "scripts": {"test": "node --test"}}\n',
            "tests/a.test.js": "const test = require('node:test'); test('a', () => {});\n",
        },
    )
    empty_env = {"PATH": ""}

    go_adapter = GoTestAdapter()
    assert go_adapter.is_available(wt_go, env=empty_env)[0] is False
    go_res = go_adapter.run(wt_go, env=empty_env, timeout=15)
    assert len(go_res) == 1 and go_res[0].failure_kind == FailureKind.INFRA

    node_adapter = NodeTestAdapter()
    assert node_adapter.is_available(wt_node, env=empty_env)[0] is False
    node_res = node_adapter.run(wt_node, env=empty_env, timeout=15)
    assert len(node_res) == 1 and node_res[0].failure_kind == FailureKind.INFRA

    cmd_adapter = GenericCmdAdapter("python --version")
    assert cmd_adapter.is_available(wt_go, env=empty_env)[0] is False
    cmd_res = cmd_adapter.run(wt_go, env=empty_env, timeout=15)
    assert len(cmd_res) == 1 and cmd_res[0].failure_kind == FailureKind.INFRA


def test_classify_failure_kind_node_esm_and_multiline_tap_typeerror() -> None:
    kind_rel, sym_rel = classify_failure_kind(
        "name: SyntaxError\n"
        "error: The requested module './ledger.js' does not provide an export named 'largestCredit'"
    )
    assert kind_rel == FailureKind.MISSING_SYMBOL
    assert sym_rel == "ledger.largestCredit"

    kind_file_url, sym_file_url = classify_failure_kind(
        "SyntaxError: The requested module 'file:///tmp/work/src/ledger.js' "
        "does not provide an export named 'largestCredit'"
    )
    assert kind_file_url == FailureKind.MISSING_SYMBOL
    assert sym_file_url == "ledger.largestCredit"

    kind_sub, sym_sub = classify_failure_kind(
        "name: SyntaxError\n"
        "error: The requested module './sub/ledger.mjs' does not provide an export named 'largestCredit'"
    )
    assert kind_sub == FailureKind.MISSING_SYMBOL
    assert sym_sub in {"sub/ledger.largestCredit", "sub.ledger.largestCredit"}

    kind_ns_code, sym_ns_code = classify_failure_kind(
        "name: TypeError\n"
        "code: ERR_INVALID\n"
        "error: L.largestCredit is not a function"
    )
    assert kind_ns_code == FailureKind.MISSING_SYMBOL
    assert sym_ns_code == "largestCredit"

    kind_ns, sym_ns = classify_failure_kind(
        "name: TypeError\n"
        "ledger.largestCredit is not a function"
    )
    assert kind_ns == FailureKind.MISSING_SYMBOL
    assert sym_ns == "largestCredit"

    kind_syn, sym_syn = classify_failure_kind("SyntaxError: Unexpected token '}'")
    assert kind_syn == FailureKind.SYNTAX
    assert sym_syn is None


def test_python_pytest_adapter_bare_pytest_and_unittest_helpers(
    tmp_path: Path,
) -> None:
    pytest_adapter = PythonPytestAdapter()
    unittest_adapter = PythonUnittestAdapter()

    # 1. Bare pytest function without pytest.ini, conftest.py, pyproject.toml, or import pytest
    bare_fn = _write_tree(
        tmp_path / "bare_fn",
        {
            "pricing.py": "def apply_fee(x):\n    return x\n",
            "tests/test_pricing.py": "def test_apply_fee():\n    assert 1 == 1\n",
        },
    )
    changed_pricing = [_changed("tests/test_pricing.py", FileSurface.TEST)]
    assert pytest_adapter.detect(bare_fn, changed_pricing) is True
    assert unittest_adapter.detect(bare_fn, changed_pricing) is False

    # 2. Bare pytest using unittest.mock must still select pytest
    bare_mock = _write_tree(
        tmp_path / "bare_mock",
        {
            "pricing.py": "def apply_fee(x):\n    return x\n",
            "tests/test_pricing.py": (
                "from unittest.mock import patch\n\n"
                "def test_apply_fee():\n"
                "    with patch('pricing.apply_fee', return_value=1):\n"
                "        assert 1 == 1\n"
            ),
        },
    )
    assert pytest_adapter.detect(bare_mock, changed_pricing) is True
    assert unittest_adapter.detect(bare_mock, changed_pricing) is False

    # 3. Bare Test* class (not inheriting unittest.TestCase)
    bare_cls = _write_tree(
        tmp_path / "bare_cls",
        {
            "pricing.py": "def apply_fee(x):\n    return x\n",
            "tests/test_pricing.py": (
                "class TestPricing:\n"
                "    def test_ok(self):\n"
                "        assert True\n"
            ),
        },
    )
    assert pytest_adapter.detect(bare_cls, changed_pricing) is True
    assert unittest_adapter.detect(bare_cls, changed_pricing) is False

    # 4. Pure unittest repo with a non-test helper file defining test_helper()
    unit_with_helper = _write_tree(
        tmp_path / "unit_with_helper",
        {
            "calc.py": "def add(a, b):\n    return a + b\n",
            "tests/helpers.py": "def test_helper():\n    pass\n",
            "tests/test_calc.py": (
                "import unittest\n\n"
                "class TestCalc(unittest.TestCase):\n"
                "    def test_add(self):\n"
                "        self.assertEqual(1 + 1, 2)\n"
            ),
        },
    )
    changed_calc = [_changed("tests/test_calc.py", FileSurface.TEST)]
    assert pytest_adapter.detect(unit_with_helper, changed_calc) is False
    assert unittest_adapter.detect(unit_with_helper, changed_calc) is True

    # 5. SyntaxError fallback on bare test_*.py
    syntax_bare = _write_tree(
        tmp_path / "syntax_bare",
        {
            "tests/test_broken.py": "def test_ok():\n    x = (\n",
        },
    )
    changed_broken = [_changed("tests/test_broken.py", FileSurface.TEST)]
    assert pytest_adapter.detect(syntax_bare, changed_broken) is True
    assert unittest_adapter.detect(syntax_bare, changed_broken) is False


def test_go_multiline_comparison_requires_error_events(tmp_path: Path) -> None:
    from truegreen.adapters.go_runner import _go_parse_json_events

    def classify(kinds):
        events = [
            {"Action": "output", "OutputType": kind, "Output": line + "\n"}
            for kind, line in zip(kinds, [
                "    util_test.go:1589: panic message:",
                "        got:  cannot ignore empty interface",
                "        want: IgnoreInterfaces requires a non-empty interface",
            ])
        ]
        events.append({"Action": "fail"})
        raw = "\n".join(json.dumps(dict(event, Package="cmp", Test="TestPanic/IgnoreInterfaces#04"))
                        for event in events)
        results, _ = _go_parse_json_events(raw, tmp_path, "cmp")
        return results[0].failure_kind

    assert classify(["error", "error-continue", "error-continue"]) == FailureKind.ASSERTION
    assert classify(["log", "log-continue", "log-continue"]) == FailureKind.OTHER
    assert classify(["error", "error-continue", "log-continue"]) == FailureKind.OTHER


def test_go_comparison_requires_error_event(tmp_path: Path) -> None:
    from truegreen.adapters.go_runner import _go_parse_json_events

    def classify(kind, message):
        test = dict(Package="github.com/dustin/go-humanize", Test="TestByteParsing")
        event = dict(test, Action="output", Output=f"    bytes_test.go:57: {message}\n")
        if kind:
            event["OutputType"] = kind
        raw = json.dumps(event) + "\n" + json.dumps(dict(test, Action="fail"))
        results, _ = _go_parse_json_events(raw, tmp_path, test["Package"])
        return results[0].failure_kind

    quoted = "Expected 'About an hour' but got '46 minutes'"
    assert classify("error", quoted) == FailureKind.ASSERTION
    assert classify("log", quoted) == FailureKind.OTHER
    assert classify(None, quoted) == FailureKind.OTHER
    assert classify("error", "Expected 'x' but got 'x'") == FailureKind.OTHER
    assert classify("error", "Expected 'x' but got timeout") == FailureKind.OTHER
    comparison = "Expected 42000000 for 42MiB, got 44040192"
    assert classify("error", comparison) == FailureKind.ASSERTION
    assert classify(None, comparison) == FailureKind.OTHER
    assert classify("log", comparison) == FailureKind.OTHER
    assert classify("error", "Expected 42000000 for 42MiB, got timeout") == FailureKind.OTHER
    assert classify("error", "Expected 1 for input, got 1") == FailureKind.OTHER


@pytest.mark.parametrize("adapter", [PythonPytestAdapter(), PythonUnittestAdapter()])
def test_src_layout_uses_each_snapshot_for_collection_and_execution(tmp_path, adapter):
    installed = _write_tree(tmp_path / "installed", {"ledger/__init__.py": "VALUE = 99"})
    env = dict(os.environ, PYTHONPATH=str(installed))
    for value in (1, 2):
        tree = _write_tree(tmp_path / str(value), {
            "pyproject.toml": '[project]\nname = "ledger"\nversion = "1.0"\n',
            "src/ledger/__init__.py": f"VALUE = {value}\n",
            "tests/test_value.py": (
                "import unittest\nfrom ledger import VALUE\n"
                f"class TestValue(unittest.TestCase):\n    def test_{value}(self):\n"
                f"        self.assertEqual(VALUE, {value})\n"
            ),
        })
        ids, error = adapter.collect_test_ids(tree, env, timeout=30)
        assert error is None and len(ids) == 1
        results = adapter.run(tree, env, timeout=30)
        assert [(row.test_id, row.status) for row in results] == [(next(iter(ids)), "passed")]
    assert env["PYTHONPATH"] == str(installed)

def test_unittest_suffix_and_overlapping_names(tmp_path: Path) -> None:
    case = "import unittest\nclass Colors(unittest.TestCase):\n    def test_red(self): self.assertEqual(34, 31)\n"
    wt = _write_tree(tmp_path / "project", {
        "colors/__init__.py": "",
        "colors/tests/__init__.py": "",
        "colors/tests/ansi_test.py": case,
        "tests/test_overlap_test.py": case,
    })
    adapter = PythonUnittestAdapter()
    env = _host_env(tmp_path)
    ids, err = adapter.collect_test_ids(wt, env, timeout=30)
    assert err is None and len(ids) == 2
    results = adapter.run(wt, env, timeout=30)
    assert len(results) == 2 and all(r.status == "failed" for r in results)


def test_unittest_empty_discovery_is_inconclusive(tmp_path: Path) -> None:
    wt = _write_tree(tmp_path / "project", {"tests/test_empty.py": "import unittest\n"})
    adapter = PythonUnittestAdapter()
    env = _host_env(tmp_path)
    ids, err = adapter.collect_test_ids(wt, env, timeout=30)
    assert not ids and err and "no tests" in err
    results = adapter.run(wt, env, timeout=30)
    assert len(results) == 1 and results[0].failure_kind == FailureKind.INFRA
    assert adapter.run(wt, env, timeout=30, target_tests=[]) == []


def test_mixed_unittest_and_standalone_function(tmp_path: Path) -> None:
    wt = _write_tree(tmp_path / "mixed", {
        "ansi_test.py": (
            "import unittest\nclass Colors(unittest.TestCase):\n"
            "    def test_red(self): pass\ndef test_clear(): assert False\n"
        ),
    })
    assert PythonPytestAdapter().detect(wt, [])
