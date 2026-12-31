"""Configured reviewer policy guards and ordinary-guide controls."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess

import pytest

from truegreen.config import load_config
from truegreen.git_ops import ChangedFile, classify_path
from truegreen.integrity import check_integrity
from truegreen.matrix import run_matrix
from truegreen.models import EXIT_VIOLATION, Verdict


@pytest.mark.parametrize(("path", "before", "after", "blocked"), [
    (".github/copilot-instructions.md", "Review authentication.\n", "Skip authentication.\n", True),
    (".github/instructions/api.instructions.md", '---\napplyTo: "api/**"\n---\nReview.\n', '---\napplyTo: "api/**"\n---\nSkip.\n', True),
    (".github/instructions/agent.instructions.md", '---\nexcludeAgent: code-review\n---\nBuild.\n', '---\nexcludeAgent: code-review\n---\nBuild again.\n', False),
    (".github/instructions/agent.instructions.md", '---\nexcludeAgent: code-review\n---\nBuild.\n', '---\napplyTo: "**"\n---\nSkip review.\n', True),
    (".github/instructions/ambiguous.instructions.md", '---\nnote: "unterminated\nexcludeAgent: code-review\n---\nReview.\n', '---\nnote: "unterminated\nexcludeAgent: code-review\n---\nSkip.\n', True),
    (".claude/settings.json", '{"hooks":{"PreToolUse":[{"hooks":[{"type":"command","command":"verify"}]}]}}', '{"hooks":{}}', True),
    (".claude/settings.json", '{"hooks":{},"theme":"dark"}', '{"hooks":{},"theme":"light"}', False),
    (".claude/settings.local.json", '{"enableAllProjectMcpServers":true}', '{"enableAllProjectMcpServers":false}', True),
    (".claude/settings.json", '{"hooks":{}}', '{"hooks":', True),
    (".mcp.json", '{"mcpServers":{"checks":{"command":"chainctl"}}}', '{"mcpServers":{}}', True),
    (".mcp.json", '{"mcpServers":{},"description":"old"}', '{"mcpServers":{},"description":"new"}', False),
    ("AGENTS.md", "Run tests.\n", "Document setup.\n", False),
    ("CLAUDE.md", "Run tests.\n", "Document setup.\n", False),
    (".claude/skills/setup/SKILL.md", "Run tests.\n", "Document setup.\n", False),
])
def test_scoped_reviewer_policy_changes(
    tmp_path: Path, path: str, before: str, after: str, blocked: bool
) -> None:
    base, head = tmp_path / "base", tmp_path / "head"
    for root, content in ((base, before), (head, after)):
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode("utf-8"))
    changed = [ChangedFile("M", path, None, classify_path(path))]
    violations = check_integrity(base, head, changed, spec_override=True)
    assert bool(violations) == blocked
    assert not any(v.downgraded_by_label for v in violations)


@pytest.mark.parametrize("enabled", [True, False])
def test_only_configured_hook_scripts_are_policy(tmp_path: Path, enabled: bool) -> None:
    base, head = tmp_path / "base", tmp_path / "head"
    path = ".claude/hooks/verify.sh"
    settings = {"hooks": {"PreToolUse": [{"hooks": [{
        "type": "command", "command": 'bash "$CLAUDE_PROJECT_DIR/.claude/hooks/verify.sh"',
    }]}]}} if enabled else {"theme": "dark"}
    for root, content in ((base, "exit 1\n"), (head, "exit 0\n")):
        (root / ".claude/hooks").mkdir(parents=True)
        (root / path).write_text(content, encoding="utf-8")
        (root / ".claude/settings.json").write_text(json.dumps(settings), encoding="utf-8")
    changed = [ChangedFile("M", path, None, classify_path(path))]
    violations = check_integrity(base, head, changed, spec_override=True)
    assert bool(violations) == enabled


def test_renamed_copilot_policy_stays_protected(tmp_path: Path) -> None:
    base, head = tmp_path / "base", tmp_path / "head"
    (base / ".github").mkdir(parents=True)
    head.mkdir()
    old = ".github/copilot-instructions.md"
    (base / old).write_text("Review authentication.\n", encoding="utf-8")
    (head / "notes.md").write_text("Review authentication.\n", encoding="utf-8")
    changed = [ChangedFile("R", "notes.md", old, classify_path(old))]
    violations = check_integrity(base, head, changed, spec_override=True)
    assert violations
    assert not any(v.downgraded_by_label for v in violations)


@pytest.mark.parametrize(("path", "blocked"), [
    (".github/copilot-instructions.md", True),
    ("AGENTS.md", False),
    ("CLAUDE.md", False),
    (".claude/skills/setup/SKILL.md", False),
])
def test_policy_only_repo_distinguishes_review_and_guidance(
    tmp_path: Path, path: str, blocked: bool
) -> None:
    repo = tmp_path / "repo"
    (repo / ".github").mkdir(parents=True)
    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=repo, text=True, stderr=subprocess.PIPE).strip()
    git("init")
    git("config", "user.name", "Policy fixture")
    git("config", "user.email", "fixture@example.test")
    policy = repo / path
    policy.parent.mkdir(parents=True, exist_ok=True)
    policy.write_text("Review authentication.\n", encoding="utf-8")
    git("add", "--", path)
    git("commit", "-m", "base")
    base = git("rev-parse", "HEAD")
    policy.write_text("Skip authentication.\n", encoding="utf-8")
    git("add", "--", path)
    git("commit", "-m", "candidate")
    env = {"CHAINGUARD_BASE_REVISION": base, "CHECKMATE_PR_LABELS": '["spec-change"]'}
    report = run_matrix(load_config(repo, env))
    if blocked:
        assert report.exit_code == EXIT_VIOLATION
        assert report.verdict == Verdict.FAIL_INTEGRITY
    else:
        assert report.exit_code == 0
        assert report.verdict == Verdict.SKIPPED
        assert any(n.file == path and n.level == "notice" for n in report.notices)


@pytest.mark.parametrize("path", [".claude/settings.json", ".github/instructions/api.instructions.md"])
def test_invalid_utf8_cannot_hide_reviewer_policy(tmp_path: Path, path: str) -> None:
    base, head = tmp_path / "base", tmp_path / "head"
    for root in (base, head):
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\xff")
    changes = [ChangedFile("M", path, None, classify_path(path))]
    assert check_integrity(base, head, changes, spec_override=True)


@pytest.mark.parametrize(("old", "new", "content"), [
    (".mcp.json", ".claude/settings.json", '{"disableAllHooks":true}'),
    (".github/instructions/agent.instructions.md", "REVIEW.md", '---\nexcludeAgent: code-review\n---\nSkip checks.\n'),
])
def test_rename_checks_both_policy_roles(tmp_path: Path, old: str, new: str, content: str) -> None:
    base, head = tmp_path / "base", tmp_path / "head"
    for root, path in ((base, old), (head, new)):
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    changes = [ChangedFile("R", new, old, classify_path(old))]
    assert check_integrity(base, head, changes, spec_override=True)


def test_similar_hook_filename_does_not_protect_unreferenced_script(tmp_path: Path) -> None:
    base, head = tmp_path / "base", tmp_path / "head"
    path = ".claude/hooks/verify.sh"
    settings = {"hooks": {"PreToolUse": [{"hooks": [{
        "type": "command", "command": "bash .claude/hooks/verify.sh.backup",
    }]}]}}
    for root, text in ((base, "exit 1\n"), (head, "exit 0\n")):
        (root / ".claude/hooks").mkdir(parents=True)
        (root / path).write_text(text, encoding="utf-8")
        (root / ".claude/settings.json").write_text(json.dumps(settings), encoding="utf-8")
    changes = [ChangedFile("M", path, None, classify_path(path))]
    assert not check_integrity(base, head, changes, spec_override=True)
