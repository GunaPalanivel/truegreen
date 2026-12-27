"""Polyglot runner adapter registry for truegreen."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from ..git_ops import ChangedFile
from .base import RunnerAdapter
from .generic_cmd import GenericCmdAdapter
from .go_runner import GoTestAdapter
from .node_runner import NodeTestAdapter
from .python_runner import PythonPytestAdapter, PythonUnittestAdapter


def select_adapters(
    wt_dir: Path,
    changed_files: list[ChangedFile],
    runner_pref: str = "auto",
    test_cmd: Optional[str] = None,
    junit_path: Optional[str] = None,
) -> list[RunnerAdapter]:
    pref = (runner_pref or "auto").strip().lower()

    if pref == "cmd":
        return [GenericCmdAdapter(test_cmd=test_cmd, junit_path=junit_path)]

    if pref == "auto":
        if test_cmd and test_cmd.strip():
            return [GenericCmdAdapter(test_cmd=test_cmd, junit_path=junit_path)]

        candidates: list[RunnerAdapter] = [
            PythonPytestAdapter(),
            PythonUnittestAdapter(),
            GoTestAdapter(),
            NodeTestAdapter(),
        ]
        return [adapter for adapter in candidates if adapter.detect(wt_dir, changed_files)]

    explicit_map: dict[str, RunnerAdapter] = {
        "pytest": PythonPytestAdapter(),
        "unittest": PythonUnittestAdapter(),
        "go": GoTestAdapter(),
        "node": NodeTestAdapter(),
    }
    if pref in explicit_map:
        return [explicit_map[pref]]

    raise ValueError(f"Unknown runner preference: {runner_pref!r}")
