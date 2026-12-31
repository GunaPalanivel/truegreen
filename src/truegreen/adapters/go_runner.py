"""Go test runner adapter using `go test -json`."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Mapping, Optional

from ..git_ops import ChangedFile
from ..models import FailureKind, TestResult
from .base import _base_child_env, base_test_id, classify_failure_kind, normalize_test_id


_GO_IGNORED_DIRS = frozenset({".git", "vendor", "node_modules"})
_GO_MODULE_RE = re.compile(r"^\s*module\s+([^\s]+)")
_GO_FILE_LINE_RE = re.compile(r"([^\s:<>\"']+\.go):(\d+)(?::\d+)?:")
_GO_FRAME_PREFIXES = (
    "=== RUN",
    "=== PAUSE",
    "=== CONT",
    "=== NAME",
    "--- PASS:",
    "--- FAIL:",
    "--- SKIP:",
)


def _go_tmp_root(env: Mapping[str, str]) -> Path:
    raw = (env.get("TMPDIR") or "").strip()
    if raw:
        p = Path(raw)
        if p.is_dir():
            return p
    return Path(tempfile.gettempdir())


def _go_child_env(env: Mapping[str, str], tmp_root: Path) -> dict[str, str]:
    child_env = _base_child_env(env, tmp_root)
    child_env.setdefault("GOCACHE", str(tmp_root / "gocache"))
    child_env.setdefault("GOTMPDIR", str(tmp_root))
    child_env.setdefault("TMP", str(tmp_root))
    child_env.setdefault("TEMP", str(tmp_root))
    return child_env


def _go_find_executable(env: Mapping[str, str] | None) -> Optional[str]:
    if env is not None and "PATH" in env:
        path_val = env["PATH"]
        if not path_val:
            return None
        return shutil.which("go", path=path_val)
    return shutil.which("go")


def _go_read_module_path(wt_dir: Path) -> Optional[str]:
    gomod = wt_dir / "go.mod"
    if not gomod.is_file():
        return None
    try:
        for line in gomod.read_text(encoding="utf-8", errors="replace").splitlines():
            m = _GO_MODULE_RE.match(line)
            if m:
                return m.group(1)
    except OSError:
        return None
    return None


def _go_strip_import_bracket(raw_pkg: str) -> str:
    return raw_pkg.split(" [", 1)[0].strip()


def _go_rel_pkg(raw_pkg: str, module_path: Optional[str]) -> str:
    pkg = _go_strip_import_bracket(raw_pkg)
    if not pkg:
        return "."
    if module_path:
        if pkg == module_path:
            return "."
        if pkg.startswith(module_path + "/"):
            return pkg[len(module_path) + 1 :]
    return pkg


def _go_extract_file_line(text: str, wt_dir: Path) -> tuple[Optional[str], Optional[int]]:
    for m in _GO_FILE_LINE_RE.finditer(text):
        raw_path, line_str = m.group(1), m.group(2)
        norm = normalize_test_id(raw_path, wt_dir)
        try:
            return norm, int(line_str)
        except ValueError:
            return norm, None
    return None, None


def _go_parse_json_events(
    stdout_text: str,
    wt_dir: Path,
    module_path: Optional[str],
) -> tuple[list[TestResult], bool]:
    build_outputs: dict[str, list[str]] = {}
    build_failed_pkgs: set[str] = set()
    pkg_outputs: dict[str, list[str]] = {}
    pkg_failed_no_test: dict[str, Optional[str]] = {}

    test_outputs: dict[tuple[str, str], list[str]] = {}
    test_statuses: dict[tuple[str, str], str] = {}
    test_order: list[tuple[str, str]] = []
    seen_tests: set[tuple[str, str]] = set()
    parents_with_subtests: set[tuple[str, str]] = set()
    test_has_nonframe_output: set[tuple[str, str]] = set()
    pending_got: set[tuple[str, str]] = set()
    comparisons: set[tuple[str, str]] = set()
    saw_json = False

    for raw_line in stdout_text.splitlines():
        line = raw_line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        saw_json = True

        action = str(ev.get("Action") or "")
        raw_pkg = str(ev.get("Package") or ev.get("ImportPath") or "")
        pkg = _go_strip_import_bracket(raw_pkg)
        test_name = ev.get("Test")
        output = str(ev.get("Output") or "")

        if test_name:
            tname = str(test_name)
            key = (pkg, tname)
            if key not in seen_tests:
                seen_tests.add(key)
                test_order.append(key)
            if "/" in tname:
                parent_name = tname.split("/", 1)[0]
                parents_with_subtests.add((pkg, parent_name))

            if action == "output" and output:
                test_outputs.setdefault(key, []).append(output)
                if ev.get("OutputType") == "error":
                    pair = re.fullmatch(
                        r"\s*[^\n]+\.go:\d+: Expected (0|[1-9]\d*) for .+, got (0|[1-9]\d*)\s*",
                        output,
                    )
                    if not pair:
                        pair = re.fullmatch(
                            r"\s*[^\n]+\.go:\d+: Expected '([^'\n]*)' but got '([^'\n]*)'\s*",
                            output,
                        )
                    if pair and pair[1] != pair[2]:
                        comparisons.add(key)
                # A single t.Errorf can span separate JSON events. Ignore t.Log output.
                continuation = ev.get("OutputType") == "error-continue"
                if key in pending_got and continuation and re.match(r"\s*want:\s*\S", output):
                    comparisons.add(key)
                pending_got.discard(key)
                if continuation and re.match(r"\s*got:\s*\S", output):
                    pending_got.add(key)
                if not output.lstrip().startswith(_GO_FRAME_PREFIXES):
                    test_has_nonframe_output.add(key)
            elif action == "pass":
                test_statuses[key] = "passed"
            elif action == "fail":
                test_statuses[key] = "failed"
            elif action == "skip":
                test_statuses[key] = "skipped"
        else:
            if action == "build-output" and output:
                build_outputs.setdefault(pkg, []).append(output)
            elif action == "build-fail":
                build_failed_pkgs.add(pkg)
            elif action == "output" and output:
                pkg_outputs.setdefault(pkg, []).append(output)
            elif action == "fail":
                fb = ev.get("FailedBuild")
                fb_pkg = _go_strip_import_bracket(str(fb)) if fb else None
                pkg_failed_no_test[pkg] = fb_pkg
                if fb_pkg:
                    build_failed_pkgs.add(fb_pkg)

    results: list[TestResult] = []
    emitted_children: set[tuple[str, str]] = set()
    for pkg, tname in test_order:
        if "/" in tname and (pkg, tname) in test_statuses:
            emitted_children.add((pkg, tname.split("/", 1)[0]))

    for key in test_order:
        pkg, tname = key
        if (
            key in parents_with_subtests
            and key in emitted_children
            and key not in test_has_nonframe_output
        ):
            continue
        status = test_statuses.get(key)
        if status is None:
            continue
        rel_pkg = _go_rel_pkg(pkg, module_path)
        msg = "".join(test_outputs.get(key, [])).strip()
        rel_file, line_no = _go_extract_file_line(msg, wt_dir)
        if rel_file and rel_pkg not in {"", "."} and "/" not in rel_file:
            candidate = f"{rel_pkg}/{rel_file}"
            if (wt_dir / candidate).is_file():
                rel_file = candidate

        fk: Optional[FailureKind] = None
        sym: Optional[str] = None
        if status == "failed":
            fk, sym = classify_failure_kind(msg)
            if fk == FailureKind.OTHER and key in comparisons:
                fk = FailureKind.ASSERTION

        results.append(
            TestResult(
                test_id=f"{rel_pkg}::{tname}",
                scope="test",
                status=status,  # type: ignore[arg-type]
                failure_kind=fk,
                message=msg,
                file=rel_file,
                line=line_no,
                missing_symbol=sym,
            )
        )

    handled_build_pkgs: set[str] = set()
    for pkg in sorted(build_failed_pkgs | set(pkg_failed_no_test.keys())):
        if pkg in handled_build_pkgs:
            continue
        any_test_failed = any(
            p == pkg and st == "failed" for (p, _), st in test_statuses.items()
        )
        fb_pkg = pkg_failed_no_test.get(pkg)
        is_build_err = (
            pkg in build_failed_pkgs
            or fb_pkg is not None
            or (not any_test_failed and pkg in pkg_failed_no_test)
        )
        if not is_build_err:
            continue
        handled_build_pkgs.add(pkg)
        if fb_pkg:
            handled_build_pkgs.add(fb_pkg)

        chunks: list[str] = []
        if fb_pkg and fb_pkg in build_outputs:
            chunks.extend(build_outputs[fb_pkg])
        if pkg in build_outputs and pkg != fb_pkg:
            chunks.extend(build_outputs[pkg])
        if pkg in pkg_outputs:
            chunks.extend(pkg_outputs[pkg])
        msg = "".join(chunks).strip() or f"Go build/package failure in {pkg}"

        rel_pkg = _go_rel_pkg(pkg, module_path)
        rel_file, line_no = _go_extract_file_line(msg, wt_dir)
        fk, sym = classify_failure_kind(msg)
        results.append(
            TestResult(
                test_id=f"{rel_pkg}::<package>",
                scope="package",
                status="error",
                failure_kind=fk,
                message=msg,
                file=rel_file,
                line=line_no,
                missing_symbol=sym,
            )
        )

    return results, saw_json


class GoTestAdapter:
    name = "go"
    wolfi_package = "go"

    def detect(self, wt_dir: Path, changed_files: list[ChangedFile]) -> bool:
        if not (wt_dir / "go.mod").is_file():
            return False
        for root, dirs, files in os.walk(wt_dir):
            dirs[:] = sorted(d for d in dirs if d not in _GO_IGNORED_DIRS)
            for fname in files:
                if fname.endswith("_test.go"):
                    return True
        return False

    def is_available(
        self, wt_dir: Path, env: Mapping[str, str] | None = None
    ) -> tuple[bool, Optional[str]]:
        eff_env = os.environ if env is None else env
        go_exe = _go_find_executable(eff_env)
        if not go_exe:
            return False, self.wolfi_package
        tmp_root = _go_tmp_root(eff_env)
        child_env = _go_child_env(eff_env, tmp_root)
        try:
            proc = subprocess.run(
                [go_exe, "version"],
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
        go_exe = _go_find_executable(env)
        if not go_exe:
            return set(), "go executable not found"
        tmp_root = _go_tmp_root(env)
        child_env = _go_child_env(env, tmp_root)
        vendor_args = ["-mod=vendor"] if (wt_dir / "vendor").is_dir() else []
        module_path = _go_read_module_path(wt_dir)

        try:
            proc = subprocess.run(
                [go_exe, "test", "-list", ".", *vendor_args, "./..."],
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
            return set(), f"go test -list timed out after {timeout}s"
        except OSError as exc:
            return set(), f"go test -list failed: {exc}"

        ids: set[str] = set()
        buffered: list[str] = []
        for raw_line in proc.stdout.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith("ok\t") or line.startswith("ok "):
                parts = line.split()
                if len(parts) >= 2:
                    rel_pkg = _go_rel_pkg(parts[1], module_path)
                    for tname in buffered:
                        ids.add(f"{rel_pkg}::{tname}")
                buffered.clear()
            elif line.startswith(("?\t", "? ", "FAIL\t", "FAIL ")):
                buffered.clear()
            elif line.startswith(("Test", "Benchmark", "Fuzz", "Example")):
                buffered.append(line)

        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip() or f"go test -list exited {proc.returncode}"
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

        go_exe = _go_find_executable(env)
        if not go_exe:
            return [
                TestResult(
                    test_id="<go>",
                    scope="package",
                    status="error",
                    failure_kind=FailureKind.INFRA,
                    message="go executable not found",
                )
            ]

        tmp_root = _go_tmp_root(env)
        child_env = _go_child_env(env, tmp_root)
        vendor_args = ["-mod=vendor"] if (wt_dir / "vendor").is_dir() else []
        module_path = _go_read_module_path(wt_dir)

        commands: list[list[str]] = []
        if target_tests is None:
            commands.append([go_exe, "test", "-json", "-count=1", *vendor_args, "./..."])
        else:
            pkg_targets: dict[str, Optional[set[str]]] = {}
            for raw_t in target_tests:
                norm_t = normalize_test_id(raw_t, wt_dir)
                if "::" in norm_t:
                    pkg_part, test_part = norm_t.split("::", 1)
                    rel_pkg = pkg_part or "."
                    base_name = base_test_id(test_part, "go")
                    existing = pkg_targets.get(rel_pkg)
                    if rel_pkg in pkg_targets and existing is None:
                        continue
                    if existing is None:
                        pkg_targets[rel_pkg] = {base_name}
                    else:
                        existing.add(base_name)
                else:
                    if norm_t.endswith(".go"):
                        parent = norm_t.rsplit("/", 1)[0] if "/" in norm_t else "."
                        rel_pkg = parent or "."
                    else:
                        rel_pkg = norm_t or "."
                    pkg_targets[rel_pkg] = None

            for rel_pkg in sorted(pkg_targets):
                pkg_arg = "." if rel_pkg in {"", "."} else "./" + rel_pkg.lstrip("./")
                tset = pkg_targets[rel_pkg]
                if tset is None:
                    commands.append(
                        [go_exe, "test", "-json", "-count=1", *vendor_args, pkg_arg]
                    )
                else:
                    regex = "^(?:" + "|".join(re.escape(t) for t in sorted(tset)) + ")$"
                    commands.append(
                        [
                            go_exe,
                            "test",
                            "-json",
                            "-count=1",
                            *vendor_args,
                            "-run",
                            regex,
                            pkg_arg,
                        ]
                    )

        all_results: list[TestResult] = []
        for cmd in commands:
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
                all_results.append(
                    TestResult(
                        test_id="<go>",
                        scope="package",
                        status="error",
                        failure_kind=FailureKind.INFRA,
                        message=f"go test timed out after {timeout}s",
                    )
                )
                continue
            except OSError as exc:
                all_results.append(
                    TestResult(
                        test_id="<go>",
                        scope="package",
                        status="error",
                        failure_kind=FailureKind.INFRA,
                        message=f"failed to invoke go test: {exc}",
                    )
                )
                continue

            parsed, saw_json = _go_parse_json_events(proc.stdout, wt_dir, module_path)
            all_results.extend(parsed)

            if proc.returncode != 0 and not saw_json:
                msg = (proc.stderr or proc.stdout).strip() or f"go test exited {proc.returncode}"
                fk, sym = classify_failure_kind(msg)
                if fk == FailureKind.OTHER and "go.mod" in msg.lower():
                    fk = FailureKind.INFRA
                rel_file, line_no = _go_extract_file_line(msg, wt_dir)
                all_results.append(
                    TestResult(
                        test_id="<go>",
                        scope="package",
                        status="error",
                        failure_kind=fk if fk != FailureKind.OTHER else FailureKind.INFRA,
                        message=msg,
                        file=rel_file,
                        line=line_no,
                        missing_symbol=sym,
                    )
                )

        return all_results
