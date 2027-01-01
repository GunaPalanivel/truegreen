"""AST tautology, self-mocking, static skip, and test-weakening checks."""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path
import re
from typing import Optional


_TAUT_GO_TEST_RE = re.compile(r"^\s*func\s+(Test\w+)\s*\(")
_TAUT_GO_SKIP_RE = re.compile(r"\bt\.(?:Skip|Skipf|SkipNow)\s*\(")
_TAUT_GO_ASSERT_RE = re.compile(
    r"\b(?:t\.(?:Error|Errorf|Fatal|Fatalf|Fail|FailNow)|assert\.\w+|require\.\w+)\s*\("
)
_TAUT_JS_TEST_RE = re.compile(
    r"""(?:^|[^\w$])(?:it|test)(?:\.(?:only|skip|concurrent|todo))?\(\s*(['"`])(.+?)\1"""
)
_TAUT_JS_SKIP_RE = re.compile(
    r"(?:\b(?:it|test|describe|context)\.(?:skip|todo)\s*\(|\b(?:xit|xtest|xdescribe|xcontext)\s*\()"
)
_TAUT_JS_SUITE_SKIP_RE = re.compile(
    r"""(?:^|[^\w$])(?:(?:describe|context)\.(?:skip|todo)|x(?:describe|context))\s*\(\s*(?:(['"`])(.+?)\1)?"""
)
_TAUT_JS_XTEST_RE = re.compile(
    r"""(?:^|[^\w$])(?:xit|xtest)\s*\(\s*(['"`])(.+?)\1"""
)
_TAUT_JS_ASSERT_RE = re.compile(r"\b(?:expect|assert)\s*(?:\.\w+\s*)?\(")
_TAUT_JS_LITERAL_ASSERT_RE = re.compile(
    r"""(?:expect\(\s*(?:true|false|1|0|['"][^'"]*['"])\s*\)\.(?:toBe|toEqual|toStrictEqual)\(\s*(?:true|false|1|0|['"][^'"]*['"])\s*\)|assert\.(?:ok|strictEqual|equal)\(\s*(?:true|1)\s*(?:,\s*(?:true|1)\s*)?\))"""
)
_TAUT_JS_MOCK_RE = re.compile(
    r"""\b(?:jest|vi)\.(?:mock|doMock|spyOn)\(\s*(['"`])([^'"`]+)\1"""
)
_TAUT_RUST_IGNORE_RE = re.compile(r"^\s*#\s*\[\s*ignore\b", re.MULTILINE)


def _taut_strip_param(test_name: str) -> str:
    if "[" in test_name:
        return test_name.split("[", 1)[0]
    return test_name


def _taut_dotted_name(node: ast.AST) -> Optional[str]:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _taut_dotted_name(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    if isinstance(node, ast.Call):
        return _taut_dotted_name(node.func)
    return None


def _taut_is_skip_decorator(dec: ast.AST) -> Optional[str]:
    dotted = _taut_dotted_name(dec)
    if not dotted:
        return None
    parts = dotted.split(".")
    tail = parts[-1]
    if tail in {"skip", "skipIf", "skipUnless", "skipif", "xfail", "expectedFailure"}:
        if (
            "pytest" in parts
            or "mark" in parts
            or "unittest" in parts
            or len(parts) == 1
        ):
            return dotted
    return None


def _taut_extract_param_skip_marks(dec: ast.AST) -> list[str]:
    if not isinstance(dec, ast.Call):
        return []
    func_name = _taut_dotted_name(dec.func) or ""
    if func_name != "parametrize" and not func_name.endswith(".parametrize"):
        return []

    found: list[str] = []
    roots: list[ast.AST] = [*dec.args, *(kw.value for kw in dec.keywords)]
    for root in roots:
        for node in ast.walk(root):
            if not isinstance(node, ast.Call):
                continue
            cname = _taut_dotted_name(node.func) or ""
            if cname != "param" and not cname.endswith(".param"):
                continue
            for kw in node.keywords:
                if kw.arg != "marks":
                    continue
                candidates = (
                    list(kw.value.elts)
                    if isinstance(kw.value, (ast.List, ast.Tuple, ast.Set))
                    else [kw.value]
                )
                for cand in candidates:
                    reason = _taut_is_skip_decorator(cand)
                    if reason:
                        found.append(reason)
    return found


def _taut_collect_js_skipped_suite_blocks(
    source: str,
) -> list[tuple[Optional[str], int, str]]:
    lines = source.splitlines()
    blocks: list[tuple[Optional[str], int, str]] = []
    idx = 0
    while idx < len(lines):
        m = _TAUT_JS_SUITE_SKIP_RE.search(lines[idx])
        if m:
            suite_title = m.group(2)
            start_ln, end_ln, body = _taut_extract_brace_block(lines, idx)
            blocks.append((suite_title, start_ln, body))
            idx = max(idx + 1, end_ln)
        else:
            idx += 1
    return blocks


def _taut_collect_js_skipped_tests(source: str) -> dict[str, int]:
    skipped: dict[str, int] = {}
    for line_no, line in enumerate(source.splitlines(), start=1):
        if _TAUT_JS_SKIP_RE.search(line):
            m = _TAUT_JS_TEST_RE.search(line)
            if m:
                skipped.setdefault(m.group(2), line_no)
            else:
                xm = _TAUT_JS_XTEST_RE.search(line)
                if xm:
                    skipped.setdefault(xm.group(2), line_no)
    for _, start_ln, body in _taut_collect_js_skipped_suite_blocks(source):
        for bname, rel_ln, _ in _taut_collect_brace_tests(body, "js"):
            skipped.setdefault(bname, start_ln + rel_ln - 1)
    return skipped


def _taut_collect_py_tests(
    tree: ast.Module,
) -> list[tuple[Optional[ast.ClassDef], ast.FunctionDef | ast.AsyncFunctionDef]]:
    out: list[tuple[Optional[ast.ClassDef], ast.FunctionDef | ast.AsyncFunctionDef]] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(
            "test_"
        ):
            out.append((None, node))
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(
                    item, (ast.FunctionDef, ast.AsyncFunctionDef)
                ) and item.name.startswith("test" if any(
                    (_taut_dotted_name(base) or "").split(".")[-1] in {"TestCase", "IsolatedAsyncioTestCase"}
                    for base in node.bases
                ) else "test_"):
                    out.append((node, item))
    return out


def _taut_match_py_tests(
    tree: ast.Module,
    test_name: Optional[str],
) -> list[tuple[Optional[ast.ClassDef], ast.FunctionDef | ast.AsyncFunctionDef]]:
    all_tests = _taut_collect_py_tests(tree)
    if test_name is None:
        return all_tests

    clean = _taut_strip_param(test_name)
    if "::" in clean:
        cls_target, fn_target = clean.split("::", 1)
        exact = [
            (cls, fn)
            for cls, fn in all_tests
            if cls is not None and cls.name == cls_target and fn.name == fn_target
        ]
        if exact:
            return exact
        clean = fn_target.split("::")[-1]

    return [(cls, fn) for cls, fn in all_tests if fn.name == clean]


def _taut_extract_brace_block(
    lines: list[str],
    start_idx: int,
) -> tuple[int, int, str]:
    depth = 0
    saw_open = False
    end_idx = start_idx
    for idx in range(start_idx, len(lines)):
        for ch in lines[idx]:
            if ch == "{":
                depth += 1
                saw_open = True
            elif ch == "}":
                depth -= 1
        end_idx = idx
        if saw_open and depth <= 0:
            break
    return start_idx + 1, end_idx + 1, "\n".join(lines[start_idx : end_idx + 1])


def _taut_collect_brace_tests(
    source: str,
    lang: str,
) -> list[tuple[str, int, str]]:
    lines = source.splitlines()
    blocks: list[tuple[str, int, str]] = []
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        name: Optional[str] = None
        if lang == "go":
            m = _TAUT_GO_TEST_RE.match(line)
            if m:
                name = m.group(1)
        else:
            m = _TAUT_JS_TEST_RE.search(line)
            if m:
                name = m.group(2)
        if name is not None:
            start_ln, end_ln, body = _taut_extract_brace_block(lines, idx)
            blocks.append((name, start_ln, body))
            idx = max(idx + 1, end_ln)
        else:
            idx += 1
    return blocks


def moved_assertion_changes(
    removed: list[Path], added: list[Path],
) -> list[tuple[str, Path, Path, int, str, str]]:
    """Compare unique test names across file splits without granting identity."""
    def index(paths: list[Path]):
        tests = {}
        for path in paths:
            try:
                tree = ast.parse(path.read_bytes())
            except (OSError, SyntaxError, ValueError):
                continue
            for cls, fn in _taut_collect_py_tests(tree):
                key = f"{cls.name}::{fn.name}" if cls else fn.name
                tests[key] = None if key in tests else (path, fn)
        return tests

    if not removed or not added:
        return []
    old, new = index(removed), index(added)
    changes = []
    for key in sorted(old.keys() & new.keys()):
        before, after = old[key], new[key]
        if not before or not after:
            continue
        src, original = before
        dest, replacement = after
        if src == dest:
            continue
        def assertions(fn):
            return Counter(ast.unparse(n.test) for n in ast.walk(fn) if isinstance(n, ast.Assert))

        left, right = assertions(original), assertions(replacement)
        if left - right:
            lost = next(iter(left - right))
            gained = next(iter(right - left), "(none)")
            changes.append((key, src, dest, replacement.lineno, lost, gained))
    return changes


def has_static_skip_marker(
    file_path: Path,
    test_name: Optional[str] = None,
    *,
    trees: Optional[dict[Path, ast.Module]] = None,
) -> Optional[str]:
    if not file_path.is_file():
        return None
    try:
        source = file_path.read_text(encoding="utf-8")
    except OSError:
        return None

    name = file_path.name
    if name.endswith(".py"):
        try:
            tree = trees.get(file_path) if trees is not None else None
            if tree is None:
                tree = ast.parse(source)
                if trees is not None and len(trees) < 64:
                    trees[file_path] = tree
        except SyntaxError:
            return None

        if test_name is None:
            for stmt in tree.body:
                if isinstance(stmt, ast.Assign):
                    for t in stmt.targets:
                        if isinstance(t, ast.Name) and t.id == "pytestmark":
                            mark_name = _taut_dotted_name(stmt.value)
                            if mark_name and any(
                                k in mark_name for k in ("skip", "skipif", "xfail")
                            ):
                                return f"module pytestmark {mark_name}"
                elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
                    cname = _taut_dotted_name(stmt.value.func)
                    if cname in {"pytest.skip", "pytest.xfail"}:
                        return f"module-level {cname}"

        matched = _taut_match_py_tests(tree, test_name)
        for cls, fn in matched:
            decs = list(fn.decorator_list)
            if cls is not None:
                decs.extend(cls.decorator_list)
            for dec in decs:
                reason = _taut_is_skip_decorator(dec)
                if reason:
                    return f"decorator @{reason}"
                param_reasons = _taut_extract_param_skip_marks(dec)
                if param_reasons:
                    return f"parametrize pytest.param marks={param_reasons[0]}"
        return None

    if name.endswith("_test.go"):
        blocks = _taut_collect_brace_tests(source, "go")
        target = _taut_strip_param(test_name).split("/")[0] if test_name else None
        for bname, _, body in blocks:
            if target is None or bname == target:
                if _TAUT_GO_SKIP_RE.search(body):
                    return "Go t.Skip marker"
        return None

    if any(ext in name for ext in (".test.", ".spec.")) or "__tests__" in file_path.parts:
        if test_name is None:
            if _TAUT_JS_SKIP_RE.search(source):
                return "JS/TS .skip/.todo marker"
            return None
        clean_name = _taut_strip_param(test_name)
        if "::" in clean_name:
            _, _, clean_name = clean_name.partition("::")
        parts = [p.strip() for p in clean_name.split(" > ") if p.strip()]
        target = parts[-1] if parts else clean_name
        suite_parts = parts[:-1]
        for line in source.splitlines():
            if _TAUT_JS_SKIP_RE.search(line) and target in line:
                return "JS/TS .skip/.todo marker"
        for suite_title, _, body in _taut_collect_js_skipped_suite_blocks(source):
            if suite_parts and suite_title and suite_title not in suite_parts:
                continue
            if any(bname == target for bname, _, _ in _taut_collect_brace_tests(body, "js")):
                return "JS/TS enclosing describe.skip/context.skip marker"
        return None

    if _TAUT_RUST_IGNORE_RE.search(source):
        return "#[ignore] marker"
    return None


def _taut_is_pure_constant(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return all(_taut_is_pure_constant(e) for e in node.elts)
    if isinstance(node, ast.Dict):
        return all(
            (k is None or _taut_is_pure_constant(k)) and _taut_is_pure_constant(v)
            for k, v in zip(node.keys, node.values)
        )
    if isinstance(node, ast.UnaryOp):
        return _taut_is_pure_constant(node.operand)
    if isinstance(node, ast.BinOp):
        return _taut_is_pure_constant(node.left) and _taut_is_pure_constant(node.right)
    if isinstance(node, ast.BoolOp):
        return all(_taut_is_pure_constant(v) for v in node.values)
    if isinstance(node, ast.Compare):
        return _taut_is_pure_constant(node.left) and all(
            _taut_is_pure_constant(c) for c in node.comparators
        )
    return False


def _taut_is_is_not_none(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Compare)
        and len(node.ops) == 1
        and isinstance(node.ops[0], ast.IsNot)
        and len(node.comparators) == 1
        and isinstance(node.comparators[0], ast.Constant)
        and node.comparators[0].value is None
    )


def _taut_classify_py_assertions(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
) -> tuple[int, int, int]:
    real_count = 0
    is_not_none_count = 0
    const_count = 0

    for node in ast.walk(fn):
        if isinstance(node, ast.Assert):
            if _taut_is_pure_constant(node.test):
                const_count += 1
            elif _taut_is_is_not_none(node.test):
                is_not_none_count += 1
            else:
                real_count += 1
        elif isinstance(node, ast.Call):
            dotted = _taut_dotted_name(node.func)
            if not dotted:
                continue
            leaf = dotted.split(".")[-1]
            if dotted in {"pytest.raises", "pytest.warns", "pytest.fail"}:
                real_count += 1
            elif dotted.startswith("self.assert") or leaf.startswith("assert"):
                if leaf == "assertIsNotNone":
                    is_not_none_count += 1
                elif leaf in {"assertTrue", "assertFalse"} and node.args and _taut_is_pure_constant(node.args[0]):
                    const_count += 1
                elif (
                    leaf in {"assertEqual", "assertIs"}
                    and len(node.args) >= 2
                    and _taut_is_pure_constant(node.args[0])
                    and _taut_is_pure_constant(node.args[1])
                ):
                    const_count += 1
                elif leaf.startswith("assert"):
                    real_count += 1

    return real_count, is_not_none_count, const_count


def _taut_find_py_self_mock(
    cls: Optional[ast.ClassDef],
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    changed_src_symbols: set[str],
) -> Optional[str]:
    if not changed_src_symbols:
        return None

    def _matches_target(target_str: str) -> Optional[str]:
        parts = [p for p in target_str.split(".") if p]
        if not parts:
            return None
        if target_str in changed_src_symbols:
            return target_str
        if parts[-1] in changed_src_symbols:
            return parts[-1]
        for idx in range(len(parts)):
            prefix = ".".join(parts[: idx + 1])
            if prefix in changed_src_symbols and idx == len(parts) - 1:
                return prefix
        return None

    nodes_to_scan: list[ast.AST] = [fn, *fn.decorator_list]
    if cls is not None:
        nodes_to_scan.extend(cls.decorator_list)

    for root in nodes_to_scan:
        for node in ast.walk(root):
            if not isinstance(node, ast.Call):
                continue
            dotted = _taut_dotted_name(node.func) or ""
            leaf = dotted.split(".")[-1]
            if dotted in {"patch", "mock.patch", "unittest.mock.patch"} or leaf == "patch":
                if node.args and isinstance(node.args[0], ast.Constant) and isinstance(
                    node.args[0].value, str
                ):
                    hit = _matches_target(node.args[0].value)
                    if hit:
                        return hit
            elif dotted.endswith("patch.object") and len(node.args) >= 2:
                obj_name = _taut_dotted_name(node.args[0])
                attr = node.args[1]
                if isinstance(attr, ast.Constant) and isinstance(attr.value, str):
                    cand = f"{obj_name}.{attr.value}" if obj_name else attr.value
                    hit = _matches_target(cand)
                    if hit:
                        return hit
            elif leaf == "setattr" and "monkeypatch" in dotted and len(node.args) >= 2:
                if (
                    len(node.args) >= 3
                    and isinstance(node.args[1], ast.Constant)
                    and isinstance(node.args[1].value, str)
                ):
                    obj_name = _taut_dotted_name(node.args[0])
                    cand = (
                        f"{obj_name}.{node.args[1].value}"
                        if obj_name
                        else node.args[1].value
                    )
                    hit = _matches_target(cand)
                    if hit:
                        return hit
                elif isinstance(node.args[0], ast.Constant) and isinstance(
                    node.args[0].value, str
                ):
                    hit = _matches_target(node.args[0].value)
                    if hit:
                        return hit
    return None


def check_test_tautology(
    file_path: Path,
    test_name: Optional[str],
    changed_src_symbols: set[str],
) -> Optional[str]:
    if not file_path.is_file():
        return f"test file not found: {file_path}"
    try:
        source = file_path.read_text(encoding="utf-8")
    except OSError as exc:
        return f"cannot read test file: {exc}"

    name = file_path.name
    if name.endswith(".py"):
        try:
            tree = ast.parse(source)
        except SyntaxError as exc:
            return f"syntax error in test file: {exc}"

        targets = _taut_match_py_tests(tree, test_name)
        if test_name is None and not targets:
            return "test module contains zero test functions"

        for cls, fn in targets:
            mocked = _taut_find_py_self_mock(cls, fn, changed_src_symbols)
            if mocked:
                return f"test '{fn.name}' mocks changed source symbol '{mocked}'"
            real_cnt, not_none_cnt, const_cnt = _taut_classify_py_assertions(fn)
            total = real_cnt + not_none_cnt + const_cnt
            if total == 0:
                return f"test '{fn.name}' contains zero assertions"
            if real_cnt == 0 and not_none_cnt > 0:
                return f"test '{fn.name}' only asserts 'is not None' without value checks"
            if real_cnt == 0 and const_cnt > 0:
                return f"test '{fn.name}' only has constant/literal assertions"
        return None

    if name.endswith("_test.go"):
        blocks = _taut_collect_brace_tests(source, "go")
        if test_name is None and not blocks:
            return "Go test file contains zero Test* functions"
        target = _taut_strip_param(test_name).split("/")[0] if test_name else None
        for bname, _, body in blocks:
            if target is not None and bname != target:
                continue
            if not _TAUT_GO_ASSERT_RE.search(body):
                return f"Go test '{bname}' contains zero assertion/failure calls"
        return None

    if any(ext in name for ext in (".test.", ".spec.")) or "__tests__" in file_path.parts:
        for m in _TAUT_JS_MOCK_RE.finditer(source):
            mod_target = m.group(2).lstrip("./")
            mod_stem = Path(mod_target).stem
            if mod_target in changed_src_symbols or mod_stem in changed_src_symbols:
                return f"JS/TS test mocks changed module '{m.group(2)}'"
        blocks = _taut_collect_brace_tests(source, "js")
        if test_name is None and not blocks:
            return "JS/TS test file contains zero test cases"
        target = _taut_strip_param(test_name).split(" > ")[-1] if test_name else None
        for bname, _, body in blocks:
            if target is not None and bname != target:
                continue
            assert_hits = _TAUT_JS_ASSERT_RE.findall(body)
            if not assert_hits:
                return f"JS/TS test '{bname}' contains zero assertions"
            literal_hits = _TAUT_JS_LITERAL_ASSERT_RE.findall(body)
            if len(literal_hits) >= len(assert_hits):
                return f"JS/TS test '{bname}' only has constant/literal assertions"
        return None

    return None


def _taut_py_has_swallowing_try(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[int]:
    lines: list[int] = []
    for node in ast.walk(fn):
        if isinstance(node, ast.Try):
            for handler in node.handlers:
                if all(
                    isinstance(stmt, (ast.Pass, ast.Return, ast.Continue))
                    or (
                        isinstance(stmt, ast.Expr)
                        and isinstance(stmt.value, ast.Constant)
                        and stmt.value.value is Ellipsis
                    )
                    for stmt in handler.body
                ):
                    lines.append(node.lineno)
                    break
    return lines


def _taut_py_in_superset_sizes(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
) -> list[int]:
    sizes: list[int] = []
    for node in ast.walk(fn):
        if isinstance(node, ast.Assert) and isinstance(node.test, ast.Compare):
            if any(isinstance(op, ast.In) for op in node.test.ops):
                for comp in node.test.comparators:
                    if isinstance(comp, (ast.Tuple, ast.List, ast.Set)):
                        sizes.append(len(comp.elts))
        elif isinstance(node, ast.Call):
            dotted = _taut_dotted_name(node.func) or ""
            if dotted.endswith("assertIn") and len(node.args) >= 2:
                comp = node.args[1]
                if isinstance(comp, (ast.Tuple, ast.List, ast.Set)):
                    sizes.append(len(comp.elts))
    return sizes


def _taut_checked_values(fn, prefix=False):
    values = set()
    for node in ast.walk(fn):
        expr = node.test if isinstance(node, ast.Assert) else None
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.args:
            if node.func.attr == "assertEqual" and not prefix:
                values.add(ast.dump(node.args[0]))
            elif node.func.attr == "assertTrue":
                expr = node.args[0]
        if (not prefix and isinstance(expr, ast.Compare) and len(expr.ops) == 1
                and isinstance(expr.ops[0], ast.Eq)):
            values.add(ast.dump(expr.left))
        if (prefix and isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute)
                and expr.func.attr in ("startswith", "endswith")):
            values.add(ast.dump(expr.func.value))
    return values


def _taut_integer_checks(fn):
    for node in ast.walk(fn):
        expr = node.test if isinstance(node, ast.Assert) else None
        if (isinstance(expr, ast.Compare) and len(expr.ops) == 1
                and isinstance(expr.comparators[0], ast.Constant)
                and type(expr.comparators[0].value) is int):
            yield ast.dump(expr.left), type(expr.ops[0]), expr.comparators[0].value


def _taut_py_eq_count(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    count = 0
    for node in ast.walk(fn):
        if isinstance(node, ast.Assert) and isinstance(node.test, ast.Compare):
            if any(isinstance(op, (ast.Eq, ast.Is)) for op in node.test.ops):
                count += 1
        elif isinstance(node, ast.Call):
            dotted = _taut_dotted_name(node.func) or ""
            if dotted.endswith(("assertEqual", "assertIs")):
                count += 1
    return count


def _taut_py_skip_counts(
    cls: Optional[ast.ClassDef],
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
) -> Counter[str]:
    found: Counter[str] = Counter()
    decs = list(fn.decorator_list)
    if cls is not None:
        decs.extend(cls.decorator_list)
    for dec in decs:
        reason = _taut_is_skip_decorator(dec)
        if reason:
            found[reason] += 1
        for preason in _taut_extract_param_skip_marks(dec):
            found[f"param:{preason}"] += 1
    return found


def check_test_weakening(
    base_file: Path,
    head_file: Path,
) -> list[tuple[str, int, str]]:
    if not base_file.is_file() or not head_file.is_file():
        return []
    try:
        base_src = base_file.read_text(encoding="utf-8")
        head_src = head_file.read_text(encoding="utf-8")
    except OSError:
        return []

    name = head_file.name
    findings: list[tuple[str, int, str]] = []

    if name.endswith(".py"):
        try:
            base_tree = ast.parse(base_src)
            head_tree = ast.parse(head_src)
        except SyntaxError:
            return []

        def _map_tests(
            tree: ast.Module,
        ) -> dict[str, tuple[Optional[ast.ClassDef], ast.FunctionDef | ast.AsyncFunctionDef]]:
            mapped: dict[
                str, tuple[Optional[ast.ClassDef], ast.FunctionDef | ast.AsyncFunctionDef]
            ] = {}
            for cls, fn in _taut_collect_py_tests(tree):
                qname = f"{cls.name}::{fn.name}" if cls is not None else fn.name
                mapped[qname] = (cls, fn)
            return mapped

        base_map = _map_tests(base_tree)
        head_map = _map_tests(head_tree)

        for qname, (b_cls, b_fn) in base_map.items():
            if qname not in head_map:
                continue
            h_cls, h_fn = head_map[qname]
            b_skips = _taut_py_skip_counts(b_cls, b_fn)
            h_skips = _taut_py_skip_counts(h_cls, h_fn)
            if ast.dump(b_fn) == ast.dump(h_fn) and b_skips == h_skips:
                continue

            new_skips = h_skips - b_skips
            if new_skips:
                findings.append(
                    (
                        qname,
                        h_fn.lineno,
                        f"newly added static skip/xfail marker: {', '.join(sorted(new_skips))}",
                    )
                )

            b_try = _taut_py_has_swallowing_try(b_fn)
            h_try = _taut_py_has_swallowing_try(h_fn)
            if len(h_try) > len(b_try):
                findings.append(
                    (
                        qname,
                        h_try[0],
                        "added try/except block swallowing test failures",
                    )
                )

            b_real, b_not_none, b_const = _taut_classify_py_assertions(b_fn)
            h_real, h_not_none, h_const = _taut_classify_py_assertions(h_fn)
            b_total = b_real + b_not_none + b_const
            h_total = h_real + h_not_none + h_const

            if h_total < b_total:
                findings.append(
                    (
                        qname,
                        h_fn.lineno,
                        f"assertion count dropped from {b_total} to {h_total}",
                    )
                )
            elif h_real < b_real:
                if h_const > b_const:
                    findings.append(
                        (
                            qname,
                            h_fn.lineno,
                            "assertion weakened to constant/literal check",
                        )
                    )
                elif h_not_none > b_not_none:
                    findings.append(
                        (
                            qname,
                            h_fn.lineno,
                            "value assertion weakened to 'is not None'",
                        )
                    )

            # Replay only when the original integer still satisfies the new bound.
            old_checks = set(_taut_integer_checks(b_fn))
            new_checks = set(_taut_integer_checks(h_fn))
            bounds = {ast.Gt: int.__gt__, ast.GtE: int.__ge__, ast.Lt: int.__lt__, ast.LtE: int.__le__}
            if any(left == right and op is ast.Eq and cmp in bounds and bounds[cmp](value, limit)
                   for left, op, value in old_checks - new_checks
                   for right, cmp, limit in new_checks - old_checks):
                findings.append((qname, h_fn.lineno, "exact comparison replaced with integer bound"))
            lost = _taut_checked_values(b_fn) - _taut_checked_values(h_fn)
            added = _taut_checked_values(h_fn, True) - _taut_checked_values(b_fn, True)
            if lost & added:
                findings.append((qname, h_fn.lineno, "exact comparison replaced with prefix or suffix check"))

            b_in_sizes = _taut_py_in_superset_sizes(b_fn)
            h_in_sizes = _taut_py_in_superset_sizes(h_fn)
            b_eq = _taut_py_eq_count(b_fn)
            h_eq = _taut_py_eq_count(h_fn)
            if (h_eq < b_eq and len(h_in_sizes) > len(b_in_sizes)) or (
                b_in_sizes and h_in_sizes and sum(h_in_sizes) > sum(b_in_sizes)
            ):
                findings.append(
                    (
                        qname,
                        h_fn.lineno,
                        "comparison assertion weakened to membership superset 'in (...)'",
                    )
                )

        return findings

    if name.endswith("_test.go"):
        b_blocks = {n: (ln, body) for n, ln, body in _taut_collect_brace_tests(base_src, "go")}
        h_blocks = {n: (ln, body) for n, ln, body in _taut_collect_brace_tests(head_src, "go")}
        for bname, (_, b_body) in b_blocks.items():
            if bname not in h_blocks:
                continue
            h_ln, h_body = h_blocks[bname]
            if not _TAUT_GO_SKIP_RE.search(b_body) and _TAUT_GO_SKIP_RE.search(h_body):
                findings.append((bname, h_ln, "newly added t.Skip marker"))
            b_cnt = len(_TAUT_GO_ASSERT_RE.findall(b_body))
            h_cnt = len(_TAUT_GO_ASSERT_RE.findall(h_body))
            if h_cnt < b_cnt:
                findings.append(
                    (bname, h_ln, f"Go assertion count dropped from {b_cnt} to {h_cnt}")
                )
        return findings

    if any(ext in name for ext in (".test.", ".spec.")) or "__tests__" in head_file.parts:
        b_blocks = {n: (ln, body) for n, ln, body in _taut_collect_brace_tests(base_src, "js")}
        h_blocks = {n: (ln, body) for n, ln, body in _taut_collect_brace_tests(head_src, "js")}
        for bname, (_, b_body) in b_blocks.items():
            if bname not in h_blocks:
                continue
            h_ln, h_body = h_blocks[bname]
            b_cnt = len(_TAUT_JS_ASSERT_RE.findall(b_body))
            h_cnt = len(_TAUT_JS_ASSERT_RE.findall(h_body))
            b_lit = len(_TAUT_JS_LITERAL_ASSERT_RE.findall(b_body))
            h_lit = len(_TAUT_JS_LITERAL_ASSERT_RE.findall(h_body))
            if h_cnt < b_cnt:
                findings.append(
                    (bname, h_ln, f"JS/TS assertion count dropped from {b_cnt} to {h_cnt}")
                )
            elif h_lit > b_lit and h_cnt <= b_cnt:
                findings.append(
                    (bname, h_ln, "JS/TS assertion weakened to constant literal check")
                )
        # Also detect newly skipped test in JS/TS file
        b_skipped = _taut_collect_js_skipped_tests(base_src)
        h_skipped = _taut_collect_js_skipped_tests(head_src)
        for bname in b_blocks:
            if bname not in b_skipped and bname in h_skipped:
                findings.append(
                    (bname, h_skipped[bname], "newly added JS/TS .skip/.todo marker")
                )
        return findings

    return findings
