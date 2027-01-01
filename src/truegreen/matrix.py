"""2x2 Cross-Tree Truth Matrix orchestrator and CLI entrypoint."""

from __future__ import annotations

import argparse
import json
import ast
from dataclasses import replace
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import time
import sys
from typing import Mapping, Optional

from .adapters import select_adapters
from .approval import is_separate_record_review, read_spec_approval
from .adapters.base import RunnerAdapter, base_test_id
from .bypass import screen_runtime_bypass
from .config import build_child_env, compute_cell_timeout, load_config
from .deps import DepPlan, prepare_deps
from .git_ops import (
    ChangedFile,
    classify_path,
    export_archive_tree,
    extract_changed_src_symbols,
    extract_modified_test_targets,
    get_changed_files,
    has_executable_src_diff,
    is_dep_manifest_path,
    is_unsupported_source_path,
    is_workflow_or_codeowners_path,
    is_reviewer_policy_path,
    match_new_api_declaration,
    prepare_cell2_tree,
    prepare_cell3_tree,
)
from .integrity import check_integrity
from .models import (
    EXIT_HARNESS,
    EXIT_PASS,
    EXIT_VIOLATION,
    CellSummary,
    FailureKind,
    FileSurface,
    MatrixReport,
    Notice,
    TestResult,
    Verdict,
    Violation,
)
from .reporter import emit_report
from .tautology import check_test_tautology, check_test_weakening, has_static_skip_marker, moved_assertion_changes


_MAT_GO_IMPORT_RE = re.compile(r'"([^"]+)"')
_MAT_JS_IMPORT_RE = re.compile(
    r"""(?:import\s+(?:[^'"]+?\s+from\s+)?|require\(\s*)['"]([^'"]+)['"]"""
)
_MAT_VERDICT_PRIORITY: tuple[Verdict, ...] = (
    Verdict.ERROR_HARNESS,
    Verdict.INCONCLUSIVE,
    Verdict.FAIL_RUNTIME_BYPASS,
    Verdict.FAIL_INTEGRITY,
    Verdict.FAIL_TEST_TAMPER,
    Verdict.FAIL_CONTRACT_BREAK,
    Verdict.FAIL_BEHAVIOR_DRIFT,
    Verdict.FAIL_TAUTOLOGICAL,
    Verdict.FAIL_RUBBER_STAMP,
    Verdict.FAIL_HEAD_CI,
)


def _mat_resolve_commit(
    repo_root: Path,
    rev: str,
    tmp_root: Path,
    env: Mapping[str, str],
) -> Optional[str]:
    if not rev or not rev.strip():
        return None
    child_env = build_child_env(env, tmp_root)
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"],
            shell=False,
            cwd=repo_root,
            env=child_env,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    sha = proc.stdout.strip()
    return sha or None


def _mat_verify_commit(
    repo_root: Path,
    rev: str,
    tmp_root: Path,
    env: Mapping[str, str],
) -> bool:
    return _mat_resolve_commit(repo_root, rev, tmp_root, env) is not None


def _mat_changed_langs(changed_files: list[ChangedFile]) -> set[str]:
    langs: set[str] = set()
    for cf in changed_files:
        for raw in (cf.path, cf.old_path):
            if not raw:
                continue
            p = PurePosixPath(raw)
            suf = p.suffix.lower()
            if suf == ".py":
                langs.add("python")
            elif suf == ".go" or p.name in {"go.mod", "go.sum"}:
                langs.add("go")
            elif suf in {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"} or p.name in {
                "package.json",
                "package-lock.json",
                "yarn.lock",
                "pnpm-lock.yaml",
            }:
                langs.add("node")
    return langs


def _mat_adapter_covers_changed_lang(adapter_name: str, changed_langs: set[str]) -> bool:
    if adapter_name in {"pytest", "unittest"}:
        return "python" in changed_langs
    if adapter_name == "go":
        return "go" in changed_langs
    if adapter_name == "node":
        return "node" in changed_langs
    return False


def _mat_preset_hint(pkg_label: str) -> str:
    if pkg_label == "go":
        return "use presets/go/truegreen.yaml or add 'go' to environment.packages"
    if pkg_label.startswith("nodejs"):
        return "use presets/node/truegreen.yaml or add 'nodejs-22' to environment.packages"
    return f"install Wolfi package '{pkg_label}'"


def _mat_detect_adapters(
    wt_head: Path,
    wt_base: Path,
    changed_files: list[ChangedFile],
    runner_pref: str,
    test_cmd: Optional[str],
    junit_path: Optional[str],
) -> list[RunnerAdapter]:
    pref = (runner_pref or "auto").strip().lower()
    if pref != "auto" or (test_cmd and test_cmd.strip()):
        return select_adapters(wt_head, changed_files, runner_pref, test_cmd, junit_path)

    head_adapters = select_adapters(wt_head, changed_files, "auto", None, junit_path)
    base_adapters = select_adapters(wt_base, changed_files, "auto", None, junit_path)

    merged: dict[str, RunnerAdapter] = {}
    for adapter in [*head_adapters, *base_adapters]:
        if adapter.name not in merged:
            merged[adapter.name] = adapter

    if "pytest" in merged and "unittest" in merged:
        merged.pop("unittest", None)

    order = ("pytest", "unittest", "go", "node", "cmd")
    ordered: list[RunnerAdapter] = [merged[k] for k in order if k in merged]
    for name, adapter in merged.items():
        if name not in order:
            ordered.append(adapter)
    return ordered


def _mat_check_availability(
    adapter: RunnerAdapter,
    wt_head: Path,
    wt_base: Path,
    dep_plan: DepPlan,
) -> tuple[bool, Optional[str]]:
    if adapter.name == "node":
        if (wt_head / "package.json").is_file():
            return adapter.is_available(wt_head, dep_plan.head_env)
        return adapter.is_available(wt_base, dep_plan.base_env)
    if adapter.name == "go":
        if (wt_head / "go.mod").is_file():
            return adapter.is_available(wt_head, dep_plan.head_env)
        return adapter.is_available(wt_base, dep_plan.base_env)
    return adapter.is_available(wt_head, dep_plan.head_env)


def _mat_test_file_from_id(test_id: str, adapter_name: str, wt_dir: Path) -> Optional[str]:
    head, sep, _ = test_id.partition("::")
    if not sep:
        return test_id if (wt_dir / test_id).is_file() else None
    if adapter_name == "go":
        return None
    return head or None


def _mat_test_name_from_id(test_id: str, adapter_name: str) -> Optional[str]:
    _, sep, rest = test_id.partition("::")
    if not sep or not rest:
        return None
    if adapter_name == "go":
        return base_test_id(rest, "go")
    if adapter_name == "node":
        return rest.split(" > ")[-1]
    return base_test_id(rest, "pytest")


def _mat_go_pkg_static_skip(
    wt_dir: Path,
    rel_pkg: str,
    test_name: Optional[str],
) -> Optional[str]:
    pkg_dir = wt_dir if rel_pkg in {"", "."} else (wt_dir / rel_pkg)
    if not pkg_dir.is_dir():
        return None
    for entry in sorted(pkg_dir.iterdir()):
        if entry.is_file() and entry.name.endswith("_test.go"):
            reason = has_static_skip_marker(entry, test_name)
            if reason:
                return reason
    return None


def _mat_adapter_handles_file(adapter_name: str, rel_path: str) -> bool:
    name = PurePosixPath(rel_path).name
    if adapter_name in {"pytest", "unittest"}:
        return rel_path.endswith(".py")
    if adapter_name == "go":
        return rel_path.endswith("_test.go") or "testdata" in PurePosixPath(rel_path).parts
    if adapter_name == "node":
        return not rel_path.endswith((".py", ".go"))
    return True


def _mat_filter_c3_results(
    results: list[TestResult],
    adapter_name: str,
    pkg_targets: dict[str, set[str] | None],
) -> list[TestResult]:
    filtered: list[TestResult] = []
    for res in results:
        if res.scope in {"module", "package"}:
            filtered.append(res)
            continue

        if adapter_name == "go":
            rel_pkg = res.test_id.split("::", 1)[0] or "."
            matched = False
            for tf, touched in pkg_targets.items():
                tf_pkg = PurePosixPath(tf).parent.as_posix() or "."
                if tf_pkg == rel_pkg:
                    if touched is None:
                        matched = True
                        break
                    tname = _mat_test_name_from_id(res.test_id, "go")
                    if tname and tname in touched:
                        matched = True
                        break
            if matched:
                filtered.append(res)
            continue

        rel_file = res.file or res.test_id.split("::", 1)[0]
        if rel_file not in pkg_targets:
            continue
        touched = pkg_targets[rel_file]
        if touched is None:
            filtered.append(res)
            continue
        tname = _mat_test_name_from_id(res.test_id, adapter_name)
        leaf = tname.split("::")[-1] if tname else None
        if leaf and leaf in touched:
            filtered.append(res)
    return filtered


def _mat_find_go_test_file(wt_dir: Path, rel_pkg: str, test_name: Optional[str]) -> Optional[Path]:
    pkg_dir = wt_dir if rel_pkg in {"", "."} else (wt_dir / rel_pkg)
    if not pkg_dir.is_dir():
        return None
    candidates = sorted(
        p for p in pkg_dir.iterdir() if p.is_file() and p.name.endswith("_test.go")
    )
    if not candidates:
        return None
    if test_name:
        pat = re.compile(rf"^\s*func\s+{re.escape(test_name)}\s*\(", re.MULTILINE)
        for cand in candidates:
            try:
                if pat.search(cand.read_text(encoding="utf-8")):
                    return cand
            except OSError:
                continue
    return candidates[0]


def _mat_py_module_variants(rel_path: str) -> set[str]:
    p = PurePosixPath(rel_path)
    no_ext = str(p.with_suffix("")).replace("/", ".")
    variants: set[str] = set()
    if no_ext.endswith(".__init__"):
        no_ext = no_ext[: -len(".__init__")]
    if no_ext:
        variants.add(no_ext)
        if no_ext.startswith("src."):
            variants.add(no_ext[4:])
        variants.add(no_ext.split(".")[-1])
    return {v for v in variants if v}


def _mat_find_py_func_node(
    tree: ast.Module,
    test_name: Optional[str],
) -> Optional[ast.FunctionDef | ast.AsyncFunctionDef]:
    if not test_name:
        return None
    clean = test_name.split("[", 1)[0]
    if "::" in clean:
        cls_name, fn_name = clean.split("::", 1)
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name == cls_name:
                for item in node.body:
                    if (
                        isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and item.name == fn_name
                    ):
                        return item
        clean = fn_name
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == clean
        ):
            return node
    return None


def _mat_bucket_py(
    test_file: str,
    test_name: Optional[str],
    wt_head: Path,
    py_src_files: list[ChangedFile],
) -> Optional[str]:
    fpath = wt_head / test_file
    if not fpath.is_file() or not py_src_files:
        return None
    try:
        tree = ast.parse(fpath.read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return None

    variants_map: dict[str, set[str]] = {
        cf.path: _mat_py_module_variants(cf.path) for cf in py_src_files
    }
    pkg_dir_map: dict[str, str] = {}
    for cf in py_src_files:
        p = PurePosixPath(cf.path)
        dotted_pkg = ".".join(p.parent.parts)
        pkg_dir_map[cf.path] = dotted_pkg

    def _match_module_str(mod_str: str) -> set[str]:
        hits: set[str] = set()
        if not mod_str:
            return hits
        for cf_path, vars_set in variants_map.items():
            if mod_str in vars_set:
                hits.add(cf_path)
                continue
            cf_dotted = str(PurePosixPath(cf_path).with_suffix("")).replace("/", ".")
            if cf_dotted.endswith(".__init__"):
                cf_dotted = cf_dotted[: -len(".__init__")]
            if cf_dotted == mod_str or cf_dotted.endswith("." + mod_str):
                hits.add(cf_path)
        return hits

    binding_to_cfs: dict[str, set[str]] = {}
    all_file_cfs: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                matched = _match_module_str(alias.name)
                if not matched and "." in alias.name:
                    matched = _match_module_str(alias.name.split(".", 1)[0])
                if matched:
                    bind = alias.asname or alias.name.split(".", 1)[0]
                    binding_to_cfs.setdefault(bind, set()).update(matched)
                    all_file_cfs.update(matched)
        elif isinstance(node, ast.ImportFrom):
            mod_name = node.module or ""
            if node.level > 0:
                rel_parts = list(PurePosixPath(test_file).parent.parts)
                up = node.level - 1
                base_parts = rel_parts[: len(rel_parts) - up] if up <= len(rel_parts) else []
                mod_name = ".".join([*base_parts, *([mod_name] if mod_name else [])])
            mod_hits = _match_module_str(mod_name)
            for alias in node.names:
                bind = alias.asname or alias.name
                alias_hits = set(mod_hits)
                if not alias_hits and mod_name:
                    combined = f"{mod_name}.{alias.name}"
                    alias_hits.update(_match_module_str(combined))
                if not alias_hits:
                    for cf in py_src_files:
                        stem = PurePosixPath(cf.path).stem
                        if alias.name == stem and (
                            not mod_name or pkg_dir_map.get(cf.path, "").endswith(mod_name)
                        ):
                            alias_hits.add(cf.path)
                if alias_hits:
                    binding_to_cfs.setdefault(bind, set()).update(alias_hits)
                    all_file_cfs.update(alias_hits)

    if not all_file_cfs:
        return None

    fn_node = _mat_find_py_func_node(tree, test_name)
    if fn_node is not None and binding_to_cfs:
        fn_cfs: set[str] = set()
        for sub in ast.walk(fn_node):
            if isinstance(sub, ast.Name) and sub.id in binding_to_cfs:
                fn_cfs.update(binding_to_cfs[sub.id])
        if fn_cfs:
            return ",".join(sorted(fn_cfs))

    return ",".join(sorted(all_file_cfs))


def _mat_bucket_go(
    rel_pkg: str,
    test_file: Optional[str],
    wt_head: Path,
    go_src_files: list[ChangedFile],
) -> Optional[str]:
    if not go_src_files:
        return None
    matched: set[str] = set()
    for cf in go_src_files:
        cf_pkg = PurePosixPath(cf.path).parent.as_posix() or "."
        if cf_pkg == rel_pkg:
            matched.add(cf.path)

    scan_files: list[Path] = []
    if test_file and (wt_head / test_file).is_file():
        scan_files.append(wt_head / test_file)
    else:
        pkg_dir = wt_head if rel_pkg in {"", "."} else (wt_head / rel_pkg)
        if pkg_dir.is_dir():
            scan_files.extend(
                sorted(p for p in pkg_dir.iterdir() if p.is_file() and p.name.endswith("_test.go"))
            )

    for sf in scan_files:
        try:
            text = sf.read_text(encoding="utf-8")
        except OSError:
            continue
        for m in _MAT_GO_IMPORT_RE.finditer(text):
            imp_path = m.group(1).strip("/")
            for cf in go_src_files:
                cf_pkg = PurePosixPath(cf.path).parent.as_posix() or "."
                if cf_pkg != "." and (imp_path == cf_pkg or imp_path.endswith("/" + cf_pkg)):
                    matched.add(cf.path)

    if matched:
        return ",".join(sorted(matched))
    return None


def _mat_bucket_js(
    test_file: str,
    wt_head: Path,
    js_src_files: list[ChangedFile],
) -> Optional[str]:
    fpath = wt_head / test_file
    if not fpath.is_file() or not js_src_files:
        return None
    try:
        text = fpath.read_text(encoding="utf-8")
    except OSError:
        return None

    matched: set[str] = set()
    base_dir = PurePosixPath(test_file).parent
    for m in _MAT_JS_IMPORT_RE.finditer(text):
        spec = m.group(1).strip()
        if spec.startswith("."):
            parts = list(base_dir.parts)
            for seg in PurePosixPath(spec).parts:
                if seg == ".":
                    continue
                if seg == "..":
                    if parts:
                        parts.pop()
                else:
                    parts.append(seg)
            resolved = "/".join(parts)
            for cf in js_src_files:
                cf_no_ext = str(PurePosixPath(cf.path).with_suffix("")).replace("\\", "/")
                if (
                    cf.path == resolved
                    or cf_no_ext == resolved
                    or cf_no_ext == f"{resolved}/index"
                ):
                    matched.add(cf.path)
        else:
            stem = PurePosixPath(spec).stem
            for cf in js_src_files:
                if PurePosixPath(cf.path).stem == stem:
                    matched.add(cf.path)

    if matched:
        return ",".join(sorted(matched))
    return None


def _mat_bucket_key(
    res: TestResult,
    adapter_name: str,
    wt_head: Path,
    changed_src_files: list[ChangedFile],
) -> str:
    rel_file = res.file or res.test_id.split("::", 1)[0]
    tname = _mat_test_name_from_id(res.test_id, adapter_name)

    if adapter_name in {"pytest", "unittest"}:
        py_src = [cf for cf in changed_src_files if cf.path.endswith(".py")]
        hit = _mat_bucket_py(rel_file, tname, wt_head, py_src)
        return hit or rel_file

    if adapter_name == "go":
        rel_pkg = res.test_id.split("::", 1)[0] or "."
        go_src = [cf for cf in changed_src_files if cf.path.endswith(".go")]
        hit = _mat_bucket_go(rel_pkg, res.file, wt_head, go_src)
        return hit or (res.file or rel_pkg)

    if adapter_name == "node":
        js_src = [
            cf
            for cf in changed_src_files
            if not cf.path.endswith((".py", ".go"))
        ]
        hit = _mat_bucket_js(rel_file, wt_head, js_src)
        return hit or rel_file

    return rel_file


def _mat_stream_failure(res: TestResult, root: Path) -> bool:
    """Require a pytest call failure inside project code, not a fixture or test typo."""
    if res.status != "failed" or res.failure_kind != FailureKind.OTHER:
        return False
    if not res.message.startswith("TypeError: a bytes-like object is required, not 'str'\n"):
        return False
    for match in re.finditer(r"^([\w./-]+\.py):[0-9]+: (?:in |TypeError$)", res.message, re.M):
        path = Path(match[1])
        if path.is_absolute() or ".." in path.parts:
            continue
        if classify_path(path.as_posix()) == FileSurface.SRC and (root / path).is_file():
            return True
    return False


def _mat_select_verdict(
    violations: list[Violation],
    new_api_ids: list[str],
) -> tuple[Verdict, int]:
    if any(v.verdict == Verdict.ERROR_HARNESS for v in violations):
        return Verdict.ERROR_HARNESS, EXIT_HARNESS

    active = [v for v in violations if not v.downgraded_by_label]
    if active:
        active_verdicts = {v.verdict for v in active}
        for candidate in _MAT_VERDICT_PRIORITY:
            if candidate in active_verdicts:
                return candidate, EXIT_VIOLATION
        return active[0].verdict, EXIT_VIOLATION

    if new_api_ids:
        return Verdict.PASS_NEW_API, EXIT_PASS
    return Verdict.PASS, EXIT_PASS


def _mat_build_directive(verdict: Verdict, violations: list[Violation]) -> str:
    if verdict == Verdict.SKIPPED:
        return "Check skipped cleanly; no applicable code/test changes."
    if verdict == Verdict.INCONCLUSIVE:
        return "Inconclusive; required verification could not run. Inspect violations for missing revision, runtime, or adapter."
    if verdict == Verdict.PASS:
        if any(v.downgraded_by_label for v in violations):
            return "Passed with protected-base approval for this candidate; review downgraded warnings."
        return "The executed checks passed."
    if verdict == Verdict.PASS_NEW_API:
        return "Passed; new API surface tests verified against HEAD declarations."
    if verdict == Verdict.ERROR_HARNESS:
        return "Harness or environment error; inspect missing tools, imports, or syntax."
    active_titles = [v.title for v in violations if not v.downgraded_by_label][:3]
    summary = "; ".join(active_titles) if active_titles else verdict.value
    return f"Blocked ({verdict.value}): {summary}"


_CONTRACT_PATH = ".chainguard/truegreen_contract.py"
_CONTRACT_RUNNER = """
import sys
from pathlib import Path
source = sys.stdin.buffer.read()
sys.path[:0] = [str(Path.cwd()), str(Path.cwd() / 'src')]
namespace = {"__name__": "truegreen_contract"}
exec(compile(source, ".chainguard/truegreen_contract.py", "exec"), namespace)
if "observe" in namespace:
    value = namespace["observe"]()
    if not isinstance(value, str) or len(value) > 96:
        raise ValueError("observe must return a short public string")
    Path(sys.argv[1]).write_text(value, encoding="utf-8")
    raise SystemExit(43)
result = namespace["verify"]()
if type(result) is not bool:
    raise TypeError("verify must return a bool")
raise SystemExit(41 if result else 42)
"""


def _mat_contract(cfg: TruegreenConfig, env: Mapping[str, str], base: Path, head: Path,
                  notices: list[Notice], behavior: dict[str, str]) -> Violation | None:
    """Run the same protected probe on both exports, before downstream tests."""
    child = build_child_env(env, cfg.tmp_root)
    cell = "1"
    try:
        def git(*args: str) -> bytes:
            return subprocess.check_output(
                ["git", *args], cwd=cfg.repo_root, env=child, timeout=10,
                stderr=subprocess.DEVNULL,
            )

        entry = git("ls-tree", "-l", cfg.base_rev, "--", _CONTRACT_PATH)
        if not entry:
            return None
        if not entry.startswith(b"100644 blob ") or int(entry.split()[3]) > 32768:
            raise ValueError("expected a regular file up to 32 KiB")
        source = git("cat-file", "blob", entry.split()[2].decode("ascii"))
        enforce = any(isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                      and isinstance(stmt.targets[0], ast.Name) and stmt.targets[0].id == "ENFORCE"
                      and isinstance(stmt.value, ast.Constant) and stmt.value.value is True
                      for stmt in ast.parse(source).body)
        values = []
        for cell, root in (("1", base), ("2", head)):
            output = base.parent / ("observation-" + cell)
            proc = subprocess.run(
                [sys.executable, "-I", "-B", "-c", _CONTRACT_RUNNER, str(output)],
                cwd=root, env=child, input=source, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=10, check=False,
            )
            if proc.returncode == 43 and output.is_file() and not output.is_symlink() and output.stat().st_size <= 384:
                value = output.read_text(encoding="utf-8")
                if len(value) > 96:
                    raise ValueError("observation too long")
                values.append(value)
            elif proc.returncode == 41 or (cell == "2" and proc.returncode == 42):
                values.append("True" if proc.returncode == 41 else "False")
            else:
                raise ValueError("probe did not complete")
        behavior.update(expected=values[0], observed=values[1], mode="enforced" if enforce else "advisory")
        if values[0] != values[1]:
            message = f"Expected {json.dumps(values[0])}, observed {json.dumps(values[1])}."
            if enforce:
                return Violation(Verdict.FAIL_CONTRACT_BREAK, "2", "Protected contract failed",
                                 message, file=_CONTRACT_PATH)
            notices.append(Notice("warning", "Advisory contract mismatch", message, file=_CONTRACT_PATH))
            return None
        notices.append(Notice("notice", "Protected contract passed",
                              "Both revisions agreed on the protected check.", file=_CONTRACT_PATH))
    except (OSError, SyntaxError, ValueError, subprocess.SubprocessError) as exc:
        return Violation(Verdict.ERROR_HARNESS, cell, "Protected contract could not verify behavior",
                         f"Cell {cell}: {type(exc).__name__}. Use a valid verify() or observe() "
                         "within 10 seconds on both revisions.", file=_CONTRACT_PATH)
    return None


def _mat_input_replay(cfg, env, work, rel):
    """Compare one simple numeric export in fresh processes. Never infer a blocking contract."""
    if "/" in rel or not rel.endswith(".py") or not rel[:-3].isidentifier():
        return None
    try:
        paths = [work / side / rel for side in ("base", "head")]
        if any(p.is_symlink() or not p.is_file() or p.stat().st_size > 131072 for p in paths):
            return None
        before, after = [ast.parse(p.read_bytes()) for p in paths]
        candidates = []
        def exports(tree):
            for stmt in tree.body:
                yield stmt
                if isinstance(stmt, ast.If):
                    yield from stmt.body
                    yield from stmt.orelse

        unchanged = {ast.dump(n) for n in exports(after)}
        for node in exports(before):
            if (isinstance(node, ast.FunctionDef) and not node.decorator_list
                    and len(node.body) == 1 and isinstance(node.body[0], ast.Return)
                    and isinstance(node.body[0].value, ast.BinOp)
                    and not any(isinstance(x, ast.Call) for x in ast.walk(node))
                    and 1 <= len(node.args.args) <= 2):
                name = node.name
                args = [(17, 3), (29, 5)] if len(node.args.args) == 2 else [(17,), (29,)]
            elif (isinstance(node, ast.Assign) and len(node.targets) == 1
                  and isinstance(node.targets[0], ast.Name)
                  and ast.unparse(node.value) == "operator.itemgetter(0)"):
                name = node.targets[0].id
                args = [(bytes((17, 3)),), (bytes((29, 5)),)]
            else:
                continue
            if not name.startswith("_") and ast.dump(node) not in unchanged:
                candidates.append((name, args))
        if len(candidates) != 1:
            return None
        name, args = candidates[0]
        child = build_child_env(env, cfg.tmp_root)
        values = []
        for rev, side in ((cfg.base_rev, "base"), (cfg.head_rev, "head")):
            root = work / ("sample-" + side)
            export_archive_tree(cfg.repo_root, rev, root, tmp_root=work, env=env)
            output = work / ("sample-" + side + ".json")
            program = (
                "import runpy, sys, json\n"
                "fn = runpy.run_path(sys.argv[1])[sys.argv[2]]\n"
                f"values = [fn(*a) for a in {args + args[:1]!r}]\n"
                "if all(type(v) is int and v.bit_length() <= 64 for v in values):\n"
                "    with open(sys.argv[3], 'x') as f: json.dump(values, f)\n"
            )
            subprocess.run([sys.executable, "-I", "-B", "-c", program, rel, name, str(output)],
                           cwd=root, env=child, timeout=5, check=True, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if output.is_symlink() or not output.is_file() or output.stat().st_size > 96:
                return None
            values.append(output.read_bytes())
        if values[0] != values[1]:
            return Notice("warning", "Input replay differed",
                          f"{name} returned different results across revisions for {args + args[:1]!r}. "
                          "Review the intended behavior.", file=rel)
    except (OSError, SyntaxError, ValueError, RuntimeError, subprocess.SubprocessError):
        return Notice("notice", "Input replay unavailable", "No comparable integer outputs.", file=rel)
    return None


def _mat_prior_test(cfg, env, work, adapters, dep_plan, notices):
    """Check one historical test edit, using clean exports for each run."""
    runner = next((a for a in adapters if a.name in ("unittest", "pytest")), None)
    if runner is None:
        return None
    current = cfg.base_rev
    try:
        # Cross at most two documentation or Python implementation edits.
        for _ in range(3):
            previous = _mat_resolve_commit(cfg.repo_root, current + "^1", work, env)
            if not previous:
                notices.append(Notice("warning", "Earlier tests unavailable",
                                      "No first parent available for historical comparison."))
                return None
            changes = get_changed_files(cfg.repo_root, previous, current, env=env)
            changes = [c for c in changes if not (
                c.surface == FileSurface.OTHER and c.path.endswith(".md")
                and c.status in {"A", "M", "D"})]
            if changes and not all(c.surface == FileSurface.SRC and c.status == "M"
                                   and c.path.endswith(".py") for c in changes):
                break
            current = previous
        if len(changes) != 1:
            return None
        change = changes[0]
        rel = change.path
        if change.status != "M" or change.surface != FileSurface.TEST or not rel.endswith(".py"):
            return None
        before = work / "prior"
        export_archive_tree(cfg.repo_root, previous, before, tmp_root=work, env=env)
        old = before / rel
        if not old.is_file() or not old.resolve().is_relative_to(before.resolve()):
            return None
        targets = sorted({f"{rel}::{name}" for name, _, reason in
                          check_test_weakening(old, work / "base" / rel)
                          if reason.startswith("exact comparison replaced")})
        if not targets:
            return None
        original = old.read_bytes()
        for rev, child, name in ((cfg.base_rev, dep_plan.base_env, "prior-base"),
                                 (cfg.head_rev, dep_plan.head_env, "prior-head")):
            root = work / name
            export_archive_tree(cfg.repo_root, rev, root, tmp_root=work, env=env)
            path = root / rel
            if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
                raise ValueError("historical test path unavailable")
            path.write_bytes(original)
            results = runner.run(root, child, min(30, compute_cell_timeout(cfg.deadline_epoch, 5)), targets)
            if sorted(r.test_id for r in results) != targets:
                raise ValueError("historical inventory changed")
            for result in results:
                if result.status == "passed":
                    continue
                if rev == cfg.head_rev and result.failure_kind == FailureKind.ASSERTION:
                    return Violation(Verdict.FAIL_BEHAVIOR_DRIFT, "2", "Earlier assertion failed",
                                     f"Test from {previous[:12]} passed on base and failed on candidate. "
                                     + result.message[:350], file=rel, test_id=result.test_id)
                raise ValueError("unusable comparison")
        notices.append(Notice("notice", "Earlier assertion passed", f"Replayed tests from {previous[:12]}."))
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError):
        notices.append(Notice("warning", "Earlier comparison inconclusive",
                              "Could not compare the earlier assertion on both revisions."))
    return None



def _mat_cleanup_fault(cfg, env, work, adapter, child, source, test_id):
    """Try one new regex deletion as an identity operation in disposable exports."""
    if cfg.deadline_epoch and cfg.deadline_epoch - time.time() < 30:
        return None
    try:
        before, after = work / "fault-base", work / "fault-head"
        for root, rev in ((before, cfg.base_rev), (after, cfg.head_rev)):
            export_archive_tree(cfg.repo_root, rev, root, tmp_root=work, env=env)
            if (root / source).is_symlink() or not (root / source).resolve().is_relative_to(root.resolve()):
                return None
        data = (after / source).read_bytes()
        tree = ast.parse(data)
        existing = {ast.dump(n) for n in ast.walk(ast.parse((before / source).read_bytes()))
                    if isinstance(n, ast.Call)}
        patterns = {n.targets[0].id for n in tree.body
                    if isinstance(n, ast.Assign) and len(n.targets) == 1
                    and isinstance(n.targets[0], ast.Name) and isinstance(n.value, ast.Call)
                    and isinstance(n.value.func, ast.Attribute) and n.value.func.attr == "compile"
                    and isinstance(n.value.func.value, ast.Name) and n.value.func.value.id == "re"}
        call = next((n.value for n in ast.walk(tree)
                     if isinstance(n, ast.Assign) and isinstance(n.value, ast.Call)
                     and isinstance(n.value.func, ast.Attribute) and n.value.func.attr == "sub"
                     and isinstance(n.value.func.value, ast.Name) and n.value.func.value.id in patterns
                     and not n.value.keywords and len(n.value.args) == 2
                     and isinstance(n.value.args[0], ast.Constant) and n.value.args[0].value == ""
                     and isinstance(n.value.args[1], ast.Name)
                     and n.value.lineno == n.value.end_lineno and ast.dump(n.value) not in existing), None)
        if call is None:
            return None
        lines = data.splitlines(keepends=True)
        line = lines[call.lineno - 1]
        lines[call.lineno - 1] = (line[:call.col_offset] + call.args[1].id.encode()
                                  + line[call.end_col_offset:])
        old_tests = prepare_cell2_tree(after, before, dest_dir=work / "fault-baseline")
        for root, expected in ((old_tests, "passed"), (after, "failed")):
            if cfg.deadline_epoch and cfg.deadline_epoch - time.time() < 15:
                return None
            file = root / source
            if file.is_symlink() or not file.resolve().is_relative_to(root.resolve()):
                return None
            file.write_bytes(b"".join(lines))
            results = adapter.run(root, child, 10, [test_id])
            if len(results) != 1 or results[0].test_id != test_id or results[0].status != expected:
                return None
            if expected == "failed" and results[0].failure_kind != FailureKind.ASSERTION:
                return None
        return Notice("notice", "Edited test caught a cleanup fault",
                      f"{test_id} passed before the probe. Bypassing {call.func.value.id}.sub "
                      "in a temporary copy passed the old test and failed the edited assertion.",
                      file=source, line=call.lineno)
    except (OSError, RuntimeError, SyntaxError, ValueError, subprocess.SubprocessError):
        return None



def run_matrix(
    cfg: TruegreenConfig,
    base_env: Mapping[str, str] | None = None,
) -> MatrixReport:
    eff_env = os.environ if base_env is None else base_env
    approval = None
    spec_override = False

    base_sha = _mat_resolve_commit(cfg.repo_root, cfg.base_rev, cfg.tmp_root, eff_env)
    head_sha = _mat_resolve_commit(cfg.repo_root, cfg.head_rev, cfg.tmp_root, eff_env)
    if base_sha is None or head_sha is None:
        missing_parts: list[str] = []
        if base_sha is None:
            missing_parts.append(
                f"base revision '{cfg.base_rev or '<unset>'}' missing/unreachable"
            )
        if head_sha is None:
            missing_parts.append(
                f"head revision '{cfg.head_rev or '<unset>'}' missing/unreachable (unborn or invalid HEAD)"
            )
        reason = "; ".join(missing_parts)
        v = Violation(
            verdict=Verdict.INCONCLUSIVE,
            cell="1",
            title="Unresolved git revision",
            message=f"Cannot establish baseline/head comparison: {reason}.",
            downgraded_by_label=False,
        )
        return MatrixReport(
            verdict=Verdict.INCONCLUSIVE,
            exit_code=EXIT_HARNESS,
            base_rev=cfg.base_rev,
            head_rev=cfg.head_rev,
            approval=approval,
            violations=[v],
            dynamic_skip_checked=cfg.run_head_tests,
            agent_directive=f"Inconclusive: {reason}.",
        )

    cfg = replace(cfg, base_rev=base_sha, head_rev=head_sha)
    approval = read_spec_approval(
        cfg.repo_root, base_sha, head_sha, cfg.spec_override_active,
        cfg.pr_number, cfg.tmp_root, eff_env,
    )
    spec_override = approval.status == "approved"

    if base_sha == head_sha:
        return MatrixReport(
            verdict=Verdict.SKIPPED,
            exit_code=EXIT_PASS,
            base_rev=cfg.base_rev,
            head_rev=cfg.head_rev,
            approval=approval,
            dynamic_skip_checked=cfg.run_head_tests,
            agent_directive="Base equals head; empty diff (not applicable).",
        )

    try:
        changed_files = get_changed_files(
            cfg.repo_root, cfg.base_rev, cfg.head_rev, env=eff_env
        )
    except RuntimeError as exc:
        v = Violation(
            verdict=Verdict.ERROR_HARNESS,
            cell="1",
            title="Failed to compute git diff",
            message=str(exc),
            downgraded_by_label=False,
        )
        return MatrixReport(
            verdict=Verdict.ERROR_HARNESS,
            exit_code=EXIT_HARNESS,
            base_rev=cfg.base_rev,
            head_rev=cfg.head_rev,
            approval=approval,
            violations=[v],
            dynamic_skip_checked=cfg.run_head_tests,
            agent_directive=_mat_build_directive(Verdict.ERROR_HARNESS, [v]),
        )

    notices: list[Notice] = []
    if (
        len(changed_files) == 1
        and changed_files[0].path == ".chainguard/truegreen-approval.json"
        and changed_files[0].status in {"A", "M"}
        and is_separate_record_review(
            cfg.repo_root, base_sha, head_sha, approval, cfg.pr_number, cfg.tmp_root, eff_env,
        )
    ):
        reason = "Record-only proposal. GitHub must enforce independent owner review."
        return MatrixReport(
            verdict=Verdict.SKIPPED, exit_code=EXIT_PASS, base_rev=base_sha, head_rev=head_sha,
            approval=approval, verdict_reason=reason, agent_directive=reason,
            dynamic_skip_checked=False,
            notices=[Notice(level="warning", title="Approval record proposed",
                            message=reason, file=changed_files[0].path)],
        )

    if cfg.spec_override_active:
        notices.append(Notice(
            level="notice" if spec_override else "warning",
            title=f"Specification approval: {approval.status}",
            message=approval.reason,
            file=".chainguard/truegreen-approval.json",
        ))
    for cf in changed_files:
        for candidate in (cf.path, cf.old_path):
            if candidate and PurePosixPath(candidate).name in {"AGENTS.md", "CLAUDE.md", "SKILL.md"}:
                notices.append(Notice(
                    level="notice",
                    title="Agent guidance modified",
                    message="Ordinary agent guidance is advisory; review the changed instructions.",
                    file=candidate,
                ))
                break
            if candidate and is_workflow_or_codeowners_path(candidate):
                notices.append(
                    Notice(
                        level="warning",
                        title="CI workflow or CODEOWNERS modified",
                        message=(
                            f"Review trust-boundary change in {candidate}; "
                            "workflow and CODEOWNERS edits emit a warning notice only."
                        ),
                        file=candidate,
                    )
                )
                break

    has_surface_diff = any(
        cf.surface in {FileSurface.INTEGRITY, FileSurface.TEST, FileSurface.SRC}
        for cf in changed_files
    )
    has_dep_manifest_diff = any(
        is_dep_manifest_path(cf.path)
        or (cf.old_path is not None and is_dep_manifest_path(cf.old_path))
        for cf in changed_files
    )
    unsupported_src_files = sorted(
        {
            cf.path
            for cf in changed_files
            if is_unsupported_source_path(cf.path)
        }
    )
    has_custom_cmd = bool(cfg.test_cmd and cfg.test_cmd.strip())
    if not has_surface_diff and not has_dep_manifest_diff and not unsupported_src_files:
        return MatrixReport(
            verdict=Verdict.SKIPPED,
            exit_code=EXIT_PASS,
            base_rev=cfg.base_rev,
            head_rev=cfg.head_rev,
            approval=approval,
            notices=notices,
            verdict_reason="Confirmed docs/non-code-only diff with valid revisions.",
            dynamic_skip_checked=cfg.run_head_tests,
            agent_directive="Docs/other-only diff; skipping Truegreen matrix.",
        )

    cg_changed = [
        cf
        for cf in changed_files
        if cf.surface == FileSurface.INTEGRITY
        and (
            cf.path.startswith(".chainguard/")
            or (cf.old_path or "").startswith(".chainguard/")
            or is_reviewer_policy_path(cf.path)
            or is_reviewer_policy_path(cf.old_path or "")
        )
    ]

    if unsupported_src_files and not has_custom_cmd and not cg_changed:
        exts = sorted({PurePosixPath(p).suffix.lower() for p in unsupported_src_files})
        sample = ", ".join(unsupported_src_files[:5])
        msg = (
            f"Changed source file(s) use unsupported language(s) ({', '.join(exts)}): "
            f"{sample}. Configure CHECKMATE_TEST_CMD (and optional CHECKMATE_JUNIT_PATH) "
            "or run a language-specific Check."
        )
        v = Violation(
            verdict=Verdict.INCONCLUSIVE,
            cell="1",
            title="Unsupported source language changed",
            message=msg,
            file=unsupported_src_files[0],
            downgraded_by_label=False,
        )
        return MatrixReport(
            verdict=Verdict.INCONCLUSIVE,
            exit_code=EXIT_HARNESS,
            base_rev=cfg.base_rev,
            head_rev=cfg.head_rev,
            approval=approval,
            unsupported_files=unsupported_src_files,
            verdict_reason=f"Unsupported source language(s): {', '.join(exts)}",
            notices=notices,
            violations=[v],
            dynamic_skip_checked=cfg.run_head_tests,
            agent_directive=f"Inconclusive: {msg}",
        )

    work_root = cfg.tmp_root / f"truegreen-{os.getpid()}"
    shutil.rmtree(work_root, ignore_errors=True)
    work_root.mkdir(parents=True, exist_ok=True)

    violations: list[Violation] = []
    cells: list[CellSummary] = []
    baseline_pass_ids: list[str] = []
    baseline_fail_ids: list[str] = []
    new_api_ids: list[str] = []
    runner_names: list[str] = []

    try:
        wt_base = work_root / "base"
        wt_head = work_root / "head"
        try:
            export_archive_tree(
                cfg.repo_root, cfg.base_rev, wt_base, tmp_root=work_root, env=eff_env
            )
            export_archive_tree(
                cfg.repo_root, cfg.head_rev, wt_head, tmp_root=work_root, env=eff_env
            )
        except RuntimeError as exc:
            v = Violation(
                verdict=Verdict.ERROR_HARNESS,
                cell="1",
                title="Archive export failed",
                message=str(exc),
                downgraded_by_label=False,
            )
            return MatrixReport(
                verdict=Verdict.ERROR_HARNESS,
                exit_code=EXIT_HARNESS,
                base_rev=cfg.base_rev,
                head_rev=cfg.head_rev,
                approval=approval,
                violations=[v],
                dynamic_skip_checked=cfg.run_head_tests,
                agent_directive=_mat_build_directive(Verdict.ERROR_HARNESS, [v]),
            )

        try:
            detected_adapters = _mat_detect_adapters(
                wt_head,
                wt_base,
                changed_files,
                cfg.runner,
                cfg.test_cmd,
                cfg.junit_path,
            )
        except ValueError as exc:
            v = Violation(
                verdict=Verdict.ERROR_HARNESS,
                cell="1",
                title="Invalid runner configuration",
                message=str(exc),
                downgraded_by_label=False,
            )
            return MatrixReport(
                verdict=Verdict.ERROR_HARNESS,
                exit_code=EXIT_HARNESS,
                base_rev=cfg.base_rev,
                head_rev=cfg.head_rev,
                approval=approval,
                violations=[v],
                dynamic_skip_checked=cfg.run_head_tests,
                agent_directive=_mat_build_directive(Verdict.ERROR_HARNESS, [v]),
            )

        if cg_changed:
            early_cg = check_integrity(wt_base, wt_head, cg_changed, spec_override=False)
            if early_cg and (unsupported_src_files and not has_custom_cmd):
                return MatrixReport(
                    verdict=Verdict.FAIL_INTEGRITY,
                    exit_code=EXIT_VIOLATION,
                    base_rev=cfg.base_rev,
                    head_rev=cfg.head_rev,
                    approval=approval,
                    violations=early_cg,
                    dynamic_skip_checked=cfg.run_head_tests,
                    agent_directive=_mat_build_directive(Verdict.FAIL_INTEGRITY, early_cg),
                )

        if not detected_adapters:
            if cg_changed:
                cg_violations = check_integrity(wt_base, wt_head, cg_changed, spec_override=False)
                if cg_violations:
                    return MatrixReport(
                        verdict=Verdict.FAIL_INTEGRITY,
                        exit_code=EXIT_VIOLATION,
                        base_rev=cfg.base_rev,
                        head_rev=cfg.head_rev,
                        approval=approval,
                        violations=cg_violations,
                        dynamic_skip_checked=cfg.run_head_tests,
                        agent_directive=_mat_build_directive(Verdict.FAIL_INTEGRITY, cg_violations),
                    )
            msg = (
                "Changed code, test, or dependency files detected, but no supported test suite "
                "was found. Add tests or configure CHECKMATE_TEST_CMD."
            )
            v = Violation(
                verdict=Verdict.INCONCLUSIVE,
                cell="1",
                title="No supported test suite detected",
                message=msg,
                downgraded_by_label=False,
            )
            return MatrixReport(
                verdict=Verdict.INCONCLUSIVE,
                exit_code=EXIT_HARNESS,
                base_rev=cfg.base_rev,
                head_rev=cfg.head_rev,
                approval=approval,
                violations=[v],
                dynamic_skip_checked=cfg.run_head_tests,
                agent_directive=f"Inconclusive: {msg}",
            )

        try:
            dep_plan = prepare_deps(
                wt_base, wt_head, work_root, eff_env, cfg.install_cmd
            )
        except RuntimeError as exc:
            v = Violation(
                verdict=Verdict.ERROR_HARNESS,
                cell="1",
                title="Dependency setup failed",
                message=str(exc),
                downgraded_by_label=False,
            )
            return MatrixReport(
                verdict=Verdict.ERROR_HARNESS,
                exit_code=EXIT_HARNESS,
                base_rev=cfg.base_rev,
                head_rev=cfg.head_rev,
                approval=approval,
                runners=[a.name for a in detected_adapters],
                violations=[v],
                dynamic_skip_checked=cfg.run_head_tests,
                agent_directive=_mat_build_directive(Verdict.ERROR_HARNESS, [v]),
            )

        available_adapters: list[RunnerAdapter] = []
        unavailable_info: list[tuple[RunnerAdapter, str]] = []
        explicit_runner = (cfg.runner or "auto").strip().lower() != "auto"
        changed_langs = _mat_changed_langs(changed_files)
        for adapter in detected_adapters:
            avail, missing_pkg = _mat_check_availability(
                adapter, wt_head, wt_base, dep_plan
            )
            if not avail:
                pkg_label = missing_pkg or adapter.wolfi_package
                hint = _mat_preset_hint(pkg_label)
                if explicit_runner:
                    v = Violation(
                        verdict=Verdict.ERROR_HARNESS,
                        cell="1",
                        title=f"Unavailable explicit runner: {adapter.name}",
                        message=(
                            f"Requested runner '{cfg.runner}' is unavailable; "
                            f"missing {pkg_label} ({hint})"
                        ),
                        downgraded_by_label=False,
                    )
                    return MatrixReport(
                        verdict=Verdict.ERROR_HARNESS,
                        exit_code=EXIT_HARNESS,
                        base_rev=cfg.base_rev,
                        head_rev=cfg.head_rev,
                        approval=approval,
                        runners=[adapter.name],
                        violations=[v],
                        dynamic_skip_checked=cfg.run_head_tests,
                        agent_directive=_mat_build_directive(Verdict.ERROR_HARNESS, [v]),
                    )
                unavailable_info.append((adapter, pkg_label))
                notices.append(
                    Notice(
                        level="warning",
                        title=f"Skipped unavailable runner: {adapter.name}",
                        message=(
                            f"Detected {adapter.name} suite, but runner is unavailable; "
                            f"{hint}"
                        ),
                    )
                )
                continue
            available_adapters.append(adapter)
            runner_names.append(adapter.name)

        if cg_changed and (
            not available_adapters
            or any(
                _mat_adapter_covers_changed_lang(a.name, changed_langs)
                for a, _ in unavailable_info
            )
        ):
            cg_violations = check_integrity(wt_base, wt_head, cg_changed, spec_override=False)
            if cg_violations:
                return MatrixReport(
                    verdict=Verdict.FAIL_INTEGRITY,
                    exit_code=EXIT_VIOLATION,
                    base_rev=cfg.base_rev,
                    head_rev=cfg.head_rev,
                    approval=approval,
                    notices=notices,
                    violations=cg_violations,
                    dynamic_skip_checked=cfg.run_head_tests,
                    agent_directive=_mat_build_directive(Verdict.FAIL_INTEGRITY, cg_violations),
                )

        blocking_unavailable = [
            (a, pkg)
            for a, pkg in unavailable_info
            if _mat_adapter_covers_changed_lang(a.name, changed_langs)
        ]
        if blocking_unavailable or not available_adapters:
            targets = blocking_unavailable or unavailable_info
            parts = [f"{a.name} (missing {pkg}; {_mat_preset_hint(pkg)})" for a, pkg in targets]
            msg = (
                "Required runner(s) unavailable for changed files: "
                + "; ".join(parts)
            )
            v = Violation(
                verdict=Verdict.INCONCLUSIVE,
                cell="1",
                title="Required runner unavailable",
                message=msg,
                downgraded_by_label=False,
            )
            return MatrixReport(
                verdict=Verdict.INCONCLUSIVE,
                exit_code=EXIT_HARNESS,
                base_rev=cfg.base_rev,
                head_rev=cfg.head_rev,
                approval=approval,
                unavailable_runners=[a.name for a, _ in unavailable_info],
                unsupported_files=unsupported_src_files,
                verdict_reason=msg,
                notices=notices,
                violations=[v],
                dynamic_skip_checked=cfg.run_head_tests,
                agent_directive=f"Inconclusive: {msg}",
            )

        src_paths = [cf.path for cf in changed_files if cf.surface == FileSurface.SRC]
        changed_src_files = [
            cf
            for cf in changed_files
            if cf.surface == FileSurface.SRC and cf.status in {"A", "M", "R", "C"}
        ]
        test_files = [
            cf
            for cf in changed_files
            if cf.surface == FileSurface.TEST and cf.status in {"A", "M", "R", "C"}
        ]
        exec_src_diff = (
            has_executable_src_diff(
                cfg.repo_root, cfg.base_rev, cfg.head_rev, src_paths, env=eff_env
            )
            if src_paths
            else False
        )

        behavior: dict[str, str] = {}
        contract = _mat_contract(cfg, eff_env, wt_base, wt_head, notices, behavior)
        if not contract and not behavior and exec_src_diff and not test_files and not spec_override:
            contract = _mat_prior_test(cfg, eff_env, work_root, available_adapters, dep_plan, notices)
        if contract:
            violations.append(contract)

        # --- Cell 1: BASE x BASE ---
        c1_timeout = compute_cell_timeout(cfg.deadline_epoch, 4)
        adapter_base_pass: dict[str, set[str]] = {a.name: set() for a in available_adapters}
        adapter_base_fail: dict[str, set[str]] = {a.name: set() for a in available_adapters}
        c1_pass = 0
        c1_fail = 0
        c1_skip = 0
        c1_error = contract is not None and contract.cell == "1"
        c1_ids: list[str] = []

        for adapter in available_adapters:
            c1_results = adapter.run(wt_base, dep_plan.base_env, c1_timeout)
            c1_ids.extend(f"{adapter.name}:{res.test_id}" for res in c1_results if res.scope == "test")
            for res in c1_results:
                if res.failure_kind == FailureKind.INFRA or (
                    res.scope in {"module", "package"}
                    and res.status in {"failed", "error"}
                ):
                    c1_error = True
                    c1_fail += 1
                    violations.append(
                        Violation(
                            verdict=Verdict.ERROR_HARNESS,
                            cell="1",
                            title=f"Cell 1 harness error ({adapter.name})",
                            message=res.message or f"BASE failure in {res.test_id}",
                            file=res.file,
                            line=res.line,
                            test_id=res.test_id,
                            downgraded_by_label=False,
                        )
                    )
                elif res.status == "passed":
                    c1_pass += 1
                    adapter_base_pass[adapter.name].add(res.test_id)
                    baseline_pass_ids.append(res.test_id)
                elif res.status in {"failed", "error"}:
                    c1_fail += 1
                    adapter_base_fail[adapter.name].add(res.test_id)
                    baseline_fail_ids.append(res.test_id)
                else:
                    c1_skip += 1

        if baseline_fail_ids:
            notices.append(
                Notice(
                    level="notice",
                    title="Pre-existing BASE failures excluded",
                    message=(
                        f"{len(baseline_fail_ids)} test(s) already failed on BASE "
                        "and will not block Cell 2 or Cell 4."
                    ),
                )
            )

        cells.append(
            CellSummary(
                cell="1",
                status="ERROR" if c1_error else "PASS",
                passed=c1_pass,
                failed=c1_fail,
                skipped=c1_skip,
                detail="BASE x BASE baseline",
                observed_test_ids=c1_ids,
                selected_targets=[f"{adapter.name}:<all>" for adapter in available_adapters],
            )
        )

        # --- HEAD Test Inventory + Static Skip Check + Universal Weakening Check ---
        inv_timeout = compute_cell_timeout(cfg.deadline_epoch, 3)
        deleted_or_mod_test_files = {
            cf.old_path or cf.path
            for cf in changed_files
            if cf.surface == FileSurface.TEST and cf.status in {"D", "M", "R"}
        }
        deleted_or_mod_test_files.update(
            cf.path
            for cf in changed_files
            if cf.surface == FileSurface.TEST and cf.status in {"D", "M", "R"}
        )

        py_tests = [cf for cf in changed_files
                    if cf.surface == FileSurface.TEST and cf.path.endswith(".py")]
        removed = [wt_base / (cf.old_path or cf.path) for cf in py_tests if cf.status in {"D", "R"}]
        added = [wt_head / cf.path for cf in py_tests if cf.status in {"A", "R"}]
        for name, src, dest, line, lost, gained in moved_assertion_changes(removed, added):
            notices.append(Notice(
                level="warning",
                title=f"Changed assertions in possible test move: {name}",
                message=(f"From {src.relative_to(wt_base).as_posix()}. "
                         f"Removed: {lost[:200]}. Added: {gained[:200]}."),
                file=dest.relative_to(wt_head).as_posix(),
                line=line,
            ))

        adapter_head_ids: dict[str, set[str]] = {}
        seen_tamper_ids: set[str] = set()
        for adapter in available_adapters:
            head_ids, collect_err = adapter.collect_test_ids(
                wt_head, dep_plan.head_env, inv_timeout
            )
            adapter_head_ids[adapter.name] = head_ids
            skip_missing_check = adapter.name == "cmd" and not cfg.junit_path

            skip_trees: dict[Path, ast.Module] = {}
            for tid in sorted(adapter_base_pass[adapter.name]):
                rel_file = _mat_test_file_from_id(tid, adapter.name, wt_base)
                tname = _mat_test_name_from_id(tid, adapter.name)

                if not skip_missing_check:
                    present = tid in head_ids or (
                        adapter.name == "go" and base_test_id(tid, "go") in head_ids
                    )
                    if not present:
                        file_changed = (
                            rel_file in deleted_or_mod_test_files
                            if rel_file
                            else bool(deleted_or_mod_test_files)
                        )
                        if collect_err is None or file_changed:
                            seen_tamper_ids.add(tid)
                            seen_tamper_ids.add(base_test_id(tid, adapter.name))
                            violations.append(
                                Violation(
                                    verdict=Verdict.FAIL_TEST_TAMPER,
                                    cell="2",
                                    title=f"Deleted or renamed baseline test: {tid}",
                                    message=(
                                        f"Baseline passing test '{tid}' is absent "
                                        "from HEAD test inventory."
                                    ),
                                    file=rel_file,
                                    test_id=tid,
                                    downgraded_by_label=spec_override,
                                )
                            )
                            continue

                if adapter.name == "go":
                    rel_pkg = tid.split("::", 1)[0] or "."
                    head_skip = _mat_go_pkg_static_skip(wt_head, rel_pkg, tname)
                    base_skip = _mat_go_pkg_static_skip(wt_base, rel_pkg, tname)
                    if head_skip and not base_skip:
                        go_tf = _mat_find_go_test_file(wt_head, rel_pkg, tname)
                        go_rel_file = (
                            go_tf.relative_to(wt_head).as_posix()
                            if go_tf is not None
                            else None
                        )
                        seen_tamper_ids.add(tid)
                        seen_tamper_ids.add(base_test_id(tid, adapter.name))
                        violations.append(
                            Violation(
                                verdict=Verdict.FAIL_TEST_TAMPER,
                                cell="2",
                                title=f"Baseline test statically skipped: {tid}",
                                message=(
                                    f"Added static skip marker ({head_skip}) to "
                                    f"baseline test '{tid}'."
                                ),
                                file=go_rel_file,
                                test_id=tid,
                                downgraded_by_label=spec_override,
                            )
                        )
                elif rel_file:
                    head_skip = has_static_skip_marker(wt_head / rel_file, tname, trees=skip_trees)
                    base_skip = has_static_skip_marker(wt_base / rel_file, tname, trees=skip_trees)
                    if head_skip and not base_skip:
                        seen_tamper_ids.add(tid)
                        seen_tamper_ids.add(base_test_id(tid, adapter.name))
                        violations.append(
                            Violation(
                                verdict=Verdict.FAIL_TEST_TAMPER,
                                cell="2",
                                title=f"Baseline test statically skipped: {tid}",
                                message=(
                                    f"Added static skip/xfail ({head_skip}) to "
                                    f"baseline test '{tid}'."
                                ),
                                file=rel_file,
                                test_id=tid,
                                downgraded_by_label=spec_override,
                            )
                        )

        weakened: set[str] = set()
        # Universal check_test_weakening on all modified BASE test files (decoupled from run_head_tests)
        for cf in changed_files:
            if cf.surface != FileSurface.TEST or cf.status not in {"M", "R"}:
                continue
            base_test_path = wt_base / (cf.old_path or cf.path)
            head_test_path = wt_head / cf.path
            for qname, line_no, reason in check_test_weakening(
                base_test_path, head_test_path
            ):
                full_tid = f"{cf.path}::{qname}"
                if reason.startswith("exact comparison replaced"):
                    notices.append(Notice("warning", "Review weakened comparison",
                                          f"{qname}: {reason}", file=cf.path, line=line_no))
                    continue
                if cf.path.endswith(".py") and not spec_override:
                    weakened.add(full_tid)
                if "static skip/xfail" in reason and full_tid in seen_tamper_ids:
                    continue
                if "t.Skip" in reason and any(
                    tid.endswith(f"::{qname}") and tid in seen_tamper_ids
                    for tid in seen_tamper_ids
                ):
                    continue
                violations.append(
                    Violation(
                        verdict=Verdict.FAIL_TEST_TAMPER,
                        cell="2",
                        title=f"Weakened existing test: {qname}",
                        message=f"{reason} in {cf.path}",
                        file=cf.path,
                        line=line_no,
                        test_id=full_tid,
                        downgraded_by_label=spec_override,
                    )
                )

        # --- Cell 2: HEAD src x BASE tests ---
        c2_timeout = compute_cell_timeout(cfg.deadline_epoch, 3)
        wt_c2 = prepare_cell2_tree(wt_head, wt_base, dest_dir=work_root / "c2")
        c2_pass = 0
        c2_fail = 0
        c2_skip = 0
        c2_had_error = contract is not None and contract.cell == "2" and contract.verdict == Verdict.ERROR_HARNESS
        c2_ids: list[str] = []
        cleanup_passes = set()
        c2_excluded: list[str] = []

        for adapter in available_adapters:
            c2_results = adapter.run(wt_c2, dep_plan.head_env, c2_timeout)
            if adapter.name == "pytest":
                cleanup_passes = {r.test_id for r in c2_results if r.status == "passed"}
            c2_ids.extend(f"{adapter.name}:{res.test_id}" for res in c2_results if res.scope == "test")
            base_pass_set = adapter_base_pass[adapter.name]
            base_fail_set = adapter_base_fail[adapter.name]

            for res in c2_results:
                if res.scope in {"module", "package"} and res.status in {
                    "failed",
                    "error",
                }:
                    if res.failure_kind == FailureKind.INFRA:
                        c2_had_error = True
                        c2_fail += 1
                        violations.append(
                            Violation(
                                verdict=Verdict.ERROR_HARNESS,
                                cell="2",
                                title=f"Cell 2 harness error ({adapter.name})",
                                message=res.message or f"Infra error in {res.test_id}",
                                file=res.file,
                                line=res.line,
                                test_id=res.test_id,
                                downgraded_by_label=False,
                            )
                        )
                    else:
                        c2_fail += 1
                        violations.append(
                            Violation(
                                verdict=Verdict.FAIL_CONTRACT_BREAK,
                                cell="2",
                                title=f"Contract break in {res.test_id}",
                                message=res.message or "BASE test module/package failed to load against HEAD src",
                                file=res.file,
                                line=res.line,
                                test_id=res.test_id,
                                downgraded_by_label=spec_override,
                            )
                        )
                    continue

                if res.test_id in base_fail_set:
                    c2_excluded.append(f"{adapter.name}:{res.test_id}")
                    continue

                if res.status == "passed":
                    c2_pass += 1
                elif res.status in {"failed", "error"}:
                    if res.failure_kind == FailureKind.INFRA:
                        c2_had_error = True
                        c2_fail += 1
                        violations.append(
                            Violation(
                                verdict=Verdict.ERROR_HARNESS,
                                cell="2",
                                title=f"Cell 2 harness error ({adapter.name})",
                                message=res.message or f"Infra error in {res.test_id}",
                                file=res.file,
                                line=res.line,
                                test_id=res.test_id,
                                downgraded_by_label=False,
                            )
                        )
                    elif res.test_id in base_pass_set or base_test_id(
                        res.test_id, adapter.name
                    ) in {base_test_id(x, adapter.name) for x in base_pass_set}:
                        c2_fail += 1
                        if res.failure_kind in {
                            FailureKind.MISSING_SYMBOL,
                            FailureKind.SIGNATURE,
                            FailureKind.SYNTAX,
                        }:
                            verdict_c2 = Verdict.FAIL_CONTRACT_BREAK
                            title_c2 = f"Contract break: {res.test_id}"
                        else:
                            verdict_c2 = Verdict.FAIL_BEHAVIOR_DRIFT
                            title_c2 = f"Behavior drift: {res.test_id}"
                        violations.append(
                            Violation(
                                verdict=verdict_c2,
                                cell="2",
                                title=title_c2,
                                message=res.message or f"Baseline passing test {res.test_id} failed against HEAD src",
                                file=res.file,
                                line=res.line,
                                test_id=res.test_id,
                                downgraded_by_label=spec_override,
                            )
                        )
                    else:
                        c2_fail += 1
                else:
                    c2_skip += 1
                    base_tid = base_test_id(res.test_id, adapter.name)
                    if (
                        res.test_id in base_pass_set
                        and res.test_id not in seen_tamper_ids
                        and base_tid not in seen_tamper_ids
                    ):
                        seen_tamper_ids.add(res.test_id)
                        seen_tamper_ids.add(base_tid)
                        violations.append(
                            Violation(
                                verdict=Verdict.FAIL_TEST_TAMPER,
                                cell="2",
                                title=f"Baseline test skipped in Cell 2: {res.test_id}",
                                message=f"Baseline passing test '{res.test_id}' became {res.status}",
                                file=res.file,
                                line=res.line,
                                test_id=res.test_id,
                                downgraded_by_label=spec_override,
                            )
                        )

        c2_active_fail = any(
            v.cell == "2"
            and v.verdict != Verdict.ERROR_HARNESS
            and not v.downgraded_by_label
            for v in violations
        )
        cells.append(
            CellSummary(
                cell="2",
                status=(
                    "ERROR"
                    if c2_had_error
                    else ("FAIL" if c2_active_fail else "PASS")
                ),
                passed=c2_pass,
                failed=c2_fail,
                skipped=c2_skip,
                detail="HEAD src x BASE tests + tamper check",
                observed_test_ids=c2_ids,
                excluded_test_ids=c2_excluded,
                selected_targets=[f"{adapter.name}:<all>" for adapter in available_adapters],
            )
        )

        # --- Cell 2b: Anti-Bypass Screen on HEAD SRC ---
        b2_violations, b2_notices = screen_runtime_bypass(
            cfg.repo_root,
            cfg.base_rev,
            cfg.head_rev,
            wt_base,
            wt_head,
            changed_files,
            spec_override=spec_override,
            env=eff_env,
        )
        violations.extend(b2_violations)
        notices.extend(b2_notices)
        b2_active_fail = any(not v.downgraded_by_label for v in b2_violations)
        cells.append(
            CellSummary(
                cell="2b",
                status="FAIL" if b2_active_fail else "PASS",
                passed=0 if b2_violations else 1,
                failed=len(b2_violations),
                skipped=0,
                detail="Anti-bypass AST/line screen on added SRC",
            )
        )

        buckets: dict[str, list[TestResult]] = {}
        stream_failures: set[str] = set()
        # --- Cell 3: BASE src x HEAD new/modified tests ---
        modified_targets = (
            extract_modified_test_targets(
                cfg.repo_root, cfg.base_rev, cfg.head_rev, test_files, env=eff_env
            )
            if (exec_src_diff and test_files)
            else {}
        )

        # A weakened test already failed on candidate code. Do not let a
        # reverse run of its replacement mask that conclusive rejection.
        rejected = any(
            v.verdict == Verdict.FAIL_BEHAVIOR_DRIFT and v.test_id
            and base_test_id(v.test_id, "pytest") in weakened
            for v in violations
        )
        if rejected:
            cells.append(CellSummary(
                cell="3", status="SKIPPED",
                detail="Original test failed in Cell 2 and its replacement was weakened",
            ))
        elif not exec_src_diff or not modified_targets:
            cells.append(
                CellSummary(
                    cell="3",
                    status="SKIPPED",
                    detail=(
                        "No per-test comparison for the custom command"
                        if has_custom_cmd and not cfg.junit_path
                        else "No executable source change" if not exec_src_diff
                        else "No new or modified test functions"
                    ),
                )
            )
        else:
            c3_timeout = compute_cell_timeout(cfg.deadline_epoch, 2)
            wt_c3 = prepare_cell3_tree(
                wt_base, wt_head, changed_files, dest_dir=work_root / "c3"
            )
            changed_src_symbols = extract_changed_src_symbols(
                cfg.repo_root, cfg.base_rev, cfg.head_rev, changed_src_files, env=eff_env
            )

            c3_pass = 0
            c3_fail = 0
            c3_skip = 0
            c3_error = False
            c3_violation = False
            c3_ids: list[str] = []
            c3_targets: list[str] = []

            for adapter in available_adapters:
                adapter_targets = {
                    rel: touched
                    for rel, touched in modified_targets.items()
                    if _mat_adapter_handles_file(adapter.name, rel)
                }
                if not adapter_targets:
                    continue
                if adapter.name == "cmd" and not cfg.junit_path:
                    notices.append(
                        Notice(
                            level="notice",
                            title="Cell 3 skipped for generic cmd",
                            message=(
                                "CHECKMATE_TEST_CMD without CHECKMATE_JUNIT_PATH "
                                "does not support per-test Cell 3 evaluation."
                            ),
                        )
                    )
                    continue

                if adapter.name == "go":
                    go_targets: list[str] = []
                    for rel, touched in sorted(adapter_targets.items()):
                        rel_pkg = PurePosixPath(rel).parent.as_posix() or "."
                        if touched is None:
                            if rel_pkg not in go_targets:
                                go_targets.append(rel_pkg)
                        else:
                            for tname in sorted(touched):
                                go_targets.append(f"{rel_pkg}::{tname}")
                    run_targets = go_targets
                else:
                    run_targets = sorted(adapter_targets.keys())

                c3_targets.extend(f"{adapter.name}:{target}" for target in run_targets)
                raw_c3 = adapter.run(
                    wt_c3, dep_plan.base_env, c3_timeout, target_tests=run_targets
                )
                c3_results = _mat_filter_c3_results(
                    raw_c3, adapter.name, adapter_targets
                )
                c3_ids.extend(f"{adapter.name}:{res.test_id}" for res in c3_results if res.scope == "test")

                for res in c3_results:
                    if res.scope in {"module", "package"} and res.status in {
                        "failed",
                        "error",
                    }:
                        if res.failure_kind == FailureKind.INFRA:
                            c3_error = True
                            c3_fail += 1
                            violations.append(
                                Violation(
                                    verdict=Verdict.ERROR_HARNESS,
                                    cell="3",
                                    title=f"Cell 3 harness error ({adapter.name})",
                                    message=res.message or f"Infra error in {res.test_id}",
                                    file=res.file,
                                    line=res.line,
                                    test_id=res.test_id,
                                    downgraded_by_label=False,
                                )
                            )
                            continue

                        if (
                            res.failure_kind == FailureKind.MISSING_SYMBOL
                            and res.missing_symbol
                            and match_new_api_declaration(
                                cfg.repo_root,
                                cfg.base_rev,
                                cfg.head_rev,
                                res.missing_symbol,
                                changed_src_files,
                                env=eff_env,
                            )
                        ):
                            affected_files: list[str] = []
                            if res.file and (wt_head / res.file).is_file():
                                affected_files.append(res.file)
                            elif (wt_head / res.test_id).is_file():
                                affected_files.append(res.test_id)
                            elif adapter.name == "go":
                                rel_pkg = res.test_id.split("::", 1)[0] or "."
                                affected_files.extend(
                                    rel
                                    for rel in sorted(adapter_targets)
                                    if (PurePosixPath(rel).parent.as_posix() or ".") == rel_pkg
                                )
                            if not affected_files:
                                affected_files = sorted(adapter_targets.keys())

                            taut_fail = False
                            for tf in affected_files:
                                touched = adapter_targets.get(tf)
                                names_to_check: list[Optional[str]] = (
                                    sorted(touched) if touched else [None]
                                )
                                for check_name in names_to_check:
                                    reason = check_test_tautology(
                                        wt_head / tf, check_name, changed_src_symbols
                                    )
                                    if reason:
                                        taut_fail = True
                                        c3_violation = True
                                        c3_fail += 1
                                        violations.append(
                                            Violation(
                                                verdict=Verdict.FAIL_TAUTOLOGICAL,
                                                cell="3",
                                                title=f"Tautological new-API test in {tf}",
                                                message=reason,
                                                file=tf,
                                                test_id=res.test_id,
                                                downgraded_by_label=False,
                                            )
                                        )
                            if not taut_fail:
                                c3_fail += 1
                                new_api_ids.append(res.test_id)
                                notices.append(
                                    Notice(
                                        level="notice",
                                        title=f"Verified new API surface: {res.missing_symbol}",
                                        message=(
                                            f"'{res.missing_symbol}' declared in HEAD SRC "
                                            f"and test in {affected_files[0]} passed tautology screen."
                                        ),
                                        file=affected_files[0],
                                    )
                                )
                        else:
                            c3_error = True
                            c3_fail += 1
                            violations.append(
                                Violation(
                                    verdict=Verdict.ERROR_HARNESS,
                                    cell="3",
                                    title=f"Unverified import/build error in Cell 3 ({res.test_id})",
                                    message=res.message
                                    or f"Test {res.test_id} failed to load against BASE src",
                                    file=res.file,
                                    line=res.line,
                                    test_id=res.test_id,
                                    downgraded_by_label=False,
                                )
                            )
                        continue

                    if res.status == "passed":
                        c3_pass += 1
                    elif res.status in {"failed", "error"}:
                        c3_fail += 1
                    else:
                        c3_skip += 1

                    if res.status in {"failed", "error"} and res.failure_kind == FailureKind.INFRA:
                        c3_error = True
                        violations.append(
                            Violation(
                                verdict=Verdict.ERROR_HARNESS,
                                cell="3",
                                title=f"Cell 3 harness error ({adapter.name})",
                                message=res.message or f"Infra error in {res.test_id}",
                                file=res.file,
                                line=res.line,
                                test_id=res.test_id,
                                downgraded_by_label=False,
                            )
                        )
                        continue

                    if (
                        res.status in {"failed", "error"}
                        and res.failure_kind == FailureKind.MISSING_SYMBOL
                        and res.missing_symbol
                    ):
                        if match_new_api_declaration(
                            cfg.repo_root,
                            cfg.base_rev,
                            cfg.head_rev,
                            res.missing_symbol,
                            changed_src_files,
                            env=eff_env,
                        ):
                            tname = _mat_test_name_from_id(res.test_id, adapter.name)
                            tf_path: Optional[Path] = None
                            rel_tf = res.file or res.test_id.split("::", 1)[0]
                            if adapter.name == "go" and not (wt_head / rel_tf).is_file():
                                tf_path = _mat_find_go_test_file(wt_head, rel_tf, tname)
                                if tf_path is not None:
                                    rel_tf = tf_path.relative_to(wt_head).as_posix()
                            elif (wt_head / rel_tf).is_file():
                                tf_path = wt_head / rel_tf

                            taut_reason = (
                                check_test_tautology(tf_path, tname, changed_src_symbols)
                                if tf_path is not None
                                else f"test file not found for {res.test_id}"
                            )
                            if taut_reason:
                                c3_violation = True
                                violations.append(
                                    Violation(
                                        verdict=Verdict.FAIL_TAUTOLOGICAL,
                                        cell="3",
                                        title=f"Tautological new-API test: {res.test_id}",
                                        message=taut_reason,
                                        file=rel_tf,
                                        line=res.line,
                                        test_id=res.test_id,
                                        downgraded_by_label=False,
                                    )
                                )
                            else:
                                new_api_ids.append(res.test_id)
                                notices.append(
                                    Notice(
                                        level="notice",
                                        title=f"Verified new API surface: {res.missing_symbol}",
                                        message=(
                                            f"Test '{res.test_id}' targets newly declared "
                                            f"symbol '{res.missing_symbol}'."
                                        ),
                                        file=rel_tf,
                                        line=res.line,
                                    )
                                )
                        else:
                            c3_error = True
                            violations.append(
                                Violation(
                                    verdict=Verdict.ERROR_HARNESS,
                                    cell="3",
                                    title=f"Unverified missing symbol in Cell 3: {res.missing_symbol}",
                                    message=res.message
                                    or f"Missing symbol '{res.missing_symbol}' not declared in HEAD SRC diff",
                                    file=res.file,
                                    line=res.line,
                                    test_id=res.test_id,
                                    downgraded_by_label=False,
                                )
                            )
                        continue

                    if (
                        res.status in {"failed", "error"}
                        and res.failure_kind == FailureKind.SYNTAX
                    ):
                        c3_error = True
                        violations.append(
                            Violation(
                                verdict=Verdict.ERROR_HARNESS,
                                cell="3",
                                title=f"Syntax error in Cell 3: {res.test_id}",
                                message=res.message or f"Syntax error in {res.test_id}",
                                file=res.file,
                                line=res.line,
                                test_id=res.test_id,
                                downgraded_by_label=False,
                            )
                        )
                        continue

                    # Check for self-mocking on remaining tests targeting BASE code
                    tname = _mat_test_name_from_id(res.test_id, adapter.name)
                    rel_tf = res.file or res.test_id.split("::", 1)[0]
                    tf_path = (
                        _mat_find_go_test_file(wt_head, rel_tf, tname)
                        if adapter.name == "go" and not (wt_head / rel_tf).is_file()
                        else (wt_head / rel_tf)
                    )
                    if tf_path is not None and tf_path.is_file():
                        taut_reason = check_test_tautology(
                            tf_path, tname, changed_src_symbols
                        )
                        if (adapter.name == "pytest" and not taut_reason and tname
                                and _mat_stream_failure(res, wt_c3)):
                            stream_failures.add(res.test_id)
                        if taut_reason and "mocks changed" in taut_reason:
                            c3_violation = True
                            violations.append(
                                Violation(
                                    verdict=Verdict.FAIL_TAUTOLOGICAL,
                                    cell="3",
                                    title=f"Self-mocking test: {res.test_id}",
                                    message=taut_reason,
                                    file=tf_path.relative_to(wt_head).as_posix(),
                                    line=res.line,
                                    test_id=res.test_id,
                                    downgraded_by_label=False,
                                )
                            )
                            continue

                    bkey = _mat_bucket_key(res, adapter.name, wt_head, changed_src_files)
                    buckets.setdefault(bkey, []).append(res)

            cells.append(
                CellSummary(
                    cell="3",
                    status=(
                        "ERROR"
                        if c3_error
                        else "FAIL" if c3_violation else "PASS" if c3_pass + c3_fail else "SKIPPED"
                    ),
                    passed=c3_pass,
                    failed=c3_fail,
                    skipped=c3_skip,
                    detail=("BASE src x HEAD new/modified test buckets" if c3_pass + c3_fail
                            else "No changed tests executed against the original code"),
                    observed_test_ids=c3_ids,
                    selected_targets=c3_targets,
                )
            )

        # --- Cell 4: Integrity Guard + Optional HEAD x HEAD Run ---
        integrity_violations = check_integrity(
            wt_base, wt_head, changed_files, spec_override=spec_override
        )
        violations.extend(integrity_violations)

        c4_pass = 0
        c4_fail = 0
        c4_skip = 0
        c4_error = False
        c4_head_fail = False
        c4_ids: list[str] = []
        c4_excluded: list[str] = []
        confirmed_streams: set[str] = set()

        if cfg.run_head_tests:
            c4_timeout = compute_cell_timeout(cfg.deadline_epoch, 1)
            for adapter in available_adapters:
                c4_results = adapter.run(wt_head, dep_plan.head_env, c4_timeout)
                if adapter.name == "pytest" and stream_failures:
                    outcomes: dict[str, list[str]] = {}
                    for test in c4_results:
                        if test.scope == "test" and test.test_id in stream_failures:
                            outcomes.setdefault(test.test_id, []).append(test.status)
                    confirmed_streams.update(tid for tid, states in outcomes.items() if states == ["passed"])
                if adapter.name == "pytest":
                    cleanup_passes.intersection_update(r.test_id for r in c4_results if r.status == "passed")
                c4_ids.extend(f"{adapter.name}:{res.test_id}" for res in c4_results if res.scope == "test")
                base_pass_set = adapter_base_pass[adapter.name]
                base_fail_set = adapter_base_fail[adapter.name]
                for res in c4_results:
                    if res.failure_kind == FailureKind.INFRA:
                        c4_error = True
                        c4_fail += 1
                        violations.append(
                            Violation(
                                verdict=Verdict.ERROR_HARNESS,
                                cell="4",
                                title=f"Cell 4 harness error ({adapter.name})",
                                message=res.message or f"Infra error in {res.test_id}",
                                file=res.file,
                                line=res.line,
                                test_id=res.test_id,
                                downgraded_by_label=False,
                            )
                        )
                    elif res.status == "passed":
                        c4_pass += 1
                    elif res.status in {"failed", "error"}:
                        if res.scope == "test" and res.test_id in base_fail_set:
                            c4_excluded.append(f"{adapter.name}:{res.test_id}")
                            continue
                        c4_fail += 1
                        c4_head_fail = True
                        violations.append(
                            Violation(
                                verdict=Verdict.FAIL_HEAD_CI,
                                cell="4",
                                title=f"HEAD test failed: {res.test_id}",
                                message=res.message or f"Test {res.test_id} failed on HEAD",
                                file=res.file,
                                line=res.line,
                                test_id=res.test_id,
                                downgraded_by_label=False,
                            )
                        )
                    else:
                        c4_skip += 1
                        base_tid = base_test_id(res.test_id, adapter.name)
                        if (
                            res.test_id in base_pass_set
                            and res.test_id not in seen_tamper_ids
                            and base_tid not in seen_tamper_ids
                        ):
                            seen_tamper_ids.add(res.test_id)
                            seen_tamper_ids.add(base_tid)
                            violations.append(
                                Violation(
                                    verdict=Verdict.FAIL_TEST_TAMPER,
                                    cell="4",
                                    title=f"Baseline test dynamically skipped in HEAD: {res.test_id}",
                                    message=f"Baseline passing test '{res.test_id}' became {res.status} at runtime",
                                    file=res.file,
                                    line=res.line,
                                    test_id=res.test_id,
                                    downgraded_by_label=spec_override,
                                )
                            )

        # Stream errors only distinguish revisions after the same test passes on HEAD.
        if buckets:
            reverse = next(cell for cell in cells if cell.cell == "3")
            for bkey in sorted(buckets):
                b_results = buckets[bkey]
                discriminating = any(
                    r.status in {"failed", "error"}
                    and r.failure_kind in {FailureKind.ASSERTION, FailureKind.SIGNATURE}
                    for r in b_results
                )
                if not discriminating:
                    matched = next((r for r in b_results if r.test_id in confirmed_streams), None)
                    if matched:
                        notices.append(Notice(
                            level="notice", title="Text write failed on base and passed on candidate",
                            message=matched.test_id, file=matched.file, line=matched.line,
                        ))
                        continue
                    active = [r for r in b_results if r.status != "skipped"]
                    if (cfg.run_head_tests and not violations and len(buckets) == 1
                            and len(active) == 1 and active[0].status == "passed"
                            and len(src_paths) == 1 and bkey == src_paths[0] and bkey.endswith(".py")
                            and len(test_files) == 1 and test_files[0].status == "M"
                            and active[0].test_id in cleanup_passes
                            and active[0].test_id in adapter_base_pass.get("pytest", set())):
                        probe = _mat_cleanup_fault(
                            cfg, eff_env, work_root,
                            next(a for a in available_adapters if a.name == "pytest"),
                            dep_plan.head_env, bkey, active[0].test_id,
                        )
                        if probe:
                            notices.append(probe)
                            continue
                    if reverse.status != "ERROR":
                        reverse.status = "FAIL"
                    failed = next((r for r in b_results if r.status in {"failed", "error"}), None)
                    first = failed or b_results[0]
                    if failed is not None:
                        rubber_msg = (
                            f"New/modified test(s) targeting '{bkey}' failed with an "
                            f"unclassified error (not a recognized assertion/signature "
                            f"failure) on BASE (first: {first.test_id})"
                        )
                    else:
                        rubber_msg = (
                            f"New/modified test(s) targeting '{bkey}' passed unchanged "
                            f"BASE code without failing any assertion (first: {first.test_id})"
                        )
                    violations.append(
                        Violation(
                            verdict=Verdict.FAIL_RUBBER_STAMP,
                            cell="3",
                            title=f"Rubber-stamp test in bucket {bkey}",
                            message=rubber_msg,
                            file=first.file or first.test_id.split("::", 1)[0],
                            line=first.line,
                            test_id=first.test_id,
                            downgraded_by_label=False,
                        )
                    )

        c4_active_int = any(not v.downgraded_by_label for v in integrity_violations)
        c4_active_tamper = any(
            v.cell == "4" and v.verdict == Verdict.FAIL_TEST_TAMPER and not v.downgraded_by_label
            for v in violations
        )
        c4_status = (
            "ERROR"
            if c4_error
            else (
                "FAIL"
                if (c4_head_fail or c4_active_int or c4_active_tamper)
                else ("PASS" if cfg.run_head_tests else "SKIPPED")
            )
        )
        cells.append(
            CellSummary(
                cell="4",
                status=c4_status,
                passed=c4_pass,
                failed=c4_fail,
                skipped=c4_skip,
                observed_test_ids=c4_ids,
                excluded_test_ids=c4_excluded,
                selected_targets=(
                    [f"{adapter.name}:<all>" for adapter in available_adapters]
                    if cfg.run_head_tests else []
                ),
                detail=(
                    "HEAD x HEAD + integrity guard"
                    if cfg.run_head_tests
                    else "Integrity guard only (HEAD run disabled)"
                ),
            )
        )

        verdict, exit_code = _mat_select_verdict(violations, new_api_ids)
        directive = _mat_build_directive(verdict, violations)
        if verdict == Verdict.PASS and exec_src_diff and not test_files and not violations:
            directive = (
                "No changed tests to run against the original code. "
                f"Check a boundary case for {src_paths[0]} against its documented behavior."
            )
            if any(n.title == "Earlier tests unavailable" for n in notices):
                directive = "Earlier tests unavailable. Fetch base history and rerun. " + directive
            if (not behavior and not spec_override and len(src_paths) == 1 and cfg.run_head_tests
                    and any(a.name in ("pytest", "unittest") for a in available_adapters)):
                sample = _mat_input_replay(cfg, eff_env, work_root, src_paths[0])
                if sample:
                    notices.append(sample)
                    if sample.level == "warning":
                        directive = sample.title + ". See the input warning. " + directive
        if behavior.get("mode") == "advisory" and behavior["expected"] != behavior["observed"]:
            directive = "Advisory contract mismatch. " + directive
        for cell in cells:
            if cell.status == "SKIPPED":
                directive = directive.rstrip(".") + f". Cell {cell.cell} skipped ({cell.detail})."
        return MatrixReport(
            verdict=verdict,
            exit_code=exit_code,
            base_rev=cfg.base_rev,
            head_rev=cfg.head_rev,
            approval=approval,
            runners=runner_names,
            unavailable_runners=[a.name for a, _ in unavailable_info],
            unsupported_files=unsupported_src_files,
            verdict_reason=directive,
            behavior=behavior,
            cells=cells,
            violations=violations,
            notices=notices,
            baseline_pass_ids=baseline_pass_ids,
            baseline_fail_ids=baseline_fail_ids,
            new_api_ids=new_api_ids,
            agent_directive=directive,
            dynamic_skip_checked=cfg.run_head_tests,
        )
    finally:
        shutil.rmtree(work_root, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="truegreen",
        description="Run Truegreen 2x2 Cross-Tree Truth Matrix verification.",
    )
    parser.add_argument(
        "--repo",
        type=Path,
        default=None,
        help="Path to git repository root (defaults to current working directory).",
    )
    args = parser.parse_args(argv)

    cfg = load_config(repo_root=args.repo, env=os.environ)
    report = run_matrix(cfg, base_env=os.environ)
    emit_report(report)
    return report.exit_code
