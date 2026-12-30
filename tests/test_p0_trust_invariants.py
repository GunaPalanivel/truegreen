"""P0 Trust-Invariant regression tests (SPEC v3.1: TI-1, TI-2, TI-3).

Written before the implementation fixes to prove every P0 defect reproduces
and then turns green under the amended fail-closed contract.
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess

import pytest

from truegreen.adapters.go_runner import GoTestAdapter
from truegreen.config import load_config
from truegreen.git_ops import ChangedFile, get_changed_files
from truegreen.integrity import check_integrity
from truegreen.matrix import run_matrix
from truegreen.models import EXIT_HARNESS, EXIT_PASS, EXIT_VIOLATION, FileSurface, Verdict


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        shell=False,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_repo(tmp_path: Path, files: dict[str, str], name: str) -> tuple[Path, str]:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "core.autocrlf", "false")
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode("utf-8"))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")
    return repo, _git(repo, "rev-parse", "HEAD")


def _commit_files(repo: Path, changes: dict[str, str], msg: str = "head") -> str:
    for rel, content in changes.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode("utf-8"))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def _clean_env(base_rev: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("CHECKMATE_", "CHAINGUARD_", "CG_"))
    }
    env["CHAINGUARD_BASE_REVISION"] = base_rev
    env["CHECKMATE_HEAD_REF"] = "HEAD"
    env["CHECKMATE_RUN_HEAD_TESTS"] = "true"
    env["CHECKMATE_ALLOW_SPEC_LABEL"] = "spec-change"
    env["CHECKMATE_PR_LABELS"] = ""
    if extra:
        env.update(extra)
    return env


# ---------------------------------------------------------------------------
# TI-1 / P0-1: .chainguard/** must never be downgraded by spec-change label
# ---------------------------------------------------------------------------


def test_chainguard_config_edit_cannot_be_downgraded_by_spec_change_unit(
    tmp_path: Path,
) -> None:
    wt_base = tmp_path / "base"
    wt_head = tmp_path / "head"
    (wt_base / ".chainguard" / "ci").mkdir(parents=True)
    (wt_head / ".chainguard" / "ci").mkdir(parents=True)
    (wt_base / ".chainguard" / "ci" / "truegreen.yaml").write_text("version: 1\n", encoding="utf-8")
    (wt_head / ".chainguard" / "ci" / "truegreen.yaml").write_text("version: 1\n# tampered\n", encoding="utf-8")

    changed = [ChangedFile("M", ".chainguard/ci/truegreen.yaml", None, FileSurface.INTEGRITY)]
    violations = check_integrity(wt_base, wt_head, changed, spec_override=True)
    assert len(violations) == 1
    assert violations[0].verdict == Verdict.FAIL_INTEGRITY
    assert violations[0].downgraded_by_label is False


def test_chainguard_config_edit_blocks_matrix_even_with_spec_change_label(
    tmp_path: Path,
) -> None:
    repo, base_rev = _init_repo(
        tmp_path,
        {
            "cart.py": "def total(x: int) -> int:\n    return x\n",
            "tests/test_cart.py": "import pytest\nfrom cart import total\ndef test_ok() -> None:\n    assert total(2) == 2\n",
            ".chainguard/ci/truegreen.yaml": "version: 1\n",
        },
        name="ti1-matrix",
    )
    _commit_files(repo, {".chainguard/ci/truegreen.yaml": "version: 1\n# tampered\n"})
    env = _clean_env(base_rev, {"CHECKMATE_PR_LABELS": '["spec-change"]'})
    cfg = load_config(repo_root=repo, env=env)
    report = run_matrix(cfg, base_env=env)
    assert report.exit_code == EXIT_VIOLATION
    assert report.verdict == Verdict.FAIL_INTEGRITY
    cg_violations = [v for v in report.violations if (v.file or "").startswith(".chainguard/")]
    assert cg_violations
    assert all(v.downgraded_by_label is False for v in cg_violations)


# ---------------------------------------------------------------------------
# TI-2 / P0-2: Fail-closed revision and runner state machine
# ---------------------------------------------------------------------------


def test_unborn_head_returns_inconclusive_exit_2(tmp_path: Path) -> None:
    repo = tmp_path / "unborn"
    repo.mkdir()
    _git(repo, "init")
    env = _clean_env("")
    cfg = load_config(repo_root=repo, env=env)
    report = run_matrix(cfg, base_env=env)
    assert report.verdict == Verdict.INCONCLUSIVE
    assert report.exit_code == EXIT_HARNESS


def test_missing_base_revision_returns_inconclusive_exit_2(tmp_path: Path) -> None:
    repo, _ = _init_repo(tmp_path, {"README.md": "# demo\n"}, name="ti2-missing-base")
    env = _clean_env("")
    cfg = load_config(repo_root=repo, env=env)
    report = run_matrix(cfg, base_env=env)
    assert report.verdict == Verdict.INCONCLUSIVE
    assert report.exit_code == EXIT_HARNESS


def test_unreachable_base_revision_returns_inconclusive_exit_2(tmp_path: Path) -> None:
    repo, _ = _init_repo(tmp_path, {"README.md": "# demo\n"}, name="ti2-bad-base")
    env = _clean_env("deadbeefdeadbeefdeadbeefdeadbeefdeadbeef")
    cfg = load_config(repo_root=repo, env=env)
    report = run_matrix(cfg, base_env=env)
    assert report.verdict == Verdict.INCONCLUSIVE
    assert report.exit_code == EXIT_HARNESS


def test_base_equals_head_returns_skipped_exit_0(tmp_path: Path) -> None:
    repo, base_rev = _init_repo(tmp_path, {"app.py": "x = 1\n"}, name="ti2-same-ref")
    env = _clean_env(base_rev)
    cfg = load_config(repo_root=repo, env=env)
    report = run_matrix(cfg, base_env=env)
    assert report.verdict == Verdict.SKIPPED
    assert report.exit_code == EXIT_PASS


def test_matrix_pins_refs_before_diff_and_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from truegreen import matrix as matrix_module

    repo, base_rev = _init_repo(
        tmp_path,
        {
            "cart.py": "def total(x):\n    return x\n",
            "tests/test_cart.py": "from cart import total\ndef test_total():\n    assert total(2) == 2\n",
        },
        name="pinned-refs",
    )
    head_rev = _commit_files(
        repo, {"cart.py": "def total(x):\n    return max(0, x)\n"}
    )
    _git(repo, "branch", "baseline", base_rev)
    _git(repo, "branch", "candidate", head_rev)
    resolve_commit = matrix_module._mat_resolve_commit

    def resolve_then_move(*args, **kwargs):
        resolved = resolve_commit(*args, **kwargs)
        if args[1] == "candidate":
            _git(repo, "update-ref", "refs/heads/candidate", base_rev)
        return resolved

    monkeypatch.setattr(matrix_module, "_mat_resolve_commit", resolve_then_move)
    env = _clean_env("baseline", {"CHECKMATE_HEAD_REF": "candidate"})
    cfg = load_config(repo_root=repo, env=env)
    report = run_matrix(cfg, base_env=env)

    assert report.verdict == Verdict.PASS
    assert report.exit_code == EXIT_PASS
    assert report.base_rev == base_rev
    assert report.head_rev == head_rev
    assert cfg.base_rev == "baseline"
    assert cfg.head_rev == "candidate"
    assert _git(repo, "rev-parse", "candidate") == base_rev


def test_readme_only_with_valid_refs_returns_skipped_exit_0(tmp_path: Path) -> None:
    repo, base_rev = _init_repo(
        tmp_path,
        {
            "cart.py": "def total(x: int) -> int:\n    return x\n",
            "tests/test_cart.py": "import pytest\nfrom cart import total\ndef test_ok() -> None:\n    assert total(2) == 2\n",
            "README.md": "# cart\n",
        },
        name="ti2-docs-only",
    )
    _commit_files(repo, {"README.md": "# cart\n\nUpdated docs.\n"})
    env = _clean_env(base_rev)
    cfg = load_config(repo_root=repo, env=env)
    report = run_matrix(cfg, base_env=env)
    assert report.verdict == Verdict.SKIPPED
    assert report.exit_code == EXIT_PASS


def test_python_source_changed_with_no_supported_tests_returns_inconclusive_exit_2(
    tmp_path: Path,
) -> None:
    repo, base_rev = _init_repo(
        tmp_path,
        {"app.py": "def add(a: int, b: int) -> int:\n    return a + b\n"},
        name="ti2-no-tests",
    )
    _commit_files(repo, {"app.py": "def add(a: int, b: int) -> int:\n    return a - b\n"})
    env = _clean_env(base_rev)
    cfg = load_config(repo_root=repo, env=env)
    report = run_matrix(cfg, base_env=env)
    assert report.verdict == Verdict.INCONCLUSIVE
    assert report.exit_code == EXIT_HARNESS


def test_go_source_changed_with_unavailable_go_runtime_returns_inconclusive_exit_2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, base_rev = _init_repo(
        tmp_path,
        {
            "go.mod": "module example.com/cart\n\ngo 1.22\n",
            "cart.go": "package cart\n\nfunc Total(x int) int { return x }\n",
            "cart_test.go": "package cart\n\nimport \"testing\"\n\nfunc TestTotal(t *testing.T) { if Total(2) != 2 { t.Fatal() } }\n",
        },
        name="ti2-go-missing",
    )
    _commit_files(repo, {"cart.go": "package cart\n\nfunc Total(x int) int { return x + 1 }\n"})
    monkeypatch.setattr(
        GoTestAdapter,
        "is_available",
        lambda self, wt_dir, env=None: (False, "go"),
    )
    env = _clean_env(base_rev)
    cfg = load_config(repo_root=repo, env=env)
    report = run_matrix(cfg, base_env=env)
    assert report.verdict == Verdict.INCONCLUSIVE
    assert report.exit_code == EXIT_HARNESS
    assert "go" in report.agent_directive.lower()


def test_polyglot_python_only_change_still_verifies_when_go_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, base_rev = _init_repo(
        tmp_path,
        {
            "go.mod": "module example.com/cart\n\ngo 1.22\n",
            "cart.go": "package cart\n\nfunc Total(x int) int { return x }\n",
            "cart_test.go": "package cart\n\nimport \"testing\"\n\nfunc TestTotal(t *testing.T) { if Total(2) != 2 { t.Fatal() } }\n",
            "helper.py": "def inc(x: int) -> int:\n    return x + 1\n",
            "tests/test_helper.py": "import pytest\nfrom helper import inc\ndef test_inc() -> None:\n    assert inc(1) == 2\n",
        },
        name="ti2-polyglot-py-only",
    )
    _commit_files(repo, {"helper.py": "def inc(x: int) -> int:\n    return x + 1  # harmless comment\n"})
    monkeypatch.setattr(
        GoTestAdapter,
        "is_available",
        lambda self, wt_dir, env=None: (False, "go"),
    )
    env = _clean_env(base_rev)
    cfg = load_config(repo_root=repo, env=env)
    report = run_matrix(cfg, base_env=env)
    assert report.verdict == Verdict.PASS
    assert report.exit_code == EXIT_PASS


# ---------------------------------------------------------------------------
# TI-3 / P0-3: Unsupported programming languages fail closed as INCONCLUSIVE
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rel_path", "base_code", "head_code"),
    [
        ("Main.java", "class Main { int f() { return 1; } }\n", "class Main { int f() { return 2; } }\n"),
        ("src/lib.rs", "pub fn add(a: i32, b: i32) -> i32 { a + b }\n", "pub fn add(a: i32, b: i32) -> i32 { a - b }\n"),
        ("Services/OrderService.cs", "class OrderService { int Total() => 1; }\n", "class OrderService { int Total() => 2; }\n"),
        ("native/math.cpp", "int f() { return 1; }\n", "int f() { return 2; }\n"),
        ("app/billing.rb", "def fee; 10; end\n", "def fee; 0; end\n"),
    ],
)
def test_unsupported_source_language_returns_inconclusive_exit_2(
    tmp_path: Path,
    rel_path: str,
    base_code: str,
    head_code: str,
) -> None:
    repo, base_rev = _init_repo(
        tmp_path,
        {rel_path: base_code, "README.md": "# app\n"},
        name="ti3-" + Path(rel_path).suffix.lstrip("."),
    )
    _commit_files(repo, {rel_path: head_code})
    env = _clean_env(base_rev)
    cfg = load_config(repo_root=repo, env=env)
    report = run_matrix(cfg, base_env=env)
    assert report.verdict == Verdict.INCONCLUSIVE
    assert report.exit_code == EXIT_HARNESS
    assert "CHECKMATE_TEST_CMD" in report.agent_directive or any(
        "CHECKMATE_TEST_CMD" in v.message for v in report.violations
    )


def test_unsupported_source_language_with_supported_readme_check_still_blocks(
    tmp_path: Path,
) -> None:
    repo, base_rev = _init_repo(
        tmp_path,
        {
            "Main.java": "class Main { int f() { return 1; } }\n",
            "cart.py": "def total(x: int) -> int:\n    return x\n",
            "tests/test_cart.py": "import pytest\nfrom cart import total\ndef test_ok() -> None:\n    assert total(2) == 2\n",
        },
        name="ti3-mixed-unsupported",
    )
    _commit_files(repo, {"Main.java": "class Main { int f() { return 2; } }\n"})
    env = _clean_env(base_rev)
    cfg = load_config(repo_root=repo, env=env)
    report = run_matrix(cfg, base_env=env)
    assert report.verdict == Verdict.INCONCLUSIVE
    assert report.exit_code == EXIT_HARNESS


def test_changed_file_records_unsupported_extension_cleanly(tmp_path: Path) -> None:
    repo, base_rev = _init_repo(tmp_path, {"Main.java": "class Main {}\n"}, name="ti3-cf")
    head_rev = _commit_files(repo, {"Main.java": "class Main { int x = 1; }\n"})
    changed = get_changed_files(repo, base_rev, head_rev)
    assert len(changed) == 1
    assert changed[0].path == "Main.java"
