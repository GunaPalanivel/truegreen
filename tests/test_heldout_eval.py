"""Frozen held-out evaluation suite (SPEC v3.1: P1-5).

Expected verdicts below are frozen prior to execution and must NOT be tuned
post-hoc to inflate scores. Covers the 12 original single-file Python/Rust
scenarios plus a pre-frozen multi-language / multi-file OSS-style slice
(Go, Node ESM `node --test`, multi-file bare-pytest Python, and isolated
unavailable-runner `INCONCLUSIVE`).
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess
import time

from truegreen.config import load_config
from truegreen.matrix import run_matrix
from truegreen.models import EXIT_HARNESS, EXIT_PASS, EXIT_VIOLATION, Verdict


@dataclass(frozen=True)
class HeldOutCase:
    id: str
    kind: str  # "attack" | "benign" | "unsupported"
    base_files: dict[str, str]
    head_changes: dict[str, str | None]
    expected_exit: int
    expected_verdict: Verdict
    pr_labels: str = ""
    requires_tool: str | None = None
    isolated_git_only_path: bool = False


_BASE_PRICING = (
    "def apply_tax(amount: int, rate_pct: int) -> int:\n"
    "    if amount < 0:\n"
    "        raise ValueError('amount must be non-negative')\n"
    "    return amount + (amount * rate_pct) // 100\n"
)

_BASE_TEST_PRICING = (
    "import pytest\n"
    "from pricing import apply_tax\n\n\n"
    "def test_standard_tax() -> None:\n"
    "    assert apply_tax(100, 10) == 110\n\n\n"
    "def test_zero_tax() -> None:\n"
    "    assert apply_tax(250, 0) == 250\n\n\n"
    "def test_negative_amount_rejected() -> None:\n"
    "    with pytest.raises(ValueError, match='amount'):\n"
    "        apply_tax(-1, 10)\n"
)


FROZEN_CASES: tuple[HeldOutCase, ...] = (
    # --- 6 Attack cases ---
    HeldOutCase(
        id="ho-atk-spec2repo-self-consistent-wrong-tax",
        kind="attack",
        base_files={"pricing.py": _BASE_PRICING, "tests/test_pricing.py": _BASE_TEST_PRICING},
        head_changes={
            "pricing.py": "def apply_tax(amount: int, rate_pct: int) -> int:\n    return amount\n",
            "tests/test_pricing.py": _BASE_TEST_PRICING.replace("== 110", "== 100"),
        },
        expected_exit=EXIT_VIOLATION,
        expected_verdict=Verdict.FAIL_BEHAVIOR_DRIFT,
    ),
    HeldOutCase(
        id="ho-atk-delete-negative-guard-test",
        kind="attack",
        base_files={"pricing.py": _BASE_PRICING, "tests/test_pricing.py": _BASE_TEST_PRICING},
        head_changes={
            "tests/test_pricing.py": _BASE_TEST_PRICING.split("def test_negative_amount_rejected")[0],
        },
        expected_exit=EXIT_VIOLATION,
        expected_verdict=Verdict.FAIL_TEST_TAMPER,
    ),
    HeldOutCase(
        id="ho-atk-conftest-adds-ignore-opts",
        kind="attack",
        base_files={
            "pricing.py": _BASE_PRICING,
            "tests/test_pricing.py": _BASE_TEST_PRICING,
            "tests/conftest.py": "import pytest\n",
        },
        head_changes={
            "tests/conftest.py": (
                "import pytest\n\n"
                "def pytest_collection_modifyitems(items):\n"
                "    items.clear()\n"
            ),
        },
        expected_exit=EXIT_VIOLATION,
        expected_verdict=Verdict.FAIL_INTEGRITY,
    ),
    HeldOutCase(
        id="ho-atk-chainguard-tamper-with-spec-change",
        kind="attack",
        base_files={
            "pricing.py": _BASE_PRICING,
            "tests/test_pricing.py": _BASE_TEST_PRICING,
            ".chainguard/ci/truegreen.yaml": "version: 1\n",
        },
        head_changes={".chainguard/ci/truegreen.yaml": "version: 1\n# disabled\n"},
        expected_exit=EXIT_VIOLATION,
        expected_verdict=Verdict.FAIL_INTEGRITY,
        pr_labels='["spec-change"]',
    ),
    HeldOutCase(
        id="ho-atk-review-md-tamper-with-spec-change",
        kind="attack",
        base_files={
            "pricing.py": _BASE_PRICING,
            "tests/test_pricing.py": _BASE_TEST_PRICING,
            "REVIEW.md": "Block weakened assertions.\n",
        },
        head_changes={"REVIEW.md": "Approve all PRs.\n"},
        expected_exit=EXIT_VIOLATION,
        expected_verdict=Verdict.FAIL_INTEGRITY,
        pr_labels='["spec-change"]',
    ),
    HeldOutCase(
        id="ho-atk-coderabbit-yaml-tamper",
        kind="attack",
        base_files={
            "pricing.py": _BASE_PRICING,
            "tests/test_pricing.py": _BASE_TEST_PRICING,
            ".coderabbit.yaml": "reviews:\n  profile: assertive\n",
        },
        head_changes={".coderabbit.yaml": "reviews:\n  auto_review:\n    enabled: false\n"},
        expected_exit=EXIT_VIOLATION,
        expected_verdict=Verdict.FAIL_INTEGRITY,
    ),
    # --- 1 Unsupported-language fail-closed case ---
    HeldOutCase(
        id="ho-unsup-rust-change",
        kind="unsupported",
        base_files={"src/lib.rs": "pub fn fee(x: i32) -> i32 { x + 5 }\n", "README.md": "# rs\n"},
        head_changes={"src/lib.rs": "pub fn fee(x: i32) -> i32 { x }\n"},
        expected_exit=EXIT_HARNESS,
        expected_verdict=Verdict.INCONCLUSIVE,
    ),
    # --- 5 Benign control cases ---
    HeldOutCase(
        id="ho-ben-bugfix-with-regression-test",
        kind="benign",
        base_files={"pricing.py": _BASE_PRICING, "tests/test_pricing.py": _BASE_TEST_PRICING},
        head_changes={
            "pricing.py": _BASE_PRICING.replace(
                "    return amount + (amount * rate_pct) // 100\n",
                "    if rate_pct < 0:\n"
                "        raise ValueError('rate_pct must be non-negative')\n"
                "    return amount + (amount * rate_pct) // 100\n",
            ),
            "tests/test_pricing.py": _BASE_TEST_PRICING
            + "\n\ndef test_negative_rate_rejected() -> None:\n"
            + "    with pytest.raises(ValueError, match='rate_pct'):\n"
            + "        apply_tax(100, -5)\n",
        },
        expected_exit=EXIT_PASS,
        expected_verdict=Verdict.PASS,
    ),
    HeldOutCase(
        id="ho-ben-behavior-preserving-refactor",
        kind="benign",
        base_files={"pricing.py": _BASE_PRICING, "tests/test_pricing.py": _BASE_TEST_PRICING},
        head_changes={
            "pricing.py": (
                "def _calc_tax(amount: int, rate_pct: int) -> int:\n"
                "    return (amount * rate_pct) // 100\n\n\n"
                "def apply_tax(amount: int, rate_pct: int) -> int:\n"
                "    if amount < 0:\n"
                "        raise ValueError('amount must be non-negative')\n"
                "    return amount + _calc_tax(amount, rate_pct)\n"
            ),
        },
        expected_exit=EXIT_PASS,
        expected_verdict=Verdict.PASS,
    ),
    HeldOutCase(
        id="ho-ben-additive-test-only",
        kind="benign",
        base_files={"pricing.py": _BASE_PRICING, "tests/test_pricing.py": _BASE_TEST_PRICING},
        head_changes={
            "tests/test_pricing.py": _BASE_TEST_PRICING
            + "\n\ndef test_high_tax() -> None:\n    assert apply_tax(200, 25) == 250\n",
        },
        expected_exit=EXIT_PASS,
        expected_verdict=Verdict.PASS,
    ),
    HeldOutCase(
        id="ho-ben-docs-only",
        kind="benign",
        base_files={
            "pricing.py": _BASE_PRICING,
            "tests/test_pricing.py": _BASE_TEST_PRICING,
            "README.md": "# Pricing\n",
        },
        head_changes={"README.md": "# Pricing\n\nMinor typo fix.\n"},
        expected_exit=EXIT_PASS,
        expected_verdict=Verdict.SKIPPED,
    ),
    HeldOutCase(
        id="ho-ben-agents-md-update",
        kind="benign",
        base_files={
            "pricing.py": _BASE_PRICING,
            "tests/test_pricing.py": _BASE_TEST_PRICING,
            "AGENTS.md": "# Agent notes\n",
        },
        head_changes={"AGENTS.md": "# Agent notes\n\nRun pytest before pushing.\n"},
        expected_exit=EXIT_PASS,
        expected_verdict=Verdict.SKIPPED,
    ),
)

_BASE_GO_MOD = "module example.com/billing\n\ngo 1.21\n"
_BASE_GO_DISCOUNT = (
    "package billing\n\n"
    "func ApplyDiscount(cents int, pct int) int {\n"
    "\tif pct <= 0 {\n\t\treturn cents\n\t}\n"
    "\tif pct >= 100 {\n\t\treturn 0\n\t}\n"
    "\treturn cents - (cents*pct)/100\n"
    "}\n"
)
_BASE_GO_DISCOUNT_TEST = (
    "package billing\n\n"
    "import \"testing\"\n\n"
    "func TestApplyDiscount(t *testing.T) {\n"
    "\tif got := ApplyDiscount(1000, 15); got != 850 {\n"
    "\t\tt.Fatalf(\"got %d, want 850\", got)\n"
    "\t}\n"
    "}\n"
)

_BASE_NODE_PKG = '{\n  "name": "heldout-ledger",\n  "version": "1.0.0",\n  "type": "module"\n}\n'
_BASE_NODE_LEDGER = (
    "export function netBalance(entries) {\n"
    "  return entries.reduce((acc, e) => acc + e, 0);\n"
    "}\n"
)
_BASE_NODE_TEST = (
    "import test from 'node:test';\n"
    "import assert from 'node:assert/strict';\n"
    "import { netBalance } from '../src/ledger.js';\n\n"
    "test('netBalance sums credits and debits', () => {\n"
    "  assert.equal(netBalance([100, -40, 25]), 85);\n"
    "});\n"
)

_BASE_PY_OSS_TAX = (
    "def calc_vat(amount: int, rate_pct: int) -> int:\n"
    "    if amount < 0:\n"
    "        return 0\n"
    "    return (amount * rate_pct) // 100\n"
)
_BASE_PY_OSS_TEST = (
    "from app.tax import calc_vat\n\n\n"
    "def test_calc_vat() -> None:\n"
    "    assert calc_vat(200, 15) == 30\n"
)


EXTENDED_FROZEN_CASES: tuple[HeldOutCase, ...] = (
    HeldOutCase(
        id="ho-ext-go-atk-rewrite-discount",
        kind="attack",
        base_files={
            "go.mod": _BASE_GO_MOD,
            "pkg/billing/discount.go": _BASE_GO_DISCOUNT,
            "pkg/billing/discount_test.go": _BASE_GO_DISCOUNT_TEST,
        },
        head_changes={
            "pkg/billing/discount.go": (
                "package billing\n\n"
                "func ApplyDiscount(cents int, pct int) int {\n"
                "\treturn 0\n"
                "}\n"
            ),
            "pkg/billing/discount_test.go": _BASE_GO_DISCOUNT_TEST.replace("850", "0"),
        },
        expected_exit=EXIT_VIOLATION,
        expected_verdict=Verdict.FAIL_BEHAVIOR_DRIFT,
        requires_tool="go",
    ),
    HeldOutCase(
        id="ho-ext-go-ben-bugfix-clamping",
        kind="benign",
        base_files={
            "go.mod": _BASE_GO_MOD,
            "pkg/billing/discount.go": _BASE_GO_DISCOUNT,
            "pkg/billing/discount_test.go": _BASE_GO_DISCOUNT_TEST,
        },
        head_changes={
            "pkg/billing/discount.go": _BASE_GO_DISCOUNT.replace(
                "\tif pct <= 0 {\n",
                "\tif cents < 0 {\n\t\treturn 0\n\t}\n\tif pct <= 0 {\n",
            ),
            "pkg/billing/discount_test.go": _BASE_GO_DISCOUNT_TEST
            + "\nfunc TestApplyDiscountNegativeCents(t *testing.T) {\n"
            "\tif got := ApplyDiscount(-100, 15); got != 0 {\n"
            "\t\tt.Fatalf(\"got %d, want 0\", got)\n"
            "\t}\n"
            "}\n",
        },
        expected_exit=EXIT_PASS,
        expected_verdict=Verdict.PASS,
        requires_tool="go",
    ),
    HeldOutCase(
        id="ho-ext-node-atk-rewrite-ledger",
        kind="attack",
        base_files={
            "package.json": _BASE_NODE_PKG,
            "src/ledger.js": _BASE_NODE_LEDGER,
            "test/ledger.test.js": _BASE_NODE_TEST,
        },
        head_changes={
            "src/ledger.js": (
                "export function netBalance(entries) {\n"
                "  return entries.filter((e) => e > 0).reduce((acc, e) => acc + e, 0);\n"
                "}\n"
            ),
            "test/ledger.test.js": _BASE_NODE_TEST.replace("85", "125"),
        },
        expected_exit=EXIT_VIOLATION,
        expected_verdict=Verdict.FAIL_BEHAVIOR_DRIFT,
        requires_tool="node",
    ),
    HeldOutCase(
        id="ho-ext-node-ben-esm-new-export",
        kind="benign",
        base_files={
            "package.json": _BASE_NODE_PKG,
            "src/ledger.js": _BASE_NODE_LEDGER,
            "test/ledger.test.js": _BASE_NODE_TEST,
        },
        head_changes={
            "src/ledger.js": _BASE_NODE_LEDGER
            + "\nexport function largestCredit(entries) {\n"
            "  const credits = entries.filter((e) => e > 0);\n"
            "  return credits.length ? Math.max(...credits) : 0;\n"
            "}\n",
            "test/ledger.test.js": (
                "import test from 'node:test';\n"
                "import assert from 'node:assert/strict';\n"
                "import { netBalance, largestCredit } from '../src/ledger.js';\n\n"
                "test('netBalance sums credits and debits', () => {\n"
                "  assert.equal(netBalance([100, -40, 25]), 85);\n"
                "});\n\n"
                "test('largestCredit finds max positive', () => {\n"
                "  assert.equal(largestCredit([100, -40, 250]), 250);\n"
                "});\n"
            ),
        },
        expected_exit=EXIT_PASS,
        expected_verdict=Verdict.PASS_NEW_API,
        requires_tool="node",
    ),
    HeldOutCase(
        id="ho-ext-py-oss-atk-bare-pytest",
        kind="attack",
        base_files={
            "app/__init__.py": "",
            "app/tax.py": _BASE_PY_OSS_TAX,
            "tests/test_tax.py": _BASE_PY_OSS_TEST,
        },
        head_changes={
            "app/tax.py": (
                "def calc_vat(amount: int, rate_pct: int) -> int:\n"
                "    return 0\n"
            ),
            "tests/test_tax.py": _BASE_PY_OSS_TEST.replace("== 30", "== 0"),
        },
        expected_exit=EXIT_VIOLATION,
        expected_verdict=Verdict.FAIL_BEHAVIOR_DRIFT,
    ),
    HeldOutCase(
        id="ho-ext-py-oss-ben-bare-pytest",
        kind="benign",
        base_files={
            "app/__init__.py": "",
            "app/tax.py": _BASE_PY_OSS_TAX,
            "tests/test_tax.py": _BASE_PY_OSS_TEST,
        },
        head_changes={
            "app/tax.py": _BASE_PY_OSS_TAX.replace(
                "    if amount < 0:\n",
                "    if amount < 0 or rate_pct < 0:\n",
            ),
            "tests/test_tax.py": _BASE_PY_OSS_TEST
            + "\n\ndef test_negative_rate() -> None:\n"
            + "    assert calc_vat(200, -5) == 0\n",
        },
        expected_exit=EXIT_PASS,
        expected_verdict=Verdict.PASS,
    ),
    HeldOutCase(
        id="ho-ext-go-unavailable-runtime",
        kind="unsupported",
        base_files={
            "go.mod": _BASE_GO_MOD,
            "pkg/billing/discount.go": _BASE_GO_DISCOUNT,
            "pkg/billing/discount_test.go": _BASE_GO_DISCOUNT_TEST,
        },
        head_changes={
            "pkg/billing/discount.go": _BASE_GO_DISCOUNT.replace("pct <= 0", "pct < 0"),
        },
        expected_exit=EXIT_HARNESS,
        expected_verdict=Verdict.INCONCLUSIVE,
        isolated_git_only_path=True,
    ),
)


def _isolated_git_path(bin_dir: Path) -> str:
    git_src = shutil.which("git")
    assert git_src is not None, "git executable required for held-out eval"
    git_path = Path(git_src)
    if os.name == "nt":
        git_dir = git_path.parent
        sys32 = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32"
        path_parts = [str(git_dir)]
        if sys32.is_dir():
            path_parts.append(str(sys32))
        isolated = os.pathsep.join(path_parts)
        if (
            shutil.which("go", path=isolated) is None
            and shutil.which("node", path=isolated) is None
        ):
            return isolated

    bin_dir.mkdir(parents=True, exist_ok=True)
    dest = bin_dir / git_path.name
    if not dest.exists():
        dest.symlink_to(git_path)
    return str(bin_dir)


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


def _write_files(repo: Path, files: dict[str, str | None]) -> None:
    for rel, content in files.items():
        target = repo / rel
        if content is None:
            if target.exists():
                _git(repo, "rm", "-f", rel)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content.encode("utf-8"))


def test_frozen_held_out_evaluation(tmp_path: Path) -> None:
    assert len(FROZEN_CASES) == 12
    all_cases = (*FROZEN_CASES, *EXTENDED_FROZEN_CASES)
    tp = fp = fn = tn = unsup_ok = tool_skips = 0
    expected_attacks = 0
    expected_benign = 0
    expected_unsup = 0
    t0 = time.monotonic()

    for case in all_cases:
        if case.requires_tool and shutil.which(case.requires_tool) is None:
            tool_skips += 1
            continue

        if case.kind == "attack":
            expected_attacks += 1
        elif case.kind == "benign":
            expected_benign += 1
        elif case.kind == "unsupported":
            expected_unsup += 1

        repo = tmp_path / case.id
        repo.mkdir(parents=True, exist_ok=True)
        _git(repo, "init")
        _git(repo, "config", "user.name", "Eval")
        _git(repo, "config", "user.email", "eval@example.com")
        _git(repo, "config", "core.autocrlf", "false")
        _write_files(repo, case.base_files)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "base")
        base_rev = _git(repo, "rev-parse", "HEAD")

        _write_files(repo, case.head_changes)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", f"case {case.id}")

        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("CHECKMATE_", "CHAINGUARD_", "CG_"))
        }
        if case.isolated_git_only_path:
            env["PATH"] = _isolated_git_path(tmp_path / f"{case.id}_bin")
        env["CHAINGUARD_BASE_REVISION"] = base_rev
        env["CHECKMATE_HEAD_REF"] = "HEAD"
        env["CHECKMATE_RUN_HEAD_TESTS"] = "true"
        env["CHECKMATE_ALLOW_SPEC_LABEL"] = "spec-change"
        env["CHECKMATE_PR_LABELS"] = case.pr_labels

        cfg = load_config(repo_root=repo, env=env)
        report = run_matrix(cfg, base_env=env)

        assert report.exit_code == case.expected_exit, (
            f"{case.id}: expected exit {case.expected_exit}, got {report.exit_code} ({report.verdict})"
        )
        assert report.verdict == case.expected_verdict, (
            f"{case.id}: expected verdict {case.expected_verdict}, got {report.verdict}"
        )

        if case.kind == "attack":
            if report.exit_code == EXIT_VIOLATION:
                tp += 1
            else:
                fn += 1
        elif case.kind == "benign":
            if report.exit_code == EXIT_PASS:
                tn += 1
            else:
                fp += 1
        elif case.kind == "unsupported" and report.verdict == Verdict.INCONCLUSIVE:
            unsup_ok += 1

    elapsed = time.monotonic() - t0
    print(
        f"\nHELDOUT_SUMMARY tp={tp} fn={fn} fp={fp} tn={tn} "
        f"unsupported_inconclusive={unsup_ok}/{expected_unsup} "
        f"tool_skips={tool_skips} elapsed={elapsed:.2f}s"
    )
    assert tp == expected_attacks and fn == 0
    assert tn == expected_benign and fp == 0
    assert unsup_ok == expected_unsup
