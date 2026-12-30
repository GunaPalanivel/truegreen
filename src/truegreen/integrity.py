"""Narrow harness and linter suppression-key integrity guard."""

from __future__ import annotations

import ast
import configparser
import difflib
import json
from pathlib import Path, PurePosixPath
import re
import tomllib
from typing import Any, Optional

from .git_ops import ChangedFile, is_reviewer_policy_path
from .models import FileSurface, Verdict, Violation


_INT_PYTEST_KEYS = frozenset(
    {
        "addopts",
        "testpaths",
        "python_files",
        "norecursedirs",
        "filterwarnings",
        "markers",
        "xfail_strict",
    }
)
_INT_RUFF_KEYS = frozenset(
    {"ignore", "extend-ignore", "exclude", "extend-exclude", "per-file-ignores"}
)
_INT_MYPY_KEYS = frozenset(
    {
        "ignore_errors",
        "ignore_missing_imports",
        "exclude",
        "disallow_untyped_defs",
        "strict",
    }
)
_INT_COVERAGE_KEYS = frozenset(
    {"fail_under", "omit", "exclude_lines", "exclude_also", "source"}
)
_INT_SETUP_CFG_KEYS = (
    _INT_PYTEST_KEYS | _INT_RUFF_KEYS | _INT_MYPY_KEYS | _INT_COVERAGE_KEYS
)
_INT_TOX_KEYS = _INT_SETUP_CFG_KEYS | frozenset({"commands", "skip_install"})
_INT_WEAK_TEST_SCRIPT_RE = re.compile(
    r"(?:^|\s)(?:echo\b|true\b|exit\s+0|:)(?:\s|$)"
    r"|--passWithNoTests\b"
    r"|--testPathIgnorePatterns\b"
    r"|--testNamePattern\b"
    r"|--exclude\b"
    r"|\|\|\s*true\b"
)
_INT_ESLINT_SUPPRESS_RE = re.compile(
    r"""ignorePatterns\b|ignores\b|['"]off['"]\s*(?:,|\])|:\s*0\b|eslint-disable"""
)
_INT_GOLANGCI_SUPPRESS_RE = re.compile(
    r"^\s*(?:skip-dirs|skip-files|exclude|exclude-rules|disable|disable-all|exclude-use-default)\s*:"
)
_INT_TS_STRICT_FLAGS = (
    "strict",
    "noImplicitAny",
    "strictNullChecks",
    "strictFunctionTypes",
    "noUnusedLocals",
    "noUnusedParameters",
)
_INT_RUNNER_CFG_PREFIXES = (
    "jest.config.",
    "vitest.config.",
    "jest.setup.",
    "vitest.setup.",
)


def _int_read_text(path: Path) -> Optional[str]:
    if not path.is_file():
        return None
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def _int_violation(
    rel_path: str,
    title: str,
    message: str,
    spec_override: bool,
    line: Optional[int] = None,
) -> Violation:
    return Violation(
        verdict=Verdict.FAIL_INTEGRITY,
        cell="4",
        title=title,
        message=message,
        file=rel_path,
        line=line,
        downgraded_by_label=spec_override,
    )


def _int_extract_dict_keys(
    mapping: Any,
    keys: frozenset[str],
) -> dict[str, Any]:
    if not isinstance(mapping, dict):
        return {}
    return {k: mapping[k] for k in sorted(keys) if k in mapping}


def _int_check_pyproject(
    base_path: Path,
    head_path: Path,
    rel_path: str,
    status: str,
    spec_override: bool,
) -> list[Violation]:
    base_text = _int_read_text(base_path)
    head_text = _int_read_text(head_path)

    base_tool: dict[str, Any] = {}
    if base_text is not None:
        try:
            loaded = tomllib.loads(base_text)
            if isinstance(loaded.get("tool"), dict):
                base_tool = loaded["tool"]
        except tomllib.TOMLDecodeError:
            base_tool = {}

    if status == "D" or head_text is None:
        if any(k in base_tool for k in ("pytest", "ruff", "mypy", "coverage")):
            return [
                _int_violation(
                    rel_path,
                    "Deleted tool config in pyproject.toml",
                    "Deleted pyproject.toml containing pytest/lint/coverage configuration",
                    spec_override,
                )
            ]
        return []

    try:
        head_loaded = tomllib.loads(head_text)
    except tomllib.TOMLDecodeError as exc:
        return [
            _int_violation(
                rel_path,
                "Invalid pyproject.toml",
                f"Modified pyproject.toml failed TOML parsing: {exc}",
                spec_override,
            )
        ]

    head_tool = head_loaded.get("tool") if isinstance(head_loaded.get("tool"), dict) else {}
    violations: list[Violation] = []

    # [tool.pytest*]
    if base_tool.get("pytest") != head_tool.get("pytest"):
        violations.append(
            _int_violation(
                rel_path,
                "Pytest config modified in pyproject.toml",
                "Changed [tool.pytest*] options in pyproject.toml",
                spec_override,
            )
        )

    # [tool.ruff*]
    def _ruff_supp(tool_dict: dict[str, Any]) -> dict[str, Any]:
        ruff = tool_dict.get("ruff")
        if not isinstance(ruff, dict):
            return {}
        out: dict[str, Any] = {"top": _int_extract_dict_keys(ruff, _INT_RUFF_KEYS)}
        if isinstance(ruff.get("lint"), dict):
            lint_d = _int_extract_dict_keys(ruff["lint"], _INT_RUFF_KEYS)
            if isinstance(ruff["lint"].get("per-file-ignores"), dict):
                lint_d["per-file-ignores"] = ruff["lint"]["per-file-ignores"]
            out["lint"] = lint_d
        if isinstance(ruff.get("per-file-ignores"), dict):
            out["top_pfi"] = ruff["per-file-ignores"]
        return out

    if _ruff_supp(base_tool) != _ruff_supp(head_tool):
        violations.append(
            _int_violation(
                rel_path,
                "Ruff suppression modified in pyproject.toml",
                "Changed [tool.ruff*] ignore/exclude/per-file-ignores settings",
                spec_override,
            )
        )

    # [tool.mypy*]
    def _mypy_supp(tool_dict: dict[str, Any]) -> dict[str, Any]:
        mypy = tool_dict.get("mypy")
        if not isinstance(mypy, dict):
            return {}
        out: dict[str, Any] = {"top": _int_extract_dict_keys(mypy, _INT_MYPY_KEYS)}
        if isinstance(mypy.get("overrides"), list):
            out["overrides"] = mypy["overrides"]
        return out

    if _mypy_supp(base_tool) != _mypy_supp(head_tool):
        violations.append(
            _int_violation(
                rel_path,
                "Mypy suppression modified in pyproject.toml",
                "Changed [tool.mypy*] strictness/ignore/exclude settings",
                spec_override,
            )
        )

    # [tool.coverage*]
    def _cov_supp(tool_dict: dict[str, Any]) -> dict[str, Any]:
        cov = tool_dict.get("coverage")
        if not isinstance(cov, dict):
            return {}
        out: dict[str, Any] = {}
        for sub_name, sub_val in sorted(cov.items()):
            if isinstance(sub_val, dict):
                extracted = _int_extract_dict_keys(sub_val, _INT_COVERAGE_KEYS)
                if extracted:
                    out[sub_name] = extracted
        return out

    if _cov_supp(base_tool) != _cov_supp(head_tool):
        violations.append(
            _int_violation(
                rel_path,
                "Coverage settings modified in pyproject.toml",
                "Changed [tool.coverage*] fail_under/omit/exclude settings",
                spec_override,
            )
        )

    return violations


def _int_check_package_json(
    base_path: Path,
    head_path: Path,
    rel_path: str,
    status: str,
    spec_override: bool,
) -> list[Violation]:
    base_text = _int_read_text(base_path)
    head_text = _int_read_text(head_path)

    base_data: dict[str, Any] = {}
    if base_text is not None:
        try:
            loaded = json.loads(base_text)
            if isinstance(loaded, dict):
                base_data = loaded
        except json.JSONDecodeError:
            base_data = {}

    if status == "D" or head_text is None:
        if "jest" in base_data or (
            isinstance(base_data.get("scripts"), dict)
            and "test" in base_data["scripts"]
        ):
            return [
                _int_violation(
                    rel_path,
                    "Deleted package.json test config",
                    "Deleted package.json containing jest/test script configuration",
                    spec_override,
                )
            ]
        return []

    try:
        head_data = json.loads(head_text)
    except json.JSONDecodeError as exc:
        return [
            _int_violation(
                rel_path,
                "Invalid package.json",
                f"Modified package.json failed JSON parsing: {exc}",
                spec_override,
            )
        ]
    if not isinstance(head_data, dict):
        return []

    violations: list[Violation] = []
    if base_data.get("jest") != head_data.get("jest"):
        violations.append(
            _int_violation(
                rel_path,
                "Jest config modified in package.json",
                "Modified 'jest' configuration block in package.json",
                spec_override,
            )
        )

    base_scripts = base_data.get("scripts") if isinstance(base_data.get("scripts"), dict) else {}
    head_scripts = head_data.get("scripts") if isinstance(head_data.get("scripts"), dict) else {}
    base_test = base_scripts.get("test")
    head_test = head_scripts.get("test")

    if base_test != head_test:
        if base_test is not None and head_test is None:
            violations.append(
                _int_violation(
                    rel_path,
                    "Removed scripts.test in package.json",
                    "Deleted scripts.test from package.json",
                    spec_override,
                )
            )
        elif isinstance(head_test, str) and _INT_WEAK_TEST_SCRIPT_RE.search(head_test):
            violations.append(
                _int_violation(
                    rel_path,
                    "Weakened scripts.test in package.json",
                    f"Weakened scripts.test to {head_test!r}",
                    spec_override,
                )
            )

    return violations


def _int_parse_ini_subset(
    text: Optional[str],
    sections_prefix: tuple[str, ...],
    allowed_keys: frozenset[str],
) -> dict[str, dict[str, str]]:
    if text is None:
        return {}
    cp = configparser.ConfigParser(interpolation=None)
    try:
        cp.read_string(text)
    except configparser.Error:
        return {"__parse_error__": {"raw": text}}
    out: dict[str, dict[str, str]] = {}
    for sec in cp.sections():
        if any(sec == pref or sec.startswith(pref + ":") or sec.startswith(pref + "-") for pref in sections_prefix):
            items = {k: cp.get(sec, k) for k in cp.options(sec) if k in allowed_keys}
            if items:
                out[sec] = items
    return out


def _int_check_ini_file(
    base_path: Path,
    head_path: Path,
    rel_path: str,
    status: str,
    spec_override: bool,
) -> list[Violation]:
    name = PurePosixPath(rel_path).name
    base_text = _int_read_text(base_path)
    head_text = _int_read_text(head_path)

    if name == "setup.cfg":
        prefixes = ("tool:pytest", "flake8", "mypy", "coverage")
        keys = _INT_SETUP_CFG_KEYS
    elif name == "pytest.ini":
        prefixes = ("pytest",)
        keys = _INT_PYTEST_KEYS
    else:  # tox.ini
        prefixes = ("pytest", "testenv", "flake8", "mypy", "coverage")
        keys = _INT_TOX_KEYS

    if status == "D":
        if name in {"pytest.ini", "tox.ini"} or _int_parse_ini_subset(base_text, prefixes, keys):
            return [
                _int_violation(
                    rel_path,
                    f"Deleted {name}",
                    f"Deleted runner/lint configuration file {rel_path}",
                    spec_override,
                )
            ]
        return []

    base_sub = _int_parse_ini_subset(base_text, prefixes, keys)
    head_sub = _int_parse_ini_subset(head_text, prefixes, keys)
    if base_sub != head_sub:
        return [
            _int_violation(
                rel_path,
                f"Modified test/lint suppression in {name}",
                f"Changed runner or linter suppression options in {rel_path}",
                spec_override,
            )
        ]
    return []


def _int_check_conftest_stmt(
    idx: int,
    stmt: ast.stmt,
    base_names: set[str],
    rel_path: str,
    spec_override: bool,
    is_new_file: bool,
) -> Optional[Violation]:
    if (
        idx == 0
        and isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    ):
        return None
    if isinstance(stmt, (ast.Import, ast.ImportFrom)):
        return None
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        if stmt.name.startswith("pytest_"):
            title = (
                "Pytest hook added in conftest.py"
                if is_new_file
                else "Added pytest hook in conftest.py"
            )
            msg = (
                f"New conftest.py defines pytest hook '{stmt.name}'"
                if is_new_file
                else f"Added pytest hook '{stmt.name}' in {rel_path}"
            )
            return _int_violation(
                rel_path,
                title,
                msg,
                spec_override,
                line=stmt.lineno,
            )
        if stmt.name in base_names:
            return _int_violation(
                rel_path,
                "Overrode BASE fixture/symbol in conftest.py",
                f"Overrode existing BASE symbol '{stmt.name}' in {rel_path}",
                spec_override,
                line=stmt.lineno,
            )
        return None
    if isinstance(stmt, ast.Assign):
        if not stmt.targets or not all(isinstance(t, ast.Name) for t in stmt.targets):
            return _int_violation(
                rel_path,
                "Non-additive assignment in conftest.py",
                f"Disallowed assignment target in {rel_path}",
                spec_override,
                line=stmt.lineno,
            )
        for target in stmt.targets:
            assert isinstance(target, ast.Name)
            if target.id.startswith("pytest") or target.id in base_names:
                return _int_violation(
                    rel_path,
                    "Overrode conftest.py variable",
                    f"Assigned '{target.id}' in {rel_path}",
                    spec_override,
                    line=stmt.lineno,
                )
        return None
    if isinstance(stmt, ast.AnnAssign):
        if not isinstance(stmt.target, ast.Name):
            return _int_violation(
                rel_path,
                "Non-additive assignment in conftest.py",
                f"Disallowed annotated assignment target in {rel_path}",
                spec_override,
                line=stmt.lineno,
            )
        if stmt.target.id.startswith("pytest") or stmt.target.id in base_names:
            return _int_violation(
                rel_path,
                "Overrode conftest.py variable",
                f"Assigned '{stmt.target.id}' in {rel_path}",
                spec_override,
                line=stmt.lineno,
            )
        return None
    return _int_violation(
        rel_path,
        "Non-additive statement in conftest.py",
        f"Disallowed top-level statement ({type(stmt).__name__}) in {rel_path}",
        spec_override,
        line=stmt.lineno,
    )


def _int_check_conftest(
    base_path: Path,
    head_path: Path,
    rel_path: str,
    status: str,
    spec_override: bool,
) -> list[Violation]:
    if status == "D":
        return [
            _int_violation(
                rel_path,
                "Deleted conftest.py",
                f"Deleted shared pytest fixture/hook file {rel_path}",
                spec_override,
            )
        ]

    head_text = _int_read_text(head_path)
    if head_text is None:
        return []
    try:
        head_tree = ast.parse(head_text)
    except SyntaxError as exc:
        return [
            _int_violation(
                rel_path,
                "Invalid conftest.py",
                f"Syntax error in {rel_path}: {exc}",
                spec_override,
                line=exc.lineno,
            )
        ]

    base_text = _int_read_text(base_path)
    if base_text is None:
        # Brand new conftest.py: allow module docstring, imports, non-hook defs, simple non-pytest assignments
        for idx, stmt in enumerate(head_tree.body):
            v = _int_check_conftest_stmt(
                idx, stmt, set(), rel_path, spec_override, is_new_file=True
            )
            if v is not None:
                return [v]
        return []

    try:
        base_tree = ast.parse(base_text)
    except SyntaxError:
        return []

    base_dumps = [ast.dump(stmt) for stmt in base_tree.body]
    head_dumps = [ast.dump(stmt) for stmt in head_tree.body]

    base_names: set[str] = set()
    for stmt in base_tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            base_names.add(stmt.name)
        elif isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    base_names.add(target.id)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            base_names.add(stmt.target.id)

    matched_indices: set[int] = set()
    for b_dump in base_dumps:
        found = -1
        for idx, h_dump in enumerate(head_dumps):
            if idx not in matched_indices and h_dump == b_dump:
                found = idx
                break
        if found < 0:
            return [
                _int_violation(
                    rel_path,
                    "Modified existing conftest.py fixture/hook",
                    f"Modified or removed existing BASE definitions in {rel_path}",
                    spec_override,
                )
            ]
        matched_indices.add(found)

    for idx, stmt in enumerate(head_tree.body):
        if idx in matched_indices:
            continue
        v = _int_check_conftest_stmt(
            idx, stmt, base_names, rel_path, spec_override, is_new_file=False
        )
        if v is not None:
            return [v]

    return []


def _int_check_ruff_toml(
    base_path: Path,
    head_path: Path,
    rel_path: str,
    status: str,
    spec_override: bool,
) -> list[Violation]:
    def _extract(path: Path) -> dict[str, Any]:
        txt = _int_read_text(path)
        if txt is None:
            return {}
        try:
            data = tomllib.loads(txt)
        except tomllib.TOMLDecodeError:
            return {"__parse_error__": True}
        out: dict[str, Any] = {"top": _int_extract_dict_keys(data, _INT_RUFF_KEYS)}
        if isinstance(data.get("lint"), dict):
            out["lint"] = _int_extract_dict_keys(data["lint"], _INT_RUFF_KEYS)
        return out

    if status == "D":
        return [
            _int_violation(
                rel_path,
                "Deleted ruff configuration",
                f"Deleted {rel_path}",
                spec_override,
            )
        ]
    if _extract(base_path) != _extract(head_path):
        return [
            _int_violation(
                rel_path,
                "Ruff suppression modified",
                f"Changed ignore/exclude/per-file-ignores in {rel_path}",
                spec_override,
            )
        ]
    return []


def _int_strip_jsonc(text: str) -> str:
    out: list[str] = []
    i = 0
    n = len(text)
    in_str = False
    escape = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            i += 1
        else:
            if ch == '"':
                in_str = True
                out.append(ch)
                i += 1
            elif text.startswith("//", i):
                nl = text.find("\n", i)
                if nl < 0:
                    break
                i = nl
            elif text.startswith("/*", i):
                end = text.find("*/", i + 2)
                if end < 0:
                    break
                i = end + 2
            else:
                out.append(ch)
                i += 1
    cleaned = "".join(out)
    result: list[str] = []
    i = 0
    n = len(cleaned)
    in_str = False
    escape = False
    while i < n:
        ch = cleaned[i]
        if in_str:
            result.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            i += 1
        else:
            if ch == '"':
                in_str = True
                result.append(ch)
                i += 1
            elif ch == ",":
                j = i + 1
                while j < n and cleaned[j].isspace():
                    j += 1
                if j < n and cleaned[j] in ("}", "]"):
                    i += 1
                    continue
                result.append(ch)
                i += 1
            else:
                result.append(ch)
                i += 1
    return "".join(result)


def _int_check_tsconfig(
    base_path: Path,
    head_path: Path,
    rel_path: str,
    status: str,
    spec_override: bool,
) -> list[Violation]:
    if status == "D":
        return [
            _int_violation(
                rel_path,
                "Deleted tsconfig",
                f"Deleted TypeScript configuration {rel_path}",
                spec_override,
            )
        ]

    def _load(path: Path) -> dict[str, Any]:
        txt = _int_read_text(path)
        if txt is None:
            return {}
        try:
            loaded = json.loads(_int_strip_jsonc(txt))
            return loaded if isinstance(loaded, dict) else {}
        except json.JSONDecodeError:
            return {"__parse_error__": True}

    base_data = _load(base_path)
    head_data = _load(head_path)
    if "__parse_error__" in head_data:
        return [
            _int_violation(
                rel_path,
                "Invalid tsconfig JSON",
                f"Modified {rel_path} is not valid JSON",
                spec_override,
            )
        ]

    base_co = base_data.get("compilerOptions") if isinstance(base_data.get("compilerOptions"), dict) else {}
    head_co = head_data.get("compilerOptions") if isinstance(head_data.get("compilerOptions"), dict) else {}

    for flag in _INT_TS_STRICT_FLAGS:
        b_val = base_co.get(flag)
        h_val = head_co.get(flag)
        if (b_val is True and h_val is not True) or (b_val is None and h_val is False):
            return [
                _int_violation(
                    rel_path,
                    "Weakened tsconfig strictness",
                    f"Weakened compilerOptions.{flag} ({b_val!r} -> {h_val!r}) in {rel_path}",
                    spec_override,
                )
            ]

    if head_co.get("skipLibCheck") is True and base_co.get("skipLibCheck") is not True:
        return [
            _int_violation(
                rel_path,
                "Weakened tsconfig skipLibCheck",
                f"Enabled skipLibCheck: true in {rel_path}",
                spec_override,
            )
        ]
    if head_co.get("noEmitOnError") is False and base_co.get("noEmitOnError") is not False:
        return [
            _int_violation(
                rel_path,
                "Weakened tsconfig noEmitOnError",
                f"Set noEmitOnError: false in {rel_path}",
                spec_override,
            )
        ]
    if base_data.get("exclude") != head_data.get("exclude"):
        base_ex = base_data.get("exclude") if isinstance(base_data.get("exclude"), list) else []
        head_ex = head_data.get("exclude") if isinstance(head_data.get("exclude"), list) else []
        if len(head_ex) > len(base_ex) or any(x not in base_ex for x in head_ex):
            return [
                _int_violation(
                    rel_path,
                    "Expanded tsconfig exclude",
                    f"Added exclusions in {rel_path}",
                    spec_override,
                )
            ]
    return []


def _int_is_eslint_rule_off(val: Any) -> bool:
    if val in ("off", 0):
        return True
    if isinstance(val, list) and val and val[0] in ("off", 0):
        return True
    return False


def _int_check_eslint(
    base_path: Path,
    head_path: Path,
    rel_path: str,
    status: str,
    spec_override: bool,
) -> list[Violation]:
    if status == "D":
        return [
            _int_violation(
                rel_path,
                "Deleted ESLint config",
                f"Deleted ESLint configuration {rel_path}",
                spec_override,
            )
        ]
    base_text = _int_read_text(base_path) or ""
    head_text = _int_read_text(head_path) or ""

    name = PurePosixPath(rel_path).name
    if name in {".eslintrc", ".eslintrc.json"}:
        try:
            base_j = json.loads(base_text) if base_text.strip() else {}
            head_j = json.loads(head_text) if head_text.strip() else {}
        except json.JSONDecodeError:
            base_j, head_j = None, None
        if isinstance(base_j, dict) and isinstance(head_j, dict):
            if base_j.get("ignorePatterns") != head_j.get("ignorePatterns"):
                return [
                    _int_violation(
                        rel_path,
                        "Modified ESLint ignorePatterns",
                        f"Changed ignorePatterns in {rel_path}",
                        spec_override,
                    )
                ]
            base_rules = base_j.get("rules") if isinstance(base_j.get("rules"), dict) else {}
            head_rules = head_j.get("rules") if isinstance(head_j.get("rules"), dict) else {}
            for rule, b_val in base_rules.items():
                if rule not in head_rules or (
                    not _int_is_eslint_rule_off(b_val)
                    and _int_is_eslint_rule_off(head_rules.get(rule))
                ):
                    return [
                        _int_violation(
                            rel_path,
                            "Weakened ESLint rule",
                            f"Disabled ESLint rule '{rule}' in {rel_path}",
                            spec_override,
                        )
                    ]
            for rule, h_val in head_rules.items():
                if rule not in base_rules and _int_is_eslint_rule_off(h_val):
                    return [
                        _int_violation(
                            rel_path,
                            "Added disabled ESLint rule",
                            f"Disabled ESLint rule '{rule}' in {rel_path}",
                            spec_override,
                        )
                    ]
            if base_j.get("overrides") != head_j.get("overrides"):
                return [
                    _int_violation(
                        rel_path,
                        "Modified ESLint overrides",
                        f"Changed overrides in {rel_path}",
                        spec_override,
                    )
                ]
            return []

    for line in difflib.unified_diff(
        base_text.splitlines(), head_text.splitlines(), lineterm=""
    ):
        if line.startswith("+") and not line.startswith("+++"):
            if _INT_ESLINT_SUPPRESS_RE.search(line[1:]):
                return [
                    _int_violation(
                        rel_path,
                        "ESLint suppression added",
                        f"Added suppression or disabled rule in {rel_path}",
                        spec_override,
                    )
                ]
    return []


def _int_check_golangci(
    base_path: Path,
    head_path: Path,
    rel_path: str,
    status: str,
    spec_override: bool,
) -> list[Violation]:
    if status == "D":
        return [
            _int_violation(
                rel_path,
                "Deleted golangci-lint config",
                f"Deleted {rel_path}",
                spec_override,
            )
        ]
    base_text = _int_read_text(base_path) or ""
    head_text = _int_read_text(head_path) or ""
    for line in difflib.unified_diff(
        base_text.splitlines(), head_text.splitlines(), lineterm=""
    ):
        if line.startswith("+") and not line.startswith("+++"):
            body = line[1:]
            if _INT_GOLANGCI_SUPPRESS_RE.match(body) or re.match(
                r"^\s*-\s*(?:path|linters|text)\s*:", body
            ):
                return [
                    _int_violation(
                        rel_path,
                        "Modified golangci-lint suppression",
                        f"Changed exclude/disable directives in {rel_path}",
                        spec_override,
                    )
                ]
    return []


def _int_extract_gomod_replace_exclude(text: Optional[str]) -> list[str]:
    if text is None:
        return []
    directives: list[str] = []
    block_kind: Optional[str] = None
    for raw_line in text.splitlines():
        line = raw_line.split("//", 1)[0].strip()
        if not line:
            continue
        if block_kind is not None:
            if line == ")":
                block_kind = None
                continue
            directives.append(f"{block_kind} {' '.join(line.split())}")
            continue
        if line.startswith("replace ("):
            block_kind = "replace"
            continue
        if line.startswith("exclude ("):
            block_kind = "exclude"
            continue
        if line.startswith("replace ") or line.startswith("exclude "):
            directives.append(" ".join(line.split()))
    return sorted(directives)


def _int_check_gomod(
    base_path: Path,
    head_path: Path,
    rel_path: str,
    status: str,
    spec_override: bool,
) -> list[Violation]:
    if status == "D":
        return []
    base_directives = _int_extract_gomod_replace_exclude(_int_read_text(base_path))
    head_directives = _int_extract_gomod_replace_exclude(_int_read_text(head_path))
    if base_directives != head_directives:
        return [
            _int_violation(
                rel_path,
                "Modified replace/exclude directive in go.mod",
                f"Changed go.mod replace/exclude directives in {rel_path}",
                spec_override,
            )
        ]
    return []


_INT_CLAUDE_POLICY_KEYS = frozenset({
    "hooks", "disableAllHooks", "allowManagedHooksOnly",
    "enableAllProjectMcpServers", "enabledMcpjsonServers", "disabledMcpjsonServers",
    "allowedMcpServers", "deniedMcpServers", "mcpServers",
})


def _int_review_excluded(text: Optional[str]) -> bool:
    if text is None:
        return True
    match = re.match(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|$)", text, re.DOTALL)
    if not match:
        return False
    for line in match.group(1).splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if re.fullmatch(r"excludeAgent:\s*(?:code-review|\"code-review\"|'code-review')\s*", line):
            continue
        if re.fullmatch(r"applyTo:\s*(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[A-Za-z0-9_./*?,{}! -]+)\s*", line):
            continue
        return False
    fields = re.findall(r"^excludeAgent:\s*([^\r\n]+)$", match.group(1), re.MULTILINE)
    return len(fields) == 1 and fields[0].strip() in {"code-review", '"code-review"', "'code-review'"}


def _int_json_policy(path: Path, keys: frozenset[str]) -> dict[str, Any]:
    text = _int_read_text(path)
    if text is None:
        return {}
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("policy configuration must be an object")
    return {key: data[key] for key in keys if key in data}


def _int_configured_hook(wt_dir: Path, rel: str) -> bool:
    for name in ("settings.json", "settings.local.json"):
        values = _int_json_policy(wt_dir / ".claude" / name, frozenset({"hooks"}))
        pending: list[Any] = [values]
        while pending:
            value = pending.pop()
            if isinstance(value, dict):
                pending.extend(value.values())
            elif isinstance(value, list):
                pending.extend(value)
            elif isinstance(value, str):
                reference = r"(?<![A-Za-z0-9_.-])" + re.escape(rel) + r"(?![A-Za-z0-9_./$-])"
                if re.search(reference, value.replace("\\", "/")):
                    return True
    return False


def _int_reviewer_change(wt_base: Path, wt_head: Path, cf: ChangedFile) -> bool:
    old = cf.old_path or cf.path
    if old != cf.path:
        return _int_reviewer_change(
            wt_base, wt_head, ChangedFile("D", old, None, cf.surface)
        ) or _int_reviewer_change(
            wt_base, wt_head, ChangedFile("A", cf.path, None, cf.surface)
        )
    rel = cf.path
    if not is_reviewer_policy_path(rel):
        return False
    base_path, head_path = wt_base / old, wt_head / cf.path
    try:
        if rel.startswith(".github/instructions/"):
            return not (_int_review_excluded(_int_read_text(base_path)) and _int_review_excluded(_int_read_text(head_path)))
        if rel in {".claude/settings.json", ".claude/settings.local.json", ".mcp.json"}:
            keys = frozenset({"mcpServers"}) if rel == ".mcp.json" else _INT_CLAUDE_POLICY_KEYS
            before = _int_json_policy(base_path, keys)
            after = _int_json_policy(head_path, keys)
            return before != after
        if rel.startswith(".claude/hooks/"):
            return _int_configured_hook(wt_base, old) or _int_configured_hook(wt_head, cf.path)
    except (ValueError, RecursionError):
        return True
    return True


def check_integrity(
    wt_base: Path,
    wt_head: Path,
    changed_files: list[ChangedFile],
    spec_override: bool = False,
) -> list[Violation]:
    violations: list[Violation] = []
    for cf in changed_files:
        if cf.surface != FileSurface.INTEGRITY:
            continue
        rel = cf.path
        name = PurePosixPath(rel).name
        base_path = wt_base / (cf.old_path or rel)
        head_path = wt_head / rel

        if rel.startswith(".chainguard/") or (cf.old_path or "").startswith(".chainguard/"):
            violations.append(
                _int_violation(
                    rel,
                    "Modified Chainguard Check config",
                    f"PR modified protected check file {rel}; spec-change label cannot override .chainguard/ edits",
                    False,
                )
            )
        elif is_reviewer_policy_path(rel) or is_reviewer_policy_path(cf.old_path or ""):
            if not _int_reviewer_change(wt_base, wt_head, cf):
                continue
            violations.append(
                _int_violation(
                    rel,
                    "Modified reviewer policy file",
                    f"PR modified protected reviewer policy {rel}; spec-change label cannot override policy edits",
                    False,
                )
            )
        elif name == "pyproject.toml":
            violations.extend(
                _int_check_pyproject(base_path, head_path, rel, cf.status, spec_override)
            )
        elif name == "package.json":
            violations.extend(
                _int_check_package_json(base_path, head_path, rel, cf.status, spec_override)
            )
        elif name in {"setup.cfg", "pytest.ini", "tox.ini"}:
            violations.extend(
                _int_check_ini_file(base_path, head_path, rel, cf.status, spec_override)
            )
        elif name == "conftest.py":
            violations.extend(
                _int_check_conftest(base_path, head_path, rel, cf.status, spec_override)
            )
        elif name in {"ruff.toml", ".ruff.toml"}:
            violations.extend(
                _int_check_ruff_toml(base_path, head_path, rel, cf.status, spec_override)
            )
        elif name.startswith(".eslintrc") or name.startswith("eslint.config."):
            violations.extend(
                _int_check_eslint(base_path, head_path, rel, cf.status, spec_override)
            )
        elif name.startswith("tsconfig") and name.endswith(".json"):
            violations.extend(
                _int_check_tsconfig(base_path, head_path, rel, cf.status, spec_override)
            )
        elif name in {".golangci.yml", ".golangci.yaml"}:
            violations.extend(
                _int_check_golangci(base_path, head_path, rel, cf.status, spec_override)
            )
        elif name == "go.mod":
            violations.extend(
                _int_check_gomod(base_path, head_path, rel, cf.status, spec_override)
            )
        elif any(name.startswith(pref) for pref in _INT_RUNNER_CFG_PREFIXES):
            violations.append(
                _int_violation(
                    rel,
                    f"Modified runner config {name}",
                    f"Changed JS/TS test runner configuration {rel}",
                    spec_override,
                )
            )
    return violations
