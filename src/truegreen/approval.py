"""Read exact-candidate authorization from the protected base Git tree."""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
from typing import Mapping

from .config import build_child_env
from .models import SpecApproval


_APPROVAL_PATH = ".chainguard/truegreen-approval.json"
_APPROVAL_LIMIT = 8192


def _approval_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate approval field")
        result[key] = value
    return result


def read_spec_approval(
    repo_root: Path,
    base_rev: str,
    tested_rev: str,
    requested: bool,
    pr_number: str,
    tmp_root: Path,
    env: Mapping[str, str],
) -> SpecApproval:
    child_env = build_child_env(env, tmp_root)
    candidate = tested_rev
    if pr_number:
        if not re.fullmatch(r"[1-9][0-9]*", pr_number):
            return SpecApproval("invalid", "", base_rev, "Invalid pull request number")
        try:
            parents = subprocess.run(
                ["git", "rev-list", "--parents", "-n", "1", tested_rev],
                cwd=repo_root, env=child_env, capture_output=True,
                text=True, encoding="utf-8", timeout=15, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return SpecApproval("invalid", "", base_rev, "Cannot read tested merge parents")
        identities = parents.stdout.split()
        if parents.returncode != 0 or len(identities) != 3 or identities[1] != base_rev:
            return SpecApproval("invalid", "", base_rev, "Tested merge does not match protected base")
        candidate = identities[2]
    if not requested:
        return SpecApproval("not_requested", candidate, base_rev, "No specification change requested")

    record = _read_approval_record(repo_root, base_rev, candidate, child_env)
    if isinstance(record, SpecApproval):
        return record
    if record["candidate_rev"] != candidate:
        return SpecApproval("stale", candidate, base_rev, "Approval names a different candidate commit")
    return SpecApproval(
        "approved", candidate, base_rev, "Protected base authorizes exact candidate",
        reviewer=record["reviewer"], review_url=record["review_url"],
    )


def _read_approval_record(
    repo_root: Path, base_rev: str, candidate: str, child_env: Mapping[str, str],
) -> dict | SpecApproval:
    object_name = f"{base_rev}:{_APPROVAL_PATH}"
    try:
        metadata = subprocess.run(
            ["git", "cat-file", "-s", object_name],
            cwd=repo_root, env=child_env, capture_output=True,
            text=True, encoding="utf-8", timeout=15, check=False,
        )
        if metadata.returncode != 0:
            return SpecApproval("missing", candidate, base_rev, "No approval record on protected base")
        if not metadata.stdout.strip().isdigit() or int(metadata.stdout.strip()) > _APPROVAL_LIMIT:
            return SpecApproval("invalid", candidate, base_rev, "Approval record exceeds size limit")
        content = subprocess.run(
            ["git", "cat-file", "blob", object_name],
            cwd=repo_root, env=child_env, capture_output=True,
            timeout=15, check=False,
        )
        if content.returncode != 0 or len(content.stdout) > _APPROVAL_LIMIT:
            return SpecApproval("invalid", candidate, base_rev, "Cannot read approval record blob")
        record = json.loads(content.stdout.decode("utf-8"), object_pairs_hook=_approval_object)
    except (OSError, subprocess.TimeoutExpired, UnicodeError, ValueError, RecursionError):
        return SpecApproval("invalid", candidate, base_rev, "Malformed approval record")

    fields = {"version", "candidate_rev", "reviewer", "review_url"}
    if (
        not isinstance(record, dict) or set(record) != fields
        or type(record["version"]) is not int or record["version"] != 1
        or not isinstance(record["candidate_rev"], str)
        or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", record["candidate_rev"])
        or not isinstance(record["reviewer"], str)
        or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", record["reviewer"])
        or not isinstance(record["review_url"], str)
        or not re.fullmatch(
            r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[1-9][0-9]*#pullrequestreview-[1-9][0-9]*",
            record["review_url"],
        )
    ):
        return SpecApproval("invalid", candidate, base_rev, "Invalid approval record fields")
    return record


def is_separate_record_review(
    repo_root: Path, base: str, tested: str, approval: SpecApproval,
    pr_number: str, tmp_root: Path, env: Mapping[str, str],
) -> bool:
    """Recognize a data-only proposal where GitHub must enforce independent review."""
    if not pr_number or approval.status != "not_requested":
        return False
    child_env = build_child_env(env, tmp_root)

    def git(*args: str, data: bytes | None = None) -> bytes:
        return subprocess.run(
            ["git", *args], input=data, env=child_env, cwd=repo_root,
            capture_output=True, check=True, timeout=15,
        ).stdout

    try:
        # Check the complete tree delta without path normalization or rename detection.
        delta = git("diff", "--ignore-submodules=none", "--no-renames", "--name-only",
                    "-z", base, tested, "--")
        if delta != _APPROVAL_PATH.encode() + b"\0":
            return False
        entry = git("ls-tree", tested, "--", _APPROVAL_PATH)
        if not entry.startswith(b"100644 blob "):
            return False
        record = _read_approval_record(repo_root, tested, approval.candidate_rev, child_env)
        if isinstance(record, SpecApproval) or record["candidate_rev"] in {
            base, tested, approval.candidate_rev,
        }:
            return False
        # The record parser has already validated the URL and reviewer syntax.
        repo, review = record["review_url"].removeprefix("https://github.com/").split("/pull/")
        if review.split("#")[0] == pr_number:
            return False
        policy = ".chainguard/truegreen-record-review"
        expected = f"{repo} @{record['reviewer']}\n".encode()
        blob = git("hash-object", "--stdin", data=expected).strip()
        return git("ls-tree", base, "--", policy) == (
            b"100644 blob " + blob + b"\t" + policy.encode() + b"\n"
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
