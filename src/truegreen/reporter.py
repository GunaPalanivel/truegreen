"""Bounded output formatting and stdout emission for truegreen."""

from __future__ import annotations

import json
import re
import sys
from typing import Any, TextIO

from .models import MatrixReport


_MAX_ANNOTATIONS = 50
_MAX_ANNOTATION_MSG_CHARS = 1024
_MAX_SUMMARY_BYTES = 51_200
_MAX_REPORT_JSON_BYTES = 16_384
_PERCENT_NEWLINE_RE = re.compile(r"%0[adAD]")


def _strip_annotation_controls(value: str) -> str:
    text = value.replace("\r\n", " ").replace("\r", " ").replace("\n", " ").replace("\t", " ")
    text = _PERCENT_NEWLINE_RE.sub(" ", text)
    text = "".join(ch for ch in text if ord(ch) >= 32 and ord(ch) != 127)
    return " ".join(text.split())


def sanitize_annotation_text(value: str) -> str:
    text = _strip_annotation_controls(value)
    while "::" in text:
        text = text.replace("::", ": :")
    return text


def sanitize_annotation_prop(value: str) -> str:
    # Escape ':' and ',' directly without inserting a space inside '::', so
    # GitHub decodes 'tests/test_cart.py::test_discount' cleanly while keeping
    # workflow-command property parsing safe.
    return _strip_annotation_controls(value).replace(":", "%3A").replace(",", "%2C")


def _ordered_annotation_records(
    report: MatrixReport,
) -> list[tuple[str, str | None, int | None, str, str]]:
    errors: list[tuple[str, str | None, int | None, str, str]] = []
    warnings: list[tuple[str, str | None, int | None, str, str]] = []
    notices: list[tuple[str, str | None, int | None, str, str]] = []

    for violation in report.violations:
        item = (
            "warning" if violation.downgraded_by_label else "error",
            violation.file,
            violation.line,
            violation.title,
            violation.message,
        )
        if violation.downgraded_by_label:
            warnings.append(item)
        else:
            errors.append(item)

    for notice in report.notices:
        item = (notice.level, notice.file, notice.line, notice.title, notice.message)
        if notice.level == "warning":
            warnings.append(item)
        else:
            notices.append(item)

    return errors + warnings + notices


def _format_annotation_line(
    level: str,
    file: str | None,
    line: int | None,
    title: str,
    message: str,
) -> str:
    props: list[str] = []
    if file:
        props.append(f"file={sanitize_annotation_prop(file)}")
    if line is not None:
        props.append(f"line={int(line)}")
    if title:
        props.append(f"title={sanitize_annotation_prop(title)}")
    clean_msg = _truncate_str(sanitize_annotation_text(message), _MAX_ANNOTATION_MSG_CHARS)
    if props:
        return f"::{level} {','.join(props)}::{clean_msg}"
    return f"::{level}::{clean_msg}"


def _format_overflow_line(
    level: str,
    file: str | None,
    line: int | None,
    title: str,
    message: str,
) -> str:
    if file and line is not None:
        loc = f"{sanitize_annotation_text(file)}:{int(line)}"
    elif file:
        loc = sanitize_annotation_text(file)
    else:
        loc = "<repo>"
    clean_title = sanitize_annotation_text(title)
    clean_msg = sanitize_annotation_text(message)
    return f"[overflow:{level}] {loc} {clean_title} - {clean_msg}"


def format_annotations(report: MatrixReport) -> tuple[list[str], list[str]]:
    ordered = _ordered_annotation_records(report)
    overflow_records = ordered[_MAX_ANNOTATIONS:]
    capped_records = ordered[:_MAX_ANNOTATIONS]

    overflow_lines = [_format_overflow_line(*rec) for rec in overflow_records]
    capped_lines = [_format_annotation_line(*rec) for rec in capped_records]
    return overflow_lines, capped_lines


def _escape_summary_text(value: str) -> str:
    text = _strip_annotation_controls(value)
    text = text.replace("::end-sandbox-summary::", ": :end-sandbox-summary: :")
    text = text.replace("::sandbox-summary::", ": :sandbox-summary: :")
    if text.startswith("::"):
        text = ": :" + text[2:]
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("|", "\\|")
    )


def format_sandbox_summary(report: MatrixReport) -> str:
    runners_str = ", ".join(_escape_summary_text(r) for r in report.runners) or "none"
    header_lines = [
        "::sandbox-summary::",
        f"### Truegreen 2x2 Matrix: {_escape_summary_text(report.verdict.value)} (exit {report.exit_code})",
        (
            f"Base: `{_escape_summary_text(report.base_rev or '<unset>')}` | "
            f"Head: `{_escape_summary_text(report.head_rev or 'HEAD')}` | "
            f"Runners: {runners_str}"
        ),
        "",
        "| Cell | Status | Passed | Failed | Skipped | Detail |",
        "| --- | --- | ---: | ---: | ---: | --- |",
    ]
    for cell in report.cells:
        header_lines.append(
            f"| {_escape_summary_text(cell.cell)} | {_escape_summary_text(cell.status)} | "
            f"{cell.passed} | {cell.failed} | {cell.skipped} | "
            f"{_escape_summary_text(cell.detail)} |"
        )
    for cell in report.cells:
        if not cell.observed_test_ids and not cell.selected_targets:
            continue
        header_lines.extend([
            "",
            f"**Cell {_escape_summary_text(cell.cell)} evidence:** "
            f"{len(cell.observed_test_ids)} observed test IDs; "
            f"{len(cell.excluded_test_ids)} pre-existing failures excluded.",
        ])
        for label, values in (("Targets", cell.selected_targets), ("Observed IDs", cell.observed_test_ids), ("Excluded IDs", cell.excluded_test_ids)):
            kept = [value for value in values[:5] if len(value) <= 240]
            if values:
                rendered = ", ".join(f"`{_escape_summary_text(value)}`" for value in kept) or "none shown"
                header_lines.append(f"{label}: {rendered} ({len(values) - len(kept)} omitted).")
    if report.verdict_reason:
        header_lines.append("")
        header_lines.append(f"**Reason:** {_escape_summary_text(report.verdict_reason)}")
    if report.agent_directive:
        header_lines.append("")
        header_lines.append(f"**Directive:** {_escape_summary_text(report.agent_directive)}")

    detail_items: list[str] = []
    for v in report.violations:
        tag = "WARNING" if v.downgraded_by_label else "ERROR"
        loc = _escape_summary_text(v.file) if v.file else "&lt;repo&gt;"
        if v.file and v.line is not None:
            loc = f"{loc}:{int(v.line)}"
        detail_items.append(
            f"- [{tag}][cell {v.cell}] `{loc}` **{_escape_summary_text(v.title)}**: "
            f"{_escape_summary_text(v.message)}<br>"
        )
    for n in report.notices:
        loc = _escape_summary_text(n.file) if n.file else "&lt;repo&gt;"
        if n.file and n.line is not None:
            loc = f"{loc}:{int(n.line)}"
        detail_items.append(
            f"- [{n.level.upper()}] `{loc}` **{_escape_summary_text(n.title)}**: "
            f"{_escape_summary_text(n.message)}<br>"
        )

    footer = "::end-sandbox-summary::"
    base_block = "\n".join(header_lines)
    if not detail_items:
        candidate = f"{base_block}\n{footer}"
        if len(candidate.encode("utf-8")) <= _MAX_SUMMARY_BYTES:
            return candidate
    else:
        details_open = "\n\n<details>\n<summary>Findings</summary>\n"
        details_close = "\n</details>"
        prefix = base_block + details_open
        suffix = details_close + "\n" + footer
        fixed_bytes = len((prefix + suffix).encode("utf-8"))
        reserve_trunc = len("\n... (99999 more findings truncated)<br>".encode("utf-8"))
        kept: list[str] = []
        used = fixed_bytes
        truncated = 0
        for idx, line in enumerate(detail_items):
            line_bytes = len((line + "\n").encode("utf-8"))
            remaining = len(detail_items) - idx - 1
            extra = reserve_trunc if remaining > 0 else 0
            if used + line_bytes + extra <= _MAX_SUMMARY_BYTES:
                kept.append(line)
                used += line_bytes
            else:
                truncated = len(detail_items) - idx
                break
        body_lines = list(kept)
        if truncated > 0:
            body_lines.append(f"... ({truncated} more findings truncated)<br>")
        candidate = prefix + "\n".join(body_lines) + suffix
        if len(candidate.encode("utf-8")) <= _MAX_SUMMARY_BYTES:
            return candidate

    # Hard byte cap fallback if base metadata alone exceeds _MAX_SUMMARY_BYTES
    end_marker = "\n" + footer
    max_body = _MAX_SUMMARY_BYTES - len(end_marker.encode("utf-8"))
    raw_body = base_block.encode("utf-8")[:max_body].decode("utf-8", errors="ignore")
    return raw_body + end_marker


def _truncate_str(value: str, max_len: int) -> str:
    if max_len <= 0:
        return ""
    if len(value) <= max_len:
        return value
    if max_len <= 3:
        return value[:max_len]
    return value[: max_len - 3] + "..."


def _report_id_fields(name: str, values: list[str], max_ids: int, max_str: int) -> dict[str, Any]:
    kept = [value for value in values[:max_ids] if len(value) <= max_str]
    return {name: kept, f"{name}_truncated_count": len(values) - len(kept)}


def _build_report_payload(
    report: MatrixReport,
    max_violations: int,
    max_ids: int,
    max_str: int,
) -> dict[str, Any]:
    sliced_violations = report.violations[:max_violations]
    sliced_notices = report.notices[:max_violations]
    sliced_fail_ids = report.baseline_fail_ids[:max_ids]
    sliced_new_api_ids = report.new_api_ids[:max_ids]

    payload: dict[str, Any] = {
        "verdict": report.verdict.value,
        "exit_code": report.exit_code,
        "base_rev": _truncate_str(report.base_rev, 128),
        "head_rev": _truncate_str(report.head_rev, 128),
        "runners": [_truncate_str(r, max_str) for r in report.runners[:max_ids]],
        "runners_truncated_count": max(0, len(report.runners) - max_ids),
        "unavailable_runners": [_truncate_str(r, max_str) for r in report.unavailable_runners[:max_ids]],
        "unavailable_runners_truncated_count": max(0, len(report.unavailable_runners) - max_ids),
        "unsupported_files": [_truncate_str(f, max_str) for f in report.unsupported_files[:max_ids]],
        "unsupported_files_truncated_count": max(0, len(report.unsupported_files) - max_ids),
        "verdict_reason": _truncate_str(report.verdict_reason or report.agent_directive or report.verdict.value, max_str),
        "approval": (
            {
                "status": report.approval.status,
                "candidate_rev": report.approval.candidate_rev,
                "policy_rev": report.approval.policy_rev,
                "reason": _truncate_str(report.approval.reason, max_str),
                "reviewer": _truncate_str(report.approval.reviewer, max_str),
                "review_url": _truncate_str(report.approval.review_url, max_str),
            }
            if report.approval is not None else None
        ),
        **({"behavior": report.behavior} if report.behavior else {}),
        "cells": [
            {
                "cell": c.cell,
                "status": c.status,
                "passed": c.passed,
                "failed": c.failed,
                "skipped": c.skipped,
                "detail": _truncate_str(c.detail, max_str),
                "observed_test_count": len(c.observed_test_ids),
                "excluded_test_count": len(c.excluded_test_ids),
                **_report_id_fields("observed_test_ids", c.observed_test_ids, max_ids, max_str),
                **_report_id_fields("excluded_test_ids", c.excluded_test_ids, max_ids, max_str),
                **_report_id_fields("selected_targets", c.selected_targets, max_ids, max_str),
            }
            for c in report.cells[:5]
        ],
        "cells_truncated_count": max(0, len(report.cells) - 5),
        "violations": [
            {
                "verdict": v.verdict.value,
                "cell": v.cell,
                "title": _truncate_str(v.title, max_str),
                "message": _truncate_str(v.message, max_str),
                "file": _truncate_str(v.file, max_str) if v.file is not None else None,
                "line": v.line,
                "test_id": (
                    _truncate_str(v.test_id, max_str) if v.test_id is not None else None
                ),
                "downgraded_by_label": v.downgraded_by_label,
            }
            for v in sliced_violations
        ],
        "notices": [
            {
                "level": n.level,
                "title": _truncate_str(n.title, max_str),
                "message": _truncate_str(n.message, max_str),
                "file": _truncate_str(n.file, max_str) if n.file is not None else None,
                "line": n.line,
            }
            for n in sliced_notices
        ],
        "baseline_pass_count": len(report.baseline_pass_ids),
        **_report_id_fields("baseline_pass_ids", report.baseline_pass_ids, max_ids, max_str),
        "baseline_fail_ids": [_truncate_str(x, max_str) for x in sliced_fail_ids],
        "new_api_ids": [_truncate_str(x, max_str) for x in sliced_new_api_ids],
        "agent_directive": _truncate_str(report.agent_directive, max_str),
        "dynamic_skip_checked": report.dynamic_skip_checked,
    }

    if len(report.violations) > len(sliced_violations):
        payload["violations_truncated_count"] = len(report.violations) - len(
            sliced_violations
        )
    if len(report.notices) > len(sliced_notices):
        payload["notices_truncated_count"] = len(report.notices) - len(sliced_notices)
    if len(report.baseline_fail_ids) > len(sliced_fail_ids):
        payload["baseline_fail_ids_truncated_count"] = len(
            report.baseline_fail_ids
        ) - len(sliced_fail_ids)
    if len(report.new_api_ids) > len(sliced_new_api_ids):
        payload["new_api_ids_truncated_count"] = len(report.new_api_ids) - len(
            sliced_new_api_ids
        )
    return payload


def format_report_json(report: MatrixReport) -> str:
    max_violations = 25
    max_ids = 30
    max_str = 240
    prefix = "CHECKMATE_REPORT_JSON: "

    while True:
        payload = _build_report_payload(report, max_violations, max_ids, max_str)
        line = prefix + json.dumps(payload, separators=(",", ":"))
        if len(line.encode("utf-8")) <= _MAX_REPORT_JSON_BYTES:
            return line
        if max_violations == 0 and max_ids == 0 and max_str <= 16:
            break
        max_violations = max_violations // 2
        max_ids = max_ids // 2
        max_str = max(16, max_str // 2)

    minimal: dict[str, Any] = {
        "verdict": report.verdict.value,
        "exit_code": report.exit_code,
        "base_rev": _truncate_str(report.base_rev, 128),
        "head_rev": _truncate_str(report.head_rev, 128),
        "verdict_reason": _truncate_str(report.verdict_reason or report.agent_directive or report.verdict.value, 200),
        "runners": [],
        "runners_truncated_count": len(report.runners),
        "cells": [],
        "cells_truncated_count": len(report.cells),
        "approval": (
            {
                "status": report.approval.status,
                "candidate_rev": report.approval.candidate_rev,
                "policy_rev": report.approval.policy_rev,
                "reason": _truncate_str(report.approval.reason, 80),
            } if report.approval is not None else None
        ),
        "agent_directive": _truncate_str(report.agent_directive, 200),
        "violations_truncated_count": len(report.violations),
    }
    line = prefix + json.dumps(minimal, separators=(",", ":"))
    if len(line.encode("utf-8")) <= _MAX_REPORT_JSON_BYTES:
        return line

    minimal["agent_directive"] = ""
    return prefix + json.dumps(minimal, separators=(",", ":"))


def emit_report(report: MatrixReport, stream: TextIO | None = None) -> None:
    out = sys.stdout if stream is None else stream
    overflow_lines, capped_lines = format_annotations(report)
    for line in overflow_lines:
        out.write(line + "\n")
    for line in capped_lines:
        out.write(line + "\n")
    out.write(format_sandbox_summary(report) + "\n")
    out.write(format_report_json(report) + "\n")
    out.flush()
