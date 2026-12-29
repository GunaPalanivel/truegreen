"""Node / JS / TS test runner adapter (vitest, jest, and node --test TAP v13)."""

from __future__ import annotations

import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tempfile
from typing import Any, Mapping, Optional

from ..git_ops import ChangedFile
from ..models import FailureKind, TestResult
from .base import _base_child_env, classify_failure_kind, normalize_test_id


_NODE_IGNORED_DIRS = frozenset({".git", "node_modules", "vendor", "dist", "build", ".next"})
_NODE_TEST_FILE_RE = re.compile(
    r"\.(?:test|spec)\.(?:js|jsx|ts|tsx|mjs|cjs)$"
)
_NODE_SRC_EXTS = frozenset({".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"})
_NODE_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")
_NODE_SUBTEST_RE = re.compile(r"^#\s*Subtest:\s*(.+)$")
_NODE_TAP_CASE_RE = re.compile(r"^(not\s+)?ok\s+(\d+)\s*(?:-\s*)?(.*)$")
_NODE_TAP_DIRECTIVE_RE = re.compile(r"^(.*?)\s+#\s*(SKIP|TODO)\b(.*)$", re.IGNORECASE)
_NODE_LOCATION_RE = re.compile(r"^(.*):(\d+):(\d+)$")
_NODE_TOOL_WORD_RE = {
    "vitest": re.compile(r"\bvitest\b"),
    "jest": re.compile(r"\bjest\b"),
}


def _node_tmp_root(env: Mapping[str, str]) -> Path:
    raw = (env.get("TMPDIR") or "").strip()
    if raw:
        p = Path(raw)
        if p.is_dir():
            return p
    return Path(tempfile.gettempdir())


def _node_find_executable(env: Mapping[str, str] | None) -> Optional[str]:
    if env is not None and "PATH" in env:
        path_val = env["PATH"]
        if not path_val:
            return None
        return shutil.which("node", path=path_val)
    return shutil.which("node")


def _node_is_test_rel_path(rel_posix: str) -> bool:
    p = PurePosixPath(rel_posix)
    if p.suffix not in _NODE_SRC_EXTS or rel_posix.endswith(".d.ts"):
        return False
    if _NODE_TEST_FILE_RE.search(p.name):
        return True
    return "__tests__" in p.parts


def _node_discover_test_files(wt_dir: Path) -> list[str]:
    if not wt_dir.is_dir():
        return []
    found: list[str] = []
    for root, dirs, files in os.walk(wt_dir):
        dirs[:] = sorted(d for d in dirs if d not in _NODE_IGNORED_DIRS)
        root_path = Path(root)
        for fname in sorted(files):
            rel = (root_path / fname).relative_to(wt_dir).as_posix()
            if _node_is_test_rel_path(rel):
                found.append(rel)
    return found


def _node_declared_tool(wt_dir: Path) -> Optional[str]:
    pkg_json = wt_dir / "package.json"
    if not pkg_json.is_file():
        return None
    try:
        data = json.loads(pkg_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None

    deps: dict[str, Any] = {}
    for key in ("dependencies", "devDependencies"):
        sec = data.get(key)
        if isinstance(sec, dict):
            deps.update(sec)

    scripts = data.get("scripts")
    test_script = (
        scripts.get("test", "")
        if isinstance(scripts, dict) and isinstance(scripts.get("test"), str)
        else ""
    )

    for tool in ("vitest", "jest"):
        if tool in deps or _NODE_TOOL_WORD_RE[tool].search(test_script):
            return tool
    return None


def _node_find_local_bin(wt_dir: Path, tool: str) -> Optional[Path]:
    bin_dir = wt_dir / "node_modules" / ".bin"
    candidates = [bin_dir / tool]
    if os.name == "nt":
        candidates.extend([bin_dir / f"{tool}.cmd", bin_dir / f"{tool}.exe"])
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _node_parse_yaml_block(lines: list[str]) -> dict[str, str]:
    parsed: dict[str, str] = {}
    idx = 0
    while idx < len(lines):
        raw = lines[idx]
        stripped = raw.strip()
        if not stripped or ":" not in stripped:
            idx += 1
            continue
        key, val = stripped.split(":", 1)
        key = key.strip()
        val = val.strip()
        if val in {"|-", "|", ">-", ">"}:
            block_indent = len(raw) - len(raw.lstrip(" "))
            block_lines: list[str] = []
            idx += 1
            while idx < len(lines):
                nxt = lines[idx]
                nxt_indent = len(nxt) - len(nxt.lstrip(" "))
                if nxt.strip() and nxt_indent <= block_indent:
                    break
                block_lines.append(nxt.strip())
                idx += 1
            parsed[key] = "\n".join(block_lines).strip()
            continue
        if (val.startswith("'") and val.endswith("'")) or (
            val.startswith('"') and val.endswith('"')
        ):
            val = val[1:-1]
        parsed[key] = val
        idx += 1
    return parsed


def _node_parse_location(
    loc_raw: str, wt_dir: Path
) -> tuple[Optional[str], Optional[int]]:
    cleaned = loc_raw.strip().strip("'\"")
    if not cleaned:
        return None, None
    m = _NODE_LOCATION_RE.match(cleaned)
    if m:
        raw_path, line_str = m.group(1), m.group(2)
        raw_path = raw_path.replace("\\\\", "\\")
        rel = normalize_test_id(raw_path, wt_dir)
        try:
            return rel, int(line_str)
        except ValueError:
            return rel, None
    return normalize_test_id(cleaned.replace("\\\\", "\\"), wt_dir), None


def parse_tap_v13(
    tap_text: str,
    wt_dir: Path,
    default_file: Optional[str] = None,
) -> list[TestResult]:
    clean_text = _NODE_ANSI_RE.sub("", tap_text)
    lines = clean_text.splitlines()

    # Each pending record holds (indent, suites, ok_flag, desc, status, yaml_dict, preamble_comments)
    raw_entries: list[tuple[int, list[str], bool, str, str, dict[str, str], list[str]]] = []
    # Stack items: [indent, label, has_children]
    suite_stack: list[list[Any]] = []
    parent_with_children: set[tuple[int, str]] = set()
    pending_comments: list[str] = []

    idx = 0
    n = len(lines)
    while idx < n:
        raw_line = lines[idx]
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        stripped = raw_line.strip()
        idx += 1

        if not stripped:
            continue

        sub_m = _NODE_SUBTEST_RE.match(stripped)
        if sub_m:
            label = sub_m.group(1).strip()
            while suite_stack and suite_stack[-1][0] >= indent:
                suite_stack.pop()
            if suite_stack:
                suite_stack[-1][2] = True
                parent_with_children.add((suite_stack[-1][0], suite_stack[-1][1]))
            suite_stack.append([indent, label, False])
            continue

        if stripped.startswith("#"):
            body = stripped[1:].strip()
            if body and not body.startswith(("tests ", "suites ", "pass ", "fail ", "cancelled ", "skipped ", "todo ", "duration_ms ")):
                pending_comments.append(body)
            continue

        case_m = _NODE_TAP_CASE_RE.match(stripped)
        if not case_m:
            continue

        is_not_ok = bool(case_m.group(1))
        rest_desc = case_m.group(3).strip()

        dir_m = _NODE_TAP_DIRECTIVE_RE.match(rest_desc)
        if dir_m:
            desc = dir_m.group(1).strip()
            directive = dir_m.group(2).upper()
            if directive == "SKIP":
                status = "skipped"
            else:
                status = "xfailed"
        else:
            desc = rest_desc
            status = "failed" if is_not_ok else "passed"

        # Consume optional YAML diagnostic block (`---` ... `...`)
        yaml_data: dict[str, str] = {}
        if idx < n and lines[idx].strip() == "---":
            idx += 1
            yaml_lines: list[str] = []
            while idx < n:
                yline = lines[idx]
                idx += 1
                if yline.strip() == "...":
                    break
                yaml_lines.append(yline)
            yaml_data = _node_parse_yaml_block(yaml_lines)

        # Pop stack entry corresponding to this exact test's own `# Subtest:` header
        while suite_stack and suite_stack[-1][0] > indent:
            suite_stack.pop()
        if suite_stack and suite_stack[-1][0] == indent:
            suite_stack.pop()

        for item in suite_stack:
            item[2] = True
            parent_with_children.add((item[0], item[1]))

        parents = [str(item[1]) for item in suite_stack]
        preamble = list(pending_comments) if is_not_ok else []
        pending_comments.clear()
        raw_entries.append(
            (indent, parents, not is_not_ok, desc, status, yaml_data, preamble)
        )

    results: list[TestResult] = []
    for indent, parents, _ok, desc, status, yaml_data, preamble in raw_entries:
        failure_type = yaml_data.get("failureType", "").strip()
        if failure_type == "subtestsFailed" or (indent, desc) in parent_with_children:
            continue

        rel_file: Optional[str] = None
        line_no: Optional[int] = None
        if "location" in yaml_data:
            rel_file, line_no = _node_parse_location(yaml_data["location"], wt_dir)
        if rel_file is None and default_file is not None:
            rel_file = normalize_test_id(default_file, wt_dir)

        suite_parts = list(parents)
        if suite_parts and default_file is None and rel_file is None:
            first = normalize_test_id(suite_parts[0], wt_dir)
            if (wt_dir / first).is_file():
                rel_file = first
                suite_parts = suite_parts[1:]

        title_parts = [*suite_parts, desc] if desc else suite_parts
        full_title = " > ".join(part for part in title_parts if part) or "<unnamed>"

        if rel_file:
            test_id = f"{rel_file}::{full_title}"
        else:
            test_id = normalize_test_id(full_title, wt_dir)

        msg_parts: list[str] = []
        for k in ("name", "code", "error", "message", "stack"):
            v = yaml_data.get(k)
            if v:
                msg_parts.append(f"{k}: {v}" if k in {"name", "code"} else v)
        if "expected" in yaml_data or "actual" in yaml_data:
            msg_parts.append(
                f"expected {yaml_data.get('expected')} got {yaml_data.get('actual')}"
            )
        msg = "\n".join(msg_parts).strip()

        fk: Optional[FailureKind] = None
        sym: Optional[str] = None
        if status == "failed":
            fk, sym = classify_failure_kind(msg)
            if fk == FailureKind.OTHER and preamble:
                enriched = "\n".join(preamble) + ("\n" + msg if msg else "")
                cand_fk, cand_sym = classify_failure_kind(enriched)
                if cand_fk != FailureKind.OTHER:
                    fk, sym = cand_fk, cand_sym
                    msg = enriched

        results.append(
            TestResult(
                test_id=test_id,
                scope="test",
                status=status,  # type: ignore[arg-type]
                failure_kind=fk,
                message=msg,
                file=rel_file,
                line=line_no,
                missing_symbol=sym,
            )
        )

    return results


def _node_parse_jest_or_vitest_json(
    json_path: Path, wt_dir: Path
) -> list[TestResult]:
    data = json.loads(json_path.read_text(encoding="utf-8"))
    results: list[TestResult] = []
    for suite in data.get("testResults", []):
        raw_name = str(suite.get("name") or "")
        rel_file = normalize_test_id(raw_name, wt_dir) if raw_name else None
        assertions = suite.get("assertionResults") or []
        if not assertions and suite.get("status") == "failed":
            msg = str(suite.get("message") or "")
            fk, sym = classify_failure_kind(msg)
            results.append(
                TestResult(
                    test_id=rel_file or "<node>",
                    scope="module",
                    status="error",
                    failure_kind=fk,
                    message=msg,
                    file=rel_file,
                    missing_symbol=sym,
                )
            )
            continue

        for case in assertions:
            ancestors = [str(a) for a in (case.get("ancestorTitles") or []) if a]
            title = str(case.get("title") or "")
            full_name = " > ".join([*ancestors, title]) if title else " > ".join(ancestors)
            tid = f"{rel_file}::{full_name}" if rel_file else full_name

            raw_status = str(case.get("status") or "").lower()
            if raw_status == "passed":
                status = "passed"
            elif raw_status in {"pending", "skipped", "disabled"}:
                status = "skipped"
            elif raw_status == "todo":
                status = "xfailed"
            else:
                status = "failed"

            fail_msgs = [str(m) for m in (case.get("failureMessages") or []) if m]
            msg = "\n".join(fail_msgs).strip()
            fk: Optional[FailureKind] = None
            sym: Optional[str] = None
            if status == "failed":
                fk, sym = classify_failure_kind(msg)

            loc = case.get("location")
            line_no = (
                int(loc["line"])
                if isinstance(loc, dict) and isinstance(loc.get("line"), int)
                else None
            )
            results.append(
                TestResult(
                    test_id=tid,
                    scope="test",
                    status=status,  # type: ignore[arg-type]
                    failure_kind=fk,
                    message=msg,
                    file=rel_file,
                    line=line_no,
                    missing_symbol=sym,
                )
            )
    return results


def _node_build_bin_argv(bin_path: Path, args: list[str]) -> list[str]:
    if os.name == "nt" and bin_path.suffix.lower() in {".cmd", ".bat"}:
        return ["cmd", "/c", str(bin_path), *args]
    return [str(bin_path), *args]


class NodeTestAdapter:
    name = "node"
    wolfi_package = "nodejs-22"

    def detect(self, wt_dir: Path, changed_files: list[ChangedFile]) -> bool:
        if not (wt_dir / "package.json").is_file():
            return False
        return bool(_node_discover_test_files(wt_dir))

    def is_available(
        self, wt_dir: Path, env: Mapping[str, str] | None = None
    ) -> tuple[bool, Optional[str]]:
        eff_env = os.environ if env is None else env
        node_exe = _node_find_executable(eff_env)
        if not node_exe:
            return False, self.wolfi_package

        tmp_root = _node_tmp_root(eff_env)
        child_env = _base_child_env(eff_env, tmp_root)
        try:
            proc = subprocess.run(
                [node_exe, "--version"],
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
        if proc.returncode != 0:
            return False, self.wolfi_package

        tool = _node_declared_tool(wt_dir)
        if tool and _node_find_local_bin(wt_dir, tool) is None:
            return False, f"npm (missing node_modules/.bin/{tool})"
        return True, None

    def collect_test_ids(
        self, wt_dir: Path, env: Mapping[str, str], timeout: int
    ) -> tuple[set[str], Optional[str]]:
        results = self.run(wt_dir, env, timeout, target_tests=None)
        ids = {r.test_id for r in results if r.scope == "test"}
        errors = [
            r.message
            for r in results
            if r.scope in {"module", "package"} and r.status == "error"
        ]
        return ids, ("\n".join(errors) if errors else None)

    def _run_jest_or_vitest(
        self,
        tool: str,
        bin_path: Path,
        wt_dir: Path,
        env: Mapping[str, str],
        timeout: int,
        target_tests: list[str] | None,
    ) -> list[TestResult]:
        tmp_root = _node_tmp_root(env)
        child_env = _base_child_env(env, tmp_root)
        json_out: Optional[Path] = None

        try:
            with tempfile.NamedTemporaryFile(
                dir=tmp_root, prefix=f"tg_{tool}_", suffix=".json", delete=False
            ) as tf:
                json_out = Path(tf.name)

            if tool == "vitest":
                args = ["run", "--reporter=json", f"--outputFile={json_out}"]
            else:
                args = ["--json", f"--outputFile={json_out}", "--ci"]

            if target_tests:
                file_args: list[str] = []
                name_patterns: list[str] = []
                for raw_t in target_tests:
                    norm_t = normalize_test_id(raw_t, wt_dir)
                    if "::" in norm_t:
                        fpath, tname = norm_t.split("::", 1)
                        if fpath and fpath not in file_args:
                            file_args.append(fpath)
                        if tname:
                            leaf = tname.split(" > ")[-1]
                            name_patterns.append(re.escape(leaf))
                    elif norm_t and norm_t not in file_args:
                        file_args.append(norm_t)
                if file_args:
                    args.extend(file_args)
                if name_patterns:
                    args.extend(["-t", "|".join(name_patterns)])

            argv = _node_build_bin_argv(bin_path, args)
            try:
                proc = subprocess.run(
                    argv,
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
                        test_id=f"<{tool}>",
                        scope="module",
                        status="error",
                        failure_kind=FailureKind.INFRA,
                        message=f"{tool} timed out after {timeout}s",
                    )
                ]
            except OSError as exc:
                return [
                    TestResult(
                        test_id=f"<{tool}>",
                        scope="module",
                        status="error",
                        failure_kind=FailureKind.INFRA,
                        message=f"failed to invoke {tool}: {exc}",
                    )
                ]

            if json_out.is_file() and json_out.stat().st_size > 0:
                try:
                    return _node_parse_jest_or_vitest_json(json_out, wt_dir)
                except Exception:
                    pass

            if proc.returncode != 0:
                msg = (proc.stderr or proc.stdout).strip() or f"{tool} exited {proc.returncode}"
                fk, sym = classify_failure_kind(msg)
                return [
                    TestResult(
                        test_id=f"<{tool}>",
                        scope="module",
                        status="error",
                        failure_kind=fk if fk != FailureKind.OTHER else FailureKind.INFRA,
                        message=msg,
                        missing_symbol=sym,
                    )
                ]
            return []
        finally:
            if json_out is not None:
                try:
                    json_out.unlink(missing_ok=True)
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

        node_exe = _node_find_executable(env)
        if not node_exe:
            return [
                TestResult(
                    test_id="<node>",
                    scope="module",
                    status="error",
                    failure_kind=FailureKind.INFRA,
                    message="node executable not found",
                )
            ]

        tool = _node_declared_tool(wt_dir)
        if tool:
            bin_path = _node_find_local_bin(wt_dir, tool)
            if bin_path is None:
                return [
                    TestResult(
                        test_id=f"<{tool}>",
                        scope="module",
                        status="error",
                        failure_kind=FailureKind.INFRA,
                        message=f"npm (missing node_modules/.bin/{tool})",
                    )
                ]
            return self._run_jest_or_vitest(
                tool, bin_path, wt_dir, env, timeout, target_tests
            )

        all_files = _node_discover_test_files(wt_dir)
        if not all_files:
            return []

        file_targets: dict[str, Optional[list[str]]] = {}
        if target_tests is None:
            for f in all_files:
                file_targets[f] = None
        else:
            for raw_t in target_tests:
                norm_t = normalize_test_id(raw_t, wt_dir)
                if "::" in norm_t:
                    fpath, tname = norm_t.split("::", 1)
                    if fpath in all_files:
                        existing = file_targets.get(fpath)
                        if fpath in file_targets and existing is None:
                            continue
                        leaf = tname.split(" > ")[-1]
                        if existing is None:
                            file_targets[fpath] = [leaf]
                        else:
                            existing.append(leaf)
                elif norm_t in all_files:
                    file_targets[norm_t] = None

        tmp_root = _node_tmp_root(env)
        child_env = _base_child_env(env, tmp_root)
        results: list[TestResult] = []

        for rel_file in sorted(file_targets):
            name_filters = file_targets[rel_file]
            cmd = [node_exe, "--test", "--test-reporter=tap"]
            if name_filters:
                pattern = "^(?:" + "|".join(re.escape(n) for n in name_filters) + ")$"
                cmd.extend(["--test-name-pattern", pattern])
            cmd.append(rel_file)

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
                results.append(
                    TestResult(
                        test_id=rel_file,
                        scope="module",
                        status="error",
                        failure_kind=FailureKind.INFRA,
                        message=f"node --test timed out after {timeout}s",
                        file=rel_file,
                    )
                )
                continue
            except OSError as exc:
                results.append(
                    TestResult(
                        test_id=rel_file,
                        scope="module",
                        status="error",
                        failure_kind=FailureKind.INFRA,
                        message=f"failed to invoke node --test: {exc}",
                        file=rel_file,
                    )
                )
                continue

            parsed = parse_tap_v13(proc.stdout, wt_dir, default_file=rel_file)
            if parsed:
                results.extend(parsed)
            elif proc.returncode != 0:
                msg = (proc.stderr or proc.stdout).strip() or f"node --test exited {proc.returncode}"
                fk, sym = classify_failure_kind(msg)
                results.append(
                    TestResult(
                        test_id=rel_file,
                        scope="module",
                        status="error",
                        failure_kind=fk if fk != FailureKind.OTHER else FailureKind.INFRA,
                        message=msg,
                        file=rel_file,
                        missing_symbol=sym,
                    )
                )

        return results
