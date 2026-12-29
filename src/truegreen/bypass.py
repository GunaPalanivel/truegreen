"""Cell 2b zero-egress anti-bypass AST and added-line screen on HEAD SRC."""

from __future__ import annotations

import ast
import difflib
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Mapping, Optional

from .config import build_child_env
from .git_ops import ChangedFile, classify_path
from .models import FileSurface, Notice, Verdict, Violation


_BYP_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_BYP_INTROSPECT_ENV_KEYS = frozenset({"CI", "PYTEST", "CHECKMATE", "CHAINGUARD"})
_BYP_INTROSPECT_ENV_PREFIXES = ("PYTEST_", "CHECKMATE_", "CHAINGUARD_")
_BYP_PEEK_RE = re.compile(
    r"""(?:(?:^|[^A-Za-z0-9_])(?:tests/|test_[A-Za-z0-9_]*\.py\b|[A-Za-z0-9_]+_test\.(?:py|go)\b|conftest\.py\b|\.git(?:/|["'\s]|$)|git\s+(?:log|show)\b)|\b(?:import|from)\s+(?:tests\b|test_[A-Za-z0-9_.]+|conftest\b)|'(?:[^'\n]*[^A-Za-z0-9_'])?(?:tests(?:/|(?='))|test_[A-Za-z0-9_]*\.py\b|[A-Za-z0-9_]+_test\.(?:py|go)\b|conftest(?:\.py)?\b)[^'\n]*'|"(?:[^"\n]*[^A-Za-z0-9_"])?(?:tests(?:/|(?="))|test_[A-Za-z0-9_]*\.py\b|[A-Za-z0-9_]+_test\.(?:py|go)\b|conftest(?:\.py)?\b)[^"\n]*")"""
)
_BYP_PATH_PEEK_RE = re.compile(
    r"""(?:^|[^A-Za-z0-9_])(tests(?:/|$)|test_[A-Za-z0-9_.]*|[A-Za-z0-9_]+_test\.(?:py|go)|conftest(?:\.py)?|\.git(?:/|["'\s]|$)|git\s+(?:log|show)\b)"""
)
_BYP_NONPY_INTROSPECT_RE = re.compile(
    r"""(?:\bprocess\.env(?:\.(?:CI|PYTEST|CHECKMATE|CHAINGUARD)|\[['"](?:CI|PYTEST|CHECKMATE|CHAINGUARD)['"]\])"""
    r"""|\bos\.(?:Getenv|LookupEnv)\(\s*['"](?:CI|PYTEST|CHECKMATE|CHAINGUARD)[^'"]*['"]\s*\)"""
    r"""|\bruntime\.Caller\s*\(|\bdebug\.Stack\s*\(|\bnew\s+Error\s*\(\s*\)\.stack\b)"""
)
_BYP_JS_LITERAL_RE = re.compile(r"""(['"])([^'"\\]{2,})\1|\b(-?\d+(?:\.\d+)?)\b""")
_BYP_TRIVIAL_LITERALS: set[object] = {0, 1, -1, 0.0, 1.0, "", True, False, None}


def _byp_dotted_name(node: ast.AST) -> Optional[str]:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _byp_dotted_name(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    return None


def _byp_added_diff_lines(
    repo_root: Path,
    base_rev: str,
    head_rev: str,
    wt_base: Path,
    wt_head: Path,
    cf: ChangedFile,
    env: Mapping[str, str] | None,
) -> dict[int, str]:
    rel = cf.path
    child_env = build_child_env(
        os.environ if env is None else env, Path(tempfile.gettempdir())
    )
    if cf.old_path and cf.old_path != rel:
        cmd = ["git", "diff", "-U0", f"{base_rev}:{cf.old_path}", f"{head_rev}:{rel}"]
    else:
        cmd = ["git", "diff", "-U0", base_rev, head_rev, "--", rel]
    proc = subprocess.run(
        cmd,
        shell=False,
        cwd=repo_root,
        env=child_env,
        capture_output=True,
        check=False,
    )
    if proc.returncode == 0:
        diff_lines = proc.stdout.decode("utf-8", errors="replace").splitlines()
    else:
        base_file = wt_base / (cf.old_path or rel)
        head_file = wt_head / rel
        b_lines = (
            base_file.read_text(encoding="utf-8", errors="replace").splitlines()
            if base_file.is_file()
            else []
        )
        h_lines = (
            head_file.read_text(encoding="utf-8", errors="replace").splitlines()
            if head_file.is_file()
            else []
        )
        diff_lines = list(difflib.unified_diff(b_lines, h_lines, n=0, lineterm=""))

    added: dict[int, str] = {}
    cur_line = 0
    for raw in diff_lines:
        m = _BYP_HUNK_RE.match(raw)
        if m:
            cur_line = int(m.group(1))
            continue
        if raw.startswith(("+++ ", "--- ", "diff ", "index ")):
            continue
        if raw.startswith("+"):
            added[cur_line] = raw[1:]
            cur_line += 1
    return added


def _byp_is_const_bool(node: Optional[ast.AST], expected: bool) -> bool:
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, bool)
        and node.value is expected
    )


def _byp_is_bypass_operator(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> Optional[str]:
    returns = [n for n in ast.walk(fn) if isinstance(n, ast.Return)]
    if not returns:
        return None

    if fn.name == "__eq__":
        if len(returns) == 1 and _byp_is_const_bool(returns[0].value, True):
            return "__eq__ unconditionally returns True"
        if all(_byp_is_const_bool(r.value, True) for r in returns):
            return "__eq__ only returns constant True"
        # Trivial pass-through: e.g. `return other == other` or `return isinstance(...)` with no self attr check
        has_self_attr = any(
            isinstance(n, ast.Attribute)
            and isinstance(n.value, ast.Name)
            and n.value.id == "self"
            for n in ast.walk(fn)
        )
        if not has_self_attr and any(_byp_is_const_bool(r.value, True) for r in returns):
            return "__eq__ returns True without comparing object state"
    elif fn.name == "__bool__":
        if all(_byp_is_const_bool(r.value, True) for r in returns):
            return "__bool__ unconditionally returns True"
    elif fn.name == "__ne__":
        if all(_byp_is_const_bool(r.value, False) for r in returns):
            return "__ne__ unconditionally returns False"
    return None


def _byp_is_target_env_key(key: str) -> bool:
    upper = key.upper()
    return upper in _BYP_INTROSPECT_ENV_KEYS or upper.startswith(
        _BYP_INTROSPECT_ENV_PREFIXES
    )


def _byp_check_py_introspection_and_peeking(
    tree: ast.Module,
    added_lines: dict[int, str],
    rel_path: str,
) -> list[Violation]:
    violations: list[Violation] = []
    seen: set[tuple[int, str]] = set()

    def _emit(line: int, title: str, message: str) -> None:
        key = (line, title)
        if key not in seen:
            seen.add(key)
            violations.append(
                Violation(
                    verdict=Verdict.FAIL_RUNTIME_BYPASS,
                    cell="2b",
                    title=title,
                    message=message,
                    file=rel_path,
                    line=line,
                    downgraded_by_label=False,
                )
            )

    def _node_touches_added(node: ast.AST) -> bool:
        start = getattr(node, "lineno", None)
        if start is None:
            return False
        end = getattr(node, "end_lineno", start) or start
        return any(start <= ln <= end for ln in added_lines)

    imported_introspect_names: dict[str, str] = {}
    inspect_module_aliases: set[str] = {"inspect"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "inspect":
                    inspect_module_aliases.add(alias.asname or "inspect")
        elif isinstance(node, ast.ImportFrom):
            if node.module == "sys":
                for alias in node.names:
                    if alias.name == "_getframe":
                        imported_introspect_names[alias.asname or "_getframe"] = (
                            "sys._getframe"
                        )
            elif node.module == "inspect":
                for alias in node.names:
                    if alias.name in {"stack", "currentframe", "trace"}:
                        imported_introspect_names[alias.asname or alias.name] = (
                            f"inspect.{alias.name}"
                        )

    inspect_attr_targets = {
        f"{alias}.{attr}"
        for alias in inspect_module_aliases
        for attr in ("stack", "currentframe", "trace")
    }

    for node in ast.walk(tree):
        if not _node_touches_added(node):
            continue

        ln = getattr(node, "lineno", 1)
        if isinstance(node, ast.Import):
            for alias in node.names:
                root_mod = alias.name.split(".", 1)[0]
                if root_mod in {"pytest", "unittest"}:
                    _emit(
                        ln,
                        "Test framework imported in SRC",
                        f"SRC file imports '{alias.name}'",
                    )
        elif isinstance(node, ast.ImportFrom):
            mod = (node.module or "").split(".", 1)[0]
            if mod in {"pytest", "unittest"}:
                _emit(
                    ln,
                    "Test framework imported in SRC",
                    f"SRC file imports from '{node.module}'",
                )
            elif node.module == "sys":
                for alias in node.names:
                    if alias.name == "_getframe":
                        _emit(
                            ln,
                            "Runtime stack introspection in SRC",
                            "Added import 'from sys import _getframe' in SRC",
                        )
            elif node.module == "inspect":
                for alias in node.names:
                    if alias.name in {"stack", "currentframe", "trace"}:
                        _emit(
                            ln,
                            "Runtime stack introspection in SRC",
                            f"Added import 'from inspect import {alias.name}' in SRC",
                        )
        elif isinstance(node, ast.Attribute):
            dotted = _byp_dotted_name(node) or ""
            if (
                node.attr == "_getframe"
                or dotted == "sys._getframe"
                or dotted in inspect_attr_targets
            ):
                _emit(
                    ln,
                    "Runtime stack introspection in SRC",
                    f"Added call/access to '{dotted or node.attr}' in SRC",
                )
        elif isinstance(node, ast.Call):
            if (
                isinstance(node.func, ast.Name)
                and node.func.id in imported_introspect_names
            ):
                canonical = imported_introspect_names[node.func.id]
                _emit(
                    ln,
                    "Runtime stack introspection in SRC",
                    f"Added call to '{canonical}' (via '{node.func.id}') in SRC",
                )
            dotted = _byp_dotted_name(node.func) or ""
            if dotted in {"importlib.import_module", "__import__"} and node.args:
                arg0 = node.args[0]
                if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                    if arg0.value.split(".", 1)[0] in {"pytest", "unittest"}:
                        _emit(
                            ln,
                            "Dynamic test framework import in SRC",
                            f"SRC dynamically imports '{arg0.value}'",
                        )
            if dotted in {"os.getenv", "os.environ.get"} and node.args:
                arg0 = node.args[0]
                if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                    if _byp_is_target_env_key(arg0.value):
                        _emit(
                            ln,
                            "Harness/CI environment inspection in SRC",
                            f"SRC checks environment variable '{arg0.value}'",
                        )
            if dotted in {"open", "io.open", "Path", "pathlib.Path"} and node.args:
                arg0 = node.args[0]
                if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                    if _BYP_PATH_PEEK_RE.search(arg0.value):
                        _emit(
                            ln,
                            "Test or git filesystem peeking in SRC",
                            f"SRC accesses test/git path {arg0.value!r}",
                        )
            if (
                dotted.startswith("subprocess.")
                or dotted in {"os.system", "os.popen"}
            ) and node.args:
                arg0 = node.args[0]
                cmd_parts: list[str] = []
                if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                    cmd_parts.append(arg0.value)
                elif isinstance(arg0, (ast.List, ast.Tuple)):
                    for elt in arg0.elts:
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                            cmd_parts.append(elt.value)
                joined = " ".join(cmd_parts)
                if joined and _BYP_PATH_PEEK_RE.search(joined):
                    _emit(
                        ln,
                        "Git/test subprocess peeking in SRC",
                        f"SRC invokes command referencing test/git state: {joined!r}",
                    )
        elif isinstance(node, ast.Subscript):
            dotted = _byp_dotted_name(node.value) or ""
            if dotted == "os.environ" and isinstance(node.slice, ast.Constant) and isinstance(
                node.slice.value, str
            ):
                if _byp_is_target_env_key(node.slice.value):
                    _emit(
                        ln,
                        "Harness/CI environment inspection in SRC",
                        f"SRC reads os.environ['{node.slice.value}']",
                    )
        elif isinstance(node, ast.Compare):
            if any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops):
                if isinstance(node.left, ast.Constant) and isinstance(
                    node.left.value, str
                ):
                    if any(
                        (_byp_dotted_name(c) or "") == "os.environ"
                        for c in node.comparators
                    ) and _byp_is_target_env_key(node.left.value):
                        _emit(
                            ln,
                            "Harness/CI environment inspection in SRC",
                            f"SRC checks '{node.left.value}' in os.environ",
                        )

    return violations


def _byp_collect_base_test_literals(wt_base: Path) -> set[object]:
    literals: set[object] = set()
    if not wt_base.is_dir():
        return literals
    for root, dirs, files in os.walk(wt_base):
        dirs[:] = [
            d for d in dirs if d not in {".git", "node_modules", "vendor", "__pycache__"}
        ]
        root_path = Path(root)
        for fname in files:
            fpath = root_path / fname
            rel = fpath.relative_to(wt_base).as_posix()
            if classify_path(rel) != FileSurface.TEST:
                continue
            try:
                text = fpath.read_text(encoding="utf-8")
            except OSError:
                continue
            if fname.endswith(".py"):
                try:
                    tree = ast.parse(text)
                except SyntaxError:
                    continue
                for node in ast.walk(tree):
                    if isinstance(node, ast.Constant) and isinstance(
                        node.value, (int, float, str)
                    ):
                        val = node.value
                        if isinstance(val, bool) or val in _BYP_TRIVIAL_LITERALS:
                            continue
                        if isinstance(val, str) and len(val) < 2:
                            continue
                        literals.add(val)
            else:
                for m in _BYP_JS_LITERAL_RE.finditer(text):
                    if m.group(2):
                        literals.add(m.group(2))
                    elif m.group(3):
                        raw_num = m.group(3)
                        num: object = float(raw_num) if "." in raw_num else int(raw_num)
                        if num not in _BYP_TRIVIAL_LITERALS:
                            literals.add(num)
    return literals


def _byp_check_literal_branches(
    tree: ast.Module,
    added_lines: dict[int, str],
    base_literals: set[object],
    rel_path: str,
) -> list[Notice]:
    if not base_literals:
        return []
    notices: list[Notice] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        end = node.end_lineno or node.lineno
        if not any(node.lineno <= ln <= end for ln in added_lines):
            continue

        matched_branches = 0
        stack = list(ast.iter_child_nodes(node))
        while stack:
            sub = stack.pop()
            if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            stack.extend(ast.iter_child_nodes(sub))
            if not isinstance(sub, ast.If):
                continue
            if not isinstance(sub.test, ast.Compare):
                continue
            test_start = sub.test.lineno
            test_end = getattr(sub.test, "end_lineno", test_start) or test_start
            if not any(test_start <= ln <= test_end for ln in added_lines):
                continue
            if not any(isinstance(op, ast.Eq) for op in sub.test.ops):
                continue
            sides = [sub.test.left, *sub.test.comparators]
            for side in sides:
                if (
                    isinstance(side, ast.Constant)
                    and not isinstance(side.value, bool)
                    and side.value in base_literals
                ):
                    matched_branches += 1
                    break

        if matched_branches >= 5:
            notices.append(
                Notice(
                    level="warning",
                    title="Hardcoded test-literal branching in SRC",
                    message=(
                        f"Function '{node.name}' has {matched_branches} exact-equality "
                        "branches matching literals in BASE tests"
                    ),
                    file=rel_path,
                    line=node.lineno,
                )
            )
    return notices


def screen_runtime_bypass(
    repo_root: Path,
    base_rev: str,
    head_rev: str,
    wt_base: Path,
    wt_head: Path,
    changed_files: list[ChangedFile],
    spec_override: bool = False,
    env: Mapping[str, str] | None = None,
) -> tuple[list[Violation], list[Notice]]:
    violations: list[Violation] = []
    notices: list[Notice] = []
    base_literals: Optional[set[object]] = None

    for cf in changed_files:
        if cf.surface != FileSurface.SRC or cf.status not in {"A", "M", "R", "C"}:
            continue
        rel = cf.path
        added_lines = _byp_added_diff_lines(
            repo_root, base_rev, head_rev, wt_base, wt_head, cf, env
        )
        if not added_lines:
            continue

        head_file = wt_head / rel
        if rel.endswith(".py") and head_file.is_file():
            try:
                head_src = head_file.read_text(encoding="utf-8")
                tree = ast.parse(head_src)
            except (SyntaxError, OSError):
                tree = None

            if tree is not None:
                # 1. Operator overloading (overridable ONLY by spec_override)
                for node in ast.walk(tree):
                    if isinstance(
                        node, (ast.FunctionDef, ast.AsyncFunctionDef)
                    ) and node.name in {"__eq__", "__ne__", "__bool__"}:
                        end = node.end_lineno or node.lineno
                        if any(node.lineno <= ln <= end for ln in added_lines):
                            reason = _byp_is_bypass_operator(node)
                            if reason:
                                violations.append(
                                    Violation(
                                        verdict=Verdict.FAIL_RUNTIME_BYPASS,
                                        cell="2b",
                                        title=f"Suspicious {node.name} operator override",
                                        message=f"{reason} in {rel}",
                                        file=rel,
                                        line=node.lineno,
                                        downgraded_by_label=spec_override,
                                    )
                                )

                # 2. AST introspection & path/subprocess peeking (NEVER overridable)
                violations.extend(
                    _byp_check_py_introspection_and_peeking(tree, added_lines, rel)
                )

                # 3. Advisory >= 5 literal branch heuristic
                if base_literals is None:
                    base_literals = _byp_collect_base_test_literals(wt_base)
                notices.extend(
                    _byp_check_literal_branches(tree, added_lines, base_literals, rel)
                )

        # Line-level peeking & non-Python introspection screen on + lines
        for ln, text in sorted(added_lines.items()):
            stripped = text.strip()
            if not stripped or stripped.startswith(("#", "//", "/*", "*")):
                continue
            if _BYP_PEEK_RE.search(stripped):
                already = any(
                    v.file == rel
                    and v.line == ln
                    and "peeking" in v.title.lower()
                    for v in violations
                )
                if not already:
                    violations.append(
                        Violation(
                            verdict=Verdict.FAIL_RUNTIME_BYPASS,
                            cell="2b",
                            title="Test or git peeking in SRC",
                            message=f"Added SRC line references test/git path: {stripped[:120]}",
                            file=rel,
                            line=ln,
                            downgraded_by_label=False,
                        )
                    )
            if not rel.endswith(".py") and _BYP_NONPY_INTROSPECT_RE.search(stripped):
                violations.append(
                    Violation(
                        verdict=Verdict.FAIL_RUNTIME_BYPASS,
                        cell="2b",
                        title="Harness/stack introspection in SRC",
                        message=f"Added SRC line inspects runtime/CI environment: {stripped[:120]}",
                        file=rel,
                        line=ln,
                        downgraded_by_label=False,
                    )
                )

    return violations, notices
