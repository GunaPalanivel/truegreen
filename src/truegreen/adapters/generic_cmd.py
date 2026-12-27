"""Generic command runner adapter for CHECKMATE_TEST_CMD."""

from __future__ import annotations

import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
from typing import Mapping, Optional

from ..git_ops import ChangedFile
from ..models import FailureKind, TestResult
from .base import (
    _base_child_env,
    base_test_id,
    classify_failure_kind,
    normalize_test_id,
    parse_junit_xml,
)


def _cmd_tmp_root(env: Mapping[str, str]) -> Path:
    raw = (env.get("TMPDIR") or "").strip()
    if raw:
        p = Path(raw)
        if p.is_dir():
            return p
    return Path(tempfile.gettempdir())


def _cmd_resolve_executable(
    exe: str, wt_dir: Path, env: Mapping[str, str] | None
) -> Optional[str]:
    if not exe:
        return None
    wt_candidate = wt_dir / exe
    if wt_candidate.is_file():
        return str(wt_candidate)
    if "/" in exe or "\\" in exe or Path(exe).is_absolute():
        return exe if Path(exe).is_file() else None
    eff_env = os.environ if env is None else env
    if "PATH" in eff_env:
        path_val = eff_env["PATH"]
        return shutil.which(exe, path=path_val) if path_val else None
    return shutil.which(exe)


class GenericCmdAdapter:
    name = "cmd"
    wolfi_package = "bash"

    def __init__(
        self,
        test_cmd: Optional[str] = None,
        junit_path: Optional[str] = None,
    ) -> None:
        self.test_cmd = test_cmd.strip() if test_cmd else None
        self.junit_path = junit_path.strip() if junit_path else None

    def detect(self, wt_dir: Path, changed_files: list[ChangedFile]) -> bool:
        return bool(self.test_cmd)

    def is_available(
        self, wt_dir: Path, env: Mapping[str, str] | None = None
    ) -> tuple[bool, Optional[str]]:
        if not self.test_cmd:
            return False, "CHECKMATE_TEST_CMD not set"
        try:
            argv = shlex.split(self.test_cmd)
        except ValueError as exc:
            return False, f"invalid CHECKMATE_TEST_CMD: {exc}"
        if not argv:
            return False, "empty CHECKMATE_TEST_CMD"

        exe = argv[0]
        if _cmd_resolve_executable(exe, wt_dir, env) is not None:
            return True, None
        return False, exe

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

    def run(
        self,
        wt_dir: Path,
        env: Mapping[str, str],
        timeout: int,
        target_tests: list[str] | None = None,
    ) -> list[TestResult]:
        if target_tests is not None and len(target_tests) == 0:
            return []

        if not self.test_cmd:
            return [
                TestResult(
                    test_id="<cmd>",
                    scope="module",
                    status="error",
                    failure_kind=FailureKind.INFRA,
                    message="CHECKMATE_TEST_CMD is not set",
                )
            ]

        try:
            argv = shlex.split(self.test_cmd)
        except ValueError as exc:
            return [
                TestResult(
                    test_id="<cmd>",
                    scope="module",
                    status="error",
                    failure_kind=FailureKind.INFRA,
                    message=f"invalid CHECKMATE_TEST_CMD: {exc}",
                )
            ]
        if not argv:
            return [
                TestResult(
                    test_id="<cmd>",
                    scope="module",
                    status="error",
                    failure_kind=FailureKind.INFRA,
                    message="empty CHECKMATE_TEST_CMD",
                )
            ]

        resolved = _cmd_resolve_executable(argv[0], wt_dir, env)
        if not resolved:
            return [
                TestResult(
                    test_id="<cmd>",
                    scope="module",
                    status="error",
                    failure_kind=FailureKind.INFRA,
                    message=f"test command executable not found: {argv[0]}",
                )
            ]

        tmp_root = _cmd_tmp_root(env)
        child_env = _base_child_env(env, tmp_root)

        try:
            proc = subprocess.run(
                [resolved, *argv[1:]],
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
                    test_id="<cmd>",
                    scope="module",
                    status="error",
                    failure_kind=FailureKind.INFRA,
                    message=f"test command timed out after {timeout}s",
                )
            ]
        except OSError as exc:
            return [
                TestResult(
                    test_id="<cmd>",
                    scope="module",
                    status="error",
                    failure_kind=FailureKind.INFRA,
                    message=f"failed to execute test command: {exc}",
                )
            ]

        if self.junit_path:
            jp = Path(self.junit_path)
            if not jp.is_absolute():
                jp = wt_dir / jp
            if not jp.is_file() or jp.stat().st_size == 0:
                detail = (proc.stderr or proc.stdout).strip()
                return [
                    TestResult(
                        test_id="<cmd>",
                        scope="module",
                        status="error",
                        failure_kind=FailureKind.INFRA,
                        message=(
                            f"JUnit XML not found at {self.junit_path}"
                            + (f": {detail}" if detail else "")
                        ),
                    )
                ]
            try:
                parsed = parse_junit_xml(jp, wt_dir)
            except Exception as exc:
                return [
                    TestResult(
                        test_id="<cmd>",
                        scope="module",
                        status="error",
                        failure_kind=FailureKind.INFRA,
                        message=f"invalid JUnit XML at {self.junit_path}: {exc}",
                    )
                ]
            if target_tests is not None:
                norm_targets = {normalize_test_id(t, wt_dir) for t in target_tests}
                filtered = [
                    r
                    for r in parsed
                    if r.scope != "test"
                    or r.test_id in norm_targets
                    or base_test_id(r.test_id) in norm_targets
                    or (r.file is not None and r.file in norm_targets)
                ]
                return filtered
            return parsed

        if proc.returncode == 0:
            return [
                TestResult(
                    test_id="cmd::default",
                    scope="test",
                    status="passed",
                )
            ]

        combined = "\n".join(
            part for part in (proc.stdout.strip(), proc.stderr.strip()) if part
        )
        fk, sym = classify_failure_kind(combined)
        return [
            TestResult(
                test_id="cmd::default",
                scope="test",
                status="failed",
                failure_kind=fk,
                message=combined or f"command exited {proc.returncode}",
                missing_symbol=sym,
            )
        ]
