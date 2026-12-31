"""Python test runner adapters: pytest and strict unittest fallback."""

from __future__ import annotations

import ast
import configparser
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import tomllib
from typing import Any, Mapping, Optional

from ..git_ops import ChangedFile
from ..models import FailureKind, FileSurface, TestResult
from .base import (
    _base_child_env,
    classify_failure_kind,
    normalize_test_id,
    parse_junit_xml,
    resolve_python_executable,
)


_PY_IGNORED_DIRS = frozenset(
    {".git", "node_modules", "vendor", ".venv", "venv", "__pycache__", ".tox", ".pytest_cache"}
)
_PY_IMPORT_PYTEST_RE = re.compile(
    r"^\s*(?:import\s+pytest\b|from\s+pytest(?:\.|\s+import\b))"
)
_PY_UNITTEST_CLASS_RE = re.compile(
    r"^\s*class\s+\w+\s*\([^)]*\b(?:TestCase|IsolatedAsyncioTestCase)\b"
)
_PY_BARE_DEF_RE = re.compile(r"^(?:async\s+)?def\s+test_\w+\s*\(")
_PY_BARE_CLASS_RE = re.compile(r"^class\s+Test\w+\b")
_PY_INDENTED_DEF_RE = re.compile(r"^\s+(?:async\s+)?def\s+test_\w+\s*\(")

_PY_UNITTEST_SCRIPT = r"""
import inspect
import json
import os
import sys
import traceback
import unittest
from pathlib import Path

mode = sys.argv[1]
out_path = Path(sys.argv[2])
wt_dir = Path(sys.argv[3]).resolve()
targets = json.loads(sys.argv[4]) if len(sys.argv) > 4 else None

if str(wt_dir) not in sys.path:
    sys.path.insert(0, str(wt_dir))


def norm_rel(p: str) -> str:
    try:
        rel = Path(p).resolve().relative_to(wt_dir).as_posix()
    except Exception:
        rel = p.replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    return rel


def resolve_mod_file(mod_name: str) -> str | None:
    parts = [x for x in mod_name.split(".") if x]
    if not parts:
        return None
    cand = wt_dir.joinpath(*parts).with_suffix(".py")
    if cand.is_file():
        return norm_rel(str(cand))
    cand_init = wt_dir.joinpath(*parts, "__init__.py")
    if cand_init.is_file():
        return norm_rel(str(cand_init))
    tests_cand = wt_dir.joinpath("tests", *parts).with_suffix(".py")
    if tests_cand.is_file():
        return norm_rel(str(tests_cand))
    return None


def discover_cases() -> list[unittest.TestCase]:
    loader = unittest.TestLoader()
    suites = [loader.discover(start_dir=str(wt_dir), top_level_dir=str(wt_dir))]
    tests_dir = wt_dir / "tests"
    if tests_dir.is_dir() and not (tests_dir / "__init__.py").is_file():
        if str(tests_dir) not in sys.path:
            sys.path.insert(0, str(tests_dir))
        suites.append(loader.discover(start_dir=str(tests_dir), top_level_dir=str(tests_dir)))

    cases: list[unittest.TestCase] = []
    seen_keys: set[tuple[str, str, str]] = set()

    def walk(suite: unittest.TestSuite) -> None:
        for item in suite:
            if isinstance(item, unittest.TestSuite):
                walk(item)
            else:
                cls = type(item)
                mname = getattr(item, "_testMethodName", "")
                key = (cls.__module__, cls.__name__, mname)
                if key not in seen_keys:
                    seen_keys.add(key)
                    cases.append(item)

    for s in suites:
        walk(s)
    return cases


def case_info(tc: unittest.TestCase) -> tuple[str, str, str | None, int | None]:
    cls = type(tc)
    mname = getattr(tc, "_testMethodName", "")
    if cls.__name__ == "_FailedTest":
        rel = resolve_mod_file(mname)
        return (rel or mname), "module", rel, None
    src_file = inspect.getsourcefile(cls) or sys.modules.get(cls.__module__, None).__file__ if cls.__module__ in sys.modules else None
    rel = norm_rel(src_file) if src_file else cls.__module__.replace(".", "/") + ".py"
    line_no = None
    meth = getattr(tc, mname, None)
    if meth is not None:
        try:
            _, line_no = inspect.getsourcelines(meth)
        except Exception:
            line_no = None
    tid = f"{rel}::{cls.__name__}::{mname}"
    return tid, "test", rel, line_no


def matches_targets(tid: str, scope: str, rel: str | None, target_list: list[str] | None) -> bool:
    if target_list is None:
        return True
    target_set = set(target_list)
    if tid in target_set:
        return True
    if rel and rel in target_set:
        return True
    if scope == "module" and rel:
        for t in target_set:
            if t == rel or t.startswith(rel + "::"):
                return True
    for t in target_set:
        if "::" not in t and rel == t:
            return True
    return False


cases = discover_cases()
if mode == "--collect":
    ids: list[str] = []
    errors: list[str] = []
    for tc in cases:
        tid, scope, rel, _ = case_info(tc)
        if scope == "module":
            try:
                tc.debug()
            except Exception:
                errors.append(f"{tid}: {traceback.format_exc()}")
        else:
            ids.append(tid)
    out_path.write_text(json.dumps({"ids": ids, "errors": errors}), encoding="utf-8")
    sys.exit(0)

records: list[dict[str, object]] = []
filtered: list[unittest.TestCase] = []
for tc in cases:
    tid, scope, rel, _ = case_info(tc)
    if matches_targets(tid, scope, rel, targets):
        filtered.append(tc)


class _JsonResult(unittest.TestResult):
    def _rec(self, tc: unittest.TestCase, status: str, msg: str = "") -> None:
        tid, scope, rel, line_no = case_info(tc)
        records.append(
            {
                "test_id": tid,
                "scope": scope,
                "status": status,
                "message": msg,
                "file": rel,
                "line": line_no,
            }
        )

    def addSuccess(self, test: unittest.TestCase) -> None:
        super().addSuccess(test)
        self._rec(test, "passed")

    def addFailure(self, test: unittest.TestCase, err) -> None:
        super().addFailure(test, err)
        self._rec(test, "failed", self._exc_info_to_string(err, test))

    def addError(self, test: unittest.TestCase, err) -> None:
        super().addError(test, err)
        self._rec(test, "error", self._exc_info_to_string(err, test))

    def addSkip(self, test: unittest.TestCase, reason: str) -> None:
        super().addSkip(test, reason)
        self._rec(test, "skipped", reason)

    def addExpectedFailure(self, test: unittest.TestCase, err) -> None:
        super().addExpectedFailure(test, err)
        self._rec(test, "xfailed", self._exc_info_to_string(err, test))

    def addUnexpectedSuccess(self, test: unittest.TestCase) -> None:
        super().addUnexpectedSuccess(test)
        self._rec(test, "failed", "unexpected success")


res = _JsonResult()
suite = unittest.TestSuite(filtered)
suite.run(res)
out_path.write_text(json.dumps({"results": records}), encoding="utf-8")
"""


def _py_is_test_file(rel_posix: str, name: str) -> bool:
    if not name.endswith(".py") or name == "conftest.py":
        return False
    if name.startswith("test_") or name.endswith("_test.py"):
        return True
    parts = rel_posix.split("/")
    return "tests" in parts


def _py_pyproject_has_pytest(path: Path) -> bool:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return "pytest" in text.lower()

    tool = data.get("tool")
    if isinstance(tool, dict) and "pytest" in tool:
        return True

    def _list_has_pytest(val: Any) -> bool:
        if isinstance(val, list):
            return any(
                isinstance(item, str)
                and bool(re.match(r"^\s*pytest\b", item, re.IGNORECASE))
                for item in val
            )
        return False

    project = data.get("project")
    if isinstance(project, dict):
        if _list_has_pytest(project.get("dependencies")):
            return True
        opt = project.get("optional-dependencies")
        if isinstance(opt, dict):
            for group_deps in opt.values():
                if _list_has_pytest(group_deps):
                    return True

    dep_groups = data.get("dependency-groups")
    if isinstance(dep_groups, dict):
        for group_deps in dep_groups.values():
            if _list_has_pytest(group_deps):
                return True

    if isinstance(tool, dict) and isinstance(tool.get("poetry"), dict):
        poetry = tool["poetry"]
        for key in ("dependencies", "dev-dependencies"):
            deps = poetry.get(key)
            if isinstance(deps, dict) and "pytest" in deps:
                return True
        groups = poetry.get("group")
        if isinstance(groups, dict):
            for grp in groups.values():
                if isinstance(grp, dict) and isinstance(grp.get("dependencies"), dict):
                    if "pytest" in grp["dependencies"]:
                        return True
    return False


def _py_ini_has_pytest(path: Path) -> bool:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    cp = configparser.ConfigParser(interpolation=None)
    try:
        cp.read_string(text)
    except configparser.Error:
        return "pytest" in text.lower()
    for sec in cp.sections():
        if sec == "pytest" or sec == "tool:pytest" or sec.startswith("tool:pytest:"):
            return True
        for opt in cp.options(sec):
            val = cp.get(sec, opt, fallback="")
            if re.search(r"\bpytest\b", val):
                return True
    return False


def _py_source_imports_pytest(path: Path) -> bool:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return any(_PY_IMPORT_PYTEST_RE.match(line) for line in text.splitlines())

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "pytest" or alias.name.startswith("pytest."):
                    return True
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "pytest" or mod.startswith("pytest."):
                return True
    return False


def _py_is_unittest_runner_module(mod: str) -> bool:
    if mod == "unittest":
        return True
    return (
        mod.startswith("unittest.")
        and mod != "unittest.mock"
        and not mod.startswith("unittest.mock.")
    )


def _py_base_is_testcase(base: ast.expr) -> bool:
    if isinstance(base, ast.Name):
        return base.id in {"TestCase", "IsolatedAsyncioTestCase"}
    if isinstance(base, ast.Attribute):
        return base.attr in {"TestCase", "IsolatedAsyncioTestCase"}
    return False


def _py_text_uses_unittest(text: str) -> bool:
    for line in text.splitlines():
        if _PY_UNITTEST_CLASS_RE.match(line):
            return True
        imp_match = re.match(r"^\s*import\s+(.+)", line)
        if imp_match:
            for part in imp_match.group(1).split("#", 1)[0].split(","):
                tokens = part.strip().split()
                if tokens and _py_is_unittest_runner_module(tokens[0]):
                    return True
            continue
        from_match = re.match(r"^\s*from\s+([A-Za-z_][\w.]*)\s+import\s+(.+)", line)
        if from_match:
            mod = from_match.group(1)
            if mod == "unittest":
                names_part = from_match.group(2).split("#", 1)[0]
                for part in names_part.split(","):
                    cleaned = part.strip().lstrip("(").rstrip(")")
                    if not cleaned:
                        continue
                    name = cleaned.split()[0]
                    if name != "mock":
                        return True
            elif _py_is_unittest_runner_module(mod):
                return True
    return False


def _py_source_uses_unittest(path: Path) -> bool:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return _py_text_uses_unittest(text)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _py_is_unittest_runner_module(alias.name):
                    return True
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "unittest":
                if any(alias.name != "mock" for alias in node.names):
                    return True
            elif _py_is_unittest_runner_module(mod):
                return True
        elif isinstance(node, ast.ClassDef):
            if any(_py_base_is_testcase(base) for base in node.bases):
                return True
    return False


def _py_source_has_bare_pytest(path: Path) -> bool:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    try:
        tree = ast.parse(text)
    except SyntaxError:
        if _py_text_uses_unittest(text):
            return False
        lines = text.splitlines()
        if any(_PY_BARE_DEF_RE.match(line) for line in lines):
            return True
        has_test_class = any(_PY_BARE_CLASS_RE.match(line) for line in lines)
        has_indented_test_def = any(_PY_INDENTED_DEF_RE.match(line) for line in lines)
        return has_test_class and has_indented_test_def

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("test_"):
                return True
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            if any(_py_base_is_testcase(base) for base in node.bases):
                continue
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if item.name.startswith("test_"):
                        return True
    return False


def has_pytest_indicators(wt_dir: Path) -> bool:
    if not wt_dir.is_dir():
        return False

    test_files: list[Path] = []
    for root, dirs, files in os.walk(wt_dir):
        dirs[:] = sorted(d for d in dirs if d not in _PY_IGNORED_DIRS)
        root_path = Path(root)
        for fname in sorted(files):
            fpath = root_path / fname
            if fname in {"pytest.ini", "conftest.py"}:
                return True
            if fname == "pyproject.toml" and _py_pyproject_has_pytest(fpath):
                return True
            if fname in {"setup.cfg", "tox.ini"} and _py_ini_has_pytest(fpath):
                return True
            rel = fpath.relative_to(wt_dir).as_posix()
            if _py_is_test_file(rel, fname):
                test_files.append(fpath)

    for tf in test_files:
        if _py_source_imports_pytest(tf):
            return True

    named_test_files = [
        tf
        for tf in test_files
        if tf.name.startswith("test_") or tf.name.endswith("_test.py")
    ]
    if any(_py_source_uses_unittest(tf) for tf in named_test_files):
        return False
    return any(_py_source_has_bare_pytest(tf) for tf in named_test_files)


def _py_has_python_tests(wt_dir: Path, changed_files: list[ChangedFile]) -> bool:
    if wt_dir.is_dir():
        for root, dirs, files in os.walk(wt_dir):
            dirs[:] = sorted(d for d in dirs if d not in _PY_IGNORED_DIRS)
            root_path = Path(root)
            for fname in files:
                rel = (root_path / fname).relative_to(wt_dir).as_posix()
                if _py_is_test_file(rel, fname):
                    return True
    return any(
        cf.surface == FileSurface.TEST and cf.path.endswith(".py")
        for cf in changed_files
    )


def _py_tmp_root(env: Mapping[str, str]) -> Path:
    raw = (env.get("TMPDIR") or "").strip()
    if raw:
        p = Path(raw)
        if p.is_dir():
            return p
    return Path(tempfile.gettempdir())


def _py_test_env(wt_dir: Path, env: Mapping[str, str], tmp_root: Path) -> dict[str, str]:
    child = _base_child_env(env, tmp_root)
    src = wt_dir / "src"
    if src.is_dir() and not src.is_symlink() and any(
        (wt_dir / name).is_file() for name in ("pyproject.toml", "setup.cfg", "setup.py")
    ):
        # Each matrix cell must import its own package before any installed copy.
        existing = child.get("PYTHONPATH")
        child["PYTHONPATH"] = str(src.resolve()) + (os.pathsep + existing if existing else "")
    return child


class PythonPytestAdapter:
    name = "pytest"
    wolfi_package = "py3.13-pytest"

    def detect(self, wt_dir: Path, changed_files: list[ChangedFile]) -> bool:
        return has_pytest_indicators(wt_dir)

    def is_available(
        self, wt_dir: Path, env: Mapping[str, str] | None = None
    ) -> tuple[bool, Optional[str]]:
        eff_env = os.environ if env is None else env
        py = resolve_python_executable(eff_env)
        tmp_root = _py_tmp_root(eff_env)
        child_env = _base_child_env(eff_env, tmp_root)
        try:
            proc = subprocess.run(
                [py, "-m", "pytest", "--version"],
                shell=False,
                cwd=wt_dir,
                env=child_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False, self.wolfi_package
        if proc.returncode == 0:
            return True, None
        return False, self.wolfi_package

    def collect_test_ids(
        self, wt_dir: Path, env: Mapping[str, str], timeout: int
    ) -> tuple[set[str], Optional[str]]:
        py = resolve_python_executable(env)
        tmp_root = _py_tmp_root(env)
        child_env = _py_test_env(wt_dir, env, tmp_root)
        try:
            proc = subprocess.run(
                [py, "-m", "pytest", "--collect-only", "-q"],
                shell=False,
                cwd=wt_dir,
                env=child_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return set(), f"pytest --collect-only timed out after {timeout}s"
        except OSError as exc:
            return set(), f"pytest --collect-only failed: {exc}"

        if proc.returncode == 5:
            return set(), None

        ids: set[str] = set()
        for raw_line in proc.stdout.splitlines():
            line = raw_line.strip()
            if not line or "::" not in line:
                continue
            if line.startswith(("=", "-", ">", "E ", "ERROR", "WARNING")):
                continue
            ids.add(normalize_test_id(line, wt_dir))

        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip() or f"pytest exited {proc.returncode}"
            return ids, err
        return ids, None

    def run(
        self,
        wt_dir: Path,
        env: Mapping[str, str],
        timeout: int,
        target_tests: list[str] | None = None,
    ) -> list[TestResult]:
        if target_tests is not None and len(target_tests) == 0:
            return []

        py = resolve_python_executable(env)
        tmp_root = _py_tmp_root(env)
        child_env = _py_test_env(wt_dir, env, tmp_root)
        xml_path: Optional[Path] = None

        try:
            with tempfile.NamedTemporaryFile(
                dir=tmp_root, prefix="tg_pytest_", suffix=".xml", delete=False
            ) as tf:
                xml_path = Path(tf.name)

            cmd = [
                py,
                "-m",
                "pytest",
                "--continue-on-collection-errors",
                f"--junitxml={xml_path}",
                "-q",
            ]
            if target_tests:
                cmd.extend(target_tests)

            try:
                proc = subprocess.run(
                    cmd,
                    shell=False,
                    cwd=wt_dir,
                    env=child_env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return [
                    TestResult(
                        test_id="<pytest>",
                        scope="module",
                        status="error",
                        failure_kind=FailureKind.INFRA,
                        message=f"pytest timed out after {timeout}s",
                    )
                ]
            except OSError as exc:
                return [
                    TestResult(
                        test_id="<pytest>",
                        scope="module",
                        status="error",
                        failure_kind=FailureKind.INFRA,
                        message=f"failed to invoke pytest: {exc}",
                    )
                ]

            if proc.returncode == 5:
                return []

            parsed: list[TestResult] = []
            xml_valid = False
            if xml_path.is_file() and xml_path.stat().st_size > 0:
                try:
                    parsed = parse_junit_xml(xml_path, wt_dir)
                    xml_valid = True
                except Exception:
                    xml_valid = False

            if xml_valid and parsed:
                return parsed

            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout).strip() or f"pytest exited {proc.returncode}"
                return [
                    TestResult(
                        test_id="<pytest>",
                        scope="module",
                        status="error",
                        failure_kind=FailureKind.INFRA,
                        message=detail,
                    )
                ]

            return parsed
        finally:
            if xml_path is not None:
                try:
                    xml_path.unlink(missing_ok=True)
                except OSError:
                    pass


class PythonUnittestAdapter:
    name = "unittest"
    wolfi_package = "python-3.13"

    def detect(self, wt_dir: Path, changed_files: list[ChangedFile]) -> bool:
        if has_pytest_indicators(wt_dir):
            return False
        return _py_has_python_tests(wt_dir, changed_files)

    def is_available(
        self, wt_dir: Path, env: Mapping[str, str] | None = None
    ) -> tuple[bool, Optional[str]]:
        eff_env = os.environ if env is None else env
        py = resolve_python_executable(eff_env)
        tmp_root = _py_tmp_root(eff_env)
        child_env = _base_child_env(eff_env, tmp_root)
        try:
            proc = subprocess.run(
                [py, "-c", "import unittest"],
                shell=False,
                cwd=wt_dir,
                env=child_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False, self.wolfi_package
        if proc.returncode == 0:
            return True, None
        return False, self.wolfi_package

    def collect_test_ids(
        self, wt_dir: Path, env: Mapping[str, str], timeout: int
    ) -> tuple[set[str], Optional[str]]:
        py = resolve_python_executable(env)
        tmp_root = _py_tmp_root(env)
        child_env = _py_test_env(wt_dir, env, tmp_root)
        out_path: Optional[Path] = None

        try:
            with tempfile.NamedTemporaryFile(
                dir=tmp_root, prefix="tg_ut_collect_", suffix=".json", delete=False
            ) as tf:
                out_path = Path(tf.name)

            try:
                proc = subprocess.run(
                    [py, "-c", _PY_UNITTEST_SCRIPT, "--collect", str(out_path), str(wt_dir)],
                    shell=False,
                    cwd=wt_dir,
                    env=child_env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return set(), f"unittest discover timed out after {timeout}s"
            except OSError as exc:
                return set(), f"unittest discover failed: {exc}"

            if proc.returncode != 0 or not out_path.is_file():
                err = (proc.stderr or proc.stdout).strip() or f"unittest exited {proc.returncode}"
                return set(), err

            payload = json.loads(out_path.read_text(encoding="utf-8"))
            ids = {normalize_test_id(tid, wt_dir) for tid in payload.get("ids", [])}
            errors = payload.get("errors", [])
            err_msg = "\n".join(errors) if errors else None
            return ids, err_msg
        finally:
            if out_path is not None:
                try:
                    out_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def run(
        self,
        wt_dir: Path,
        env: Mapping[str, str],
        timeout: int,
        target_tests: list[str] | None = None,
    ) -> list[TestResult]:
        if target_tests is not None and len(target_tests) == 0:
            return []

        py = resolve_python_executable(env)
        tmp_root = _py_tmp_root(env)
        child_env = _py_test_env(wt_dir, env, tmp_root)
        out_path: Optional[Path] = None

        try:
            with tempfile.NamedTemporaryFile(
                dir=tmp_root, prefix="tg_ut_run_", suffix=".json", delete=False
            ) as tf:
                out_path = Path(tf.name)

            cmd = [
                py,
                "-c",
                _PY_UNITTEST_SCRIPT,
                "--run",
                str(out_path),
                str(wt_dir),
            ]
            if target_tests is not None:
                cmd.append(json.dumps(target_tests))

            try:
                proc = subprocess.run(
                    cmd,
                    shell=False,
                    cwd=wt_dir,
                    env=child_env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return [
                    TestResult(
                        test_id="<unittest>",
                        scope="module",
                        status="error",
                        failure_kind=FailureKind.INFRA,
                        message=f"unittest timed out after {timeout}s",
                    )
                ]
            except OSError as exc:
                return [
                    TestResult(
                        test_id="<unittest>",
                        scope="module",
                        status="error",
                        failure_kind=FailureKind.INFRA,
                        message=f"failed to invoke unittest: {exc}",
                    )
                ]

            if proc.returncode != 0 or not out_path.is_file():
                err = (proc.stderr or proc.stdout).strip() or f"unittest exited {proc.returncode}"
                return [
                    TestResult(
                        test_id="<unittest>",
                        scope="module",
                        status="error",
                        failure_kind=FailureKind.INFRA,
                        message=err,
                    )
                ]

            payload = json.loads(out_path.read_text(encoding="utf-8"))
            results: list[TestResult] = []
            for rec in payload.get("results", []):
                status = str(rec.get("status", "error"))
                msg = str(rec.get("message", ""))
                fk: Optional[FailureKind] = None
                sym: Optional[str] = None
                if status in {"failed", "error"}:
                    fk, sym = classify_failure_kind(msg)
                raw_file = rec.get("file")
                rel_file = (
                    normalize_test_id(str(raw_file), wt_dir)
                    if raw_file
                    else None
                )
                line_val = rec.get("line")
                line_no = int(line_val) if isinstance(line_val, int) else None
                results.append(
                    TestResult(
                        test_id=normalize_test_id(str(rec.get("test_id", "")), wt_dir),
                        scope=rec.get("scope", "test"),
                        status=status,  # type: ignore[arg-type]
                        failure_kind=fk,
                        message=msg,
                        file=rel_file,
                        line=line_no,
                        missing_symbol=sym,
                    )
                )
            return results
        finally:
            if out_path is not None:
                try:
                    out_path.unlink(missing_ok=True)
                except OSError:
                    pass
