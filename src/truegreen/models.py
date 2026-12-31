"""Core domain models, enums, and exit codes for truegreen (zero I/O)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Literal, Optional


class FailureKind(str, Enum):
    ASSERTION = "assertion"
    MISSING_SYMBOL = "missing_symbol"
    SIGNATURE = "signature"
    SYNTAX = "syntax"
    INFRA = "infra"
    OTHER = "other"


class Verdict(str, Enum):
    PASS = "PASS"
    PASS_NEW_API = "PASS_NEW_API"
    SKIPPED = "SKIPPED"
    INCONCLUSIVE = "INCONCLUSIVE"
    FAIL_BEHAVIOR_DRIFT = "BEHAVIOR_DRIFT"
    FAIL_TEST_TAMPER = "TEST_TAMPER"
    FAIL_CONTRACT_BREAK = "CONTRACT_BREAK"
    FAIL_RUBBER_STAMP = "RUBBER_STAMP_TEST"
    FAIL_TAUTOLOGICAL = "TAUTOLOGICAL_TEST"
    FAIL_INTEGRITY = "HARNESS_INTEGRITY_VIOLATION"
    FAIL_RUNTIME_BYPASS = "RUNTIME_BYPASS_RISK"
    FAIL_HEAD_CI = "HEAD_BUILD_FAILED"
    ERROR_HARNESS = "HARNESS_ERROR"


class FileSurface(str, Enum):
    INTEGRITY = "INTEGRITY"
    TEST = "TEST"
    SRC = "SRC"
    OTHER = "OTHER"


EXIT_PASS = 0
EXIT_VIOLATION = 1
EXIT_HARNESS = 2


@dataclass(frozen=True)
class TestResult:
    test_id: str
    scope: Literal["test", "module", "package"]
    status: Literal["passed", "failed", "error", "skipped", "xfailed"]
    failure_kind: Optional[FailureKind] = None
    message: str = ""
    file: Optional[str] = None
    line: Optional[int] = None
    missing_symbol: Optional[str] = None


@dataclass(frozen=True)
class Violation:
    verdict: Verdict
    cell: Literal["1", "2", "2b", "3", "4"]
    title: str
    message: str
    file: Optional[str] = None
    line: Optional[int] = None
    test_id: Optional[str] = None
    downgraded_by_label: bool = False


@dataclass(frozen=True)
class Notice:
    level: Literal["warning", "notice"]
    title: str
    message: str
    file: Optional[str] = None
    line: Optional[int] = None


@dataclass
class CellSummary:
    cell: Literal["1", "2", "2b", "3", "4"]
    status: Literal["PASS", "FAIL", "SKIPPED", "ERROR"]
    passed: int = 0
    failed: int = 0
    skipped: int = 0
    detail: str = ""
    observed_test_ids: list[str] = field(default_factory=list)
    excluded_test_ids: list[str] = field(default_factory=list)
    selected_targets: list[str] = field(default_factory=list)


@dataclass
class MatrixReport:
    verdict: Verdict
    exit_code: int
    base_rev: str
    head_rev: str
    runners: list[str] = field(default_factory=list)
    unavailable_runners: list[str] = field(default_factory=list)
    unsupported_files: list[str] = field(default_factory=list)
    verdict_reason: str = ""
    cells: list[CellSummary] = field(default_factory=list)
    violations: list[Violation] = field(default_factory=list)
    notices: list[Notice] = field(default_factory=list)
    baseline_pass_ids: list[str] = field(default_factory=list)
    baseline_fail_ids: list[str] = field(default_factory=list)
    new_api_ids: list[str] = field(default_factory=list)
    agent_directive: str = ""
    dynamic_skip_checked: bool = True
    approval: Optional[SpecApproval] = None
    behavior: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class SpecApproval:
    status: str
    candidate_rev: str
    policy_rev: str
    reason: str
    reviewer: str = ""
    review_url: str = ""
