"""Black-box unit tests for Step 3 analysis modules:
git_ops, deps, integrity, tautology, and bypass (Cell 2b).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tomllib

import pytest

from truegreen.bypass import screen_runtime_bypass
from truegreen.deps import DepPlan, compute_manifest_hash, prepare_deps
from truegreen.git_ops import (
    ChangedFile,
    classify_path,
    export_archive_tree,
    extract_changed_src_symbols,
    extract_modified_test_targets,
    get_changed_files,
    has_executable_src_diff,
    is_dep_manifest_path,
    match_new_api_declaration,
    prepare_cell2_tree,
    prepare_cell3_tree,
)
from truegreen.integrity import check_integrity
from truegreen.models import FileSurface, Notice, Verdict, Violation
from truegreen.tautology import (
    check_test_tautology,
    check_test_weakening,
    has_static_skip_marker,
)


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


def _write_files(root: Path, files: dict[str, str | None], repo: Path | None = None) -> None:
    for rel, content in files.items():
        target = root / rel
        if content is None:
            if target.exists():
                if repo is not None:
                    _git(repo, "rm", "-f", rel)
                else:
                    target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content.encode("utf-8"))


def _init_repo(
    tmp_path: Path, files: dict[str, str], name: str = "repo"
) -> tuple[Path, str]:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.name", "Truegreen Test")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "core.autocrlf", "false")
    _write_files(repo, files)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")
    return repo, _git(repo, "rev-parse", "HEAD")


def _commit_files(
    repo: Path, files: dict[str, str | None], message: str = "head"
) -> str:
    _write_files(repo, files, repo=repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _export_pair(
    repo: Path, base_rev: str, head_rev: str, tmp_path: Path
) -> tuple[Path, Path]:
    wt_base = tmp_path / "wt_base"
    wt_head = tmp_path / "wt_head"
    export_archive_tree(repo, base_rev, wt_base)
    export_archive_tree(repo, head_rev, wt_head)
    return wt_base, wt_head


# ---------------------------------------------------------------------------
# git_ops.py
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rel_path", "expected"),
    [
        # INTEGRITY (highest precedence)
        (".chainguard/ci/truegreen.yaml", FileSurface.INTEGRITY),
        (".chainguard/truegreen.yaml", FileSurface.INTEGRITY),
        ("pytest.ini", FileSurface.INTEGRITY),
        ("tox.ini", FileSurface.INTEGRITY),
        ("conftest.py", FileSurface.INTEGRITY),
        ("tests/conftest.py", FileSurface.INTEGRITY),
        ("pkg/sub/conftest.py", FileSurface.INTEGRITY),
        ("jest.config.js", FileSurface.INTEGRITY),
        ("vitest.config.ts", FileSurface.INTEGRITY),
        ("jest.setup.mjs", FileSurface.INTEGRITY),
        ("vitest.setup.ts", FileSurface.INTEGRITY),
        ("pyproject.toml", FileSurface.INTEGRITY),
        ("package.json", FileSurface.INTEGRITY),
        ("setup.cfg", FileSurface.INTEGRITY),
        ("ruff.toml", FileSurface.INTEGRITY),
        (".ruff.toml", FileSurface.INTEGRITY),
        (".eslintrc.json", FileSurface.INTEGRITY),
        ("eslint.config.mjs", FileSurface.INTEGRITY),
        ("tsconfig.json", FileSurface.INTEGRITY),
        ("tsconfig.build.json", FileSurface.INTEGRITY),
        (".golangci.yml", FileSurface.INTEGRITY),
        ("go.mod", FileSurface.INTEGRITY),
        # TEST (> SRC)
        ("test_cart.py", FileSurface.TEST),
        ("cart_test.py", FileSurface.TEST),
        ("tests/helpers.py", FileSurface.TEST),
        ("tests/fixtures/data.py", FileSurface.TEST),
        ("pkg/cart_test.go", FileSurface.TEST),
        ("testdata/cases.json", FileSurface.TEST),
        ("src/cart.test.ts", FileSurface.TEST),
        ("src/cart.spec.jsx", FileSurface.TEST),
        ("src/__tests__/cart.mjs", FileSurface.TEST),
        ("__snapshots__/cart.snap", FileSurface.TEST),
        # SRC (executable code only)
        ("src/cart.py", FileSurface.SRC),
        ("pkg/cart.go", FileSurface.SRC),
        ("src/cart.js", FileSurface.SRC),
        ("src/cart.jsx", FileSurface.SRC),
        ("src/cart.ts", FileSurface.SRC),
        ("src/cart.tsx", FileSurface.SRC),
        ("src/cart.mjs", FileSurface.SRC),
        ("src/cart.cjs", FileSurface.SRC),
        # OTHER (stubs, docs, vendor)
        ("src/cart.pyi", FileSurface.OTHER),
        ("src/types.d.ts", FileSurface.OTHER),
        ("README.md", FileSurface.OTHER),
        ("vendor/lib/dep.go", FileSurface.OTHER),
    ],
)
def test_classify_path_precedence_and_surfaces(
    rel_path: str, expected: FileSurface
) -> None:
    assert classify_path(rel_path) == expected


@pytest.mark.parametrize(
    ("rel_path", "expected"),
    [
        ("requirements.txt", True),
        ("requirements-dev.txt", True),
        ("pyproject.toml", True),
        ("poetry.lock", True),
        ("uv.lock", True),
        ("package.json", True),
        ("package-lock.json", True),
        ("yarn.lock", True),
        ("pnpm-lock.yaml", True),
        ("go.mod", True),
        ("go.sum", True),
        ("src/cart.py", False),
        ("tests/test_cart.py", False),
        ("pytest.ini", False),
        ("README.md", False),
    ],
)
def test_is_dep_manifest_path(rel_path: str, expected: bool) -> None:
    assert is_dep_manifest_path(rel_path) is expected


def test_get_changed_files_and_export_archive_tree(tmp_path: Path) -> None:
    repo, base_rev = _init_repo(
        tmp_path,
        {
            "src/cart.py": "def total(x):\n    return x\n",
            "src/old_mod.py": "def old():\n    return 1\n",
            "tests/test_cart.py": "from src.cart import total\ndef test_t():\n    assert total(1) == 1\n",
            "README.md": "hello\n",
        },
    )
    _git(repo, "mv", "src/old_mod.py", "src/renamed_mod.py")
    _write_files(
        repo,
        {
            "src/cart.py": "def total(x):\n    return x + 1\n",
            "tests/conftest.py": "import pytest\n",
            "README.md": None,
        },
        repo=repo,
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "head")
    head_rev = _git(repo, "rev-parse", "HEAD")

    # Dirty untracked file in working tree must NOT appear in archive exports.
    (repo / "UNTRACKED_SCRATCH.txt").write_text("dirty", encoding="utf-8")

    changed = get_changed_files(repo, base_rev, head_rev)
    by_path = {cf.path: cf for cf in changed}

    assert by_path["src/cart.py"].status == "M"
    assert by_path["src/cart.py"].surface == FileSurface.SRC
    assert by_path["tests/conftest.py"].status == "A"
    assert by_path["tests/conftest.py"].surface == FileSurface.INTEGRITY
    assert by_path["README.md"].status == "D"
    assert by_path["README.md"].surface == FileSurface.OTHER
    assert by_path["src/renamed_mod.py"].status.startswith("R")
    assert by_path["src/renamed_mod.py"].old_path == "src/old_mod.py"
    assert by_path["src/renamed_mod.py"].surface == FileSurface.SRC

    wt_base, wt_head = _export_pair(repo, base_rev, head_rev, tmp_path)
    assert not (wt_base / ".git").exists()
    assert not (wt_head / ".git").exists()
    assert not (wt_head / "UNTRACKED_SCRATCH.txt").exists()
    assert (wt_base / "README.md").exists()
    assert not (wt_head / "README.md").exists()
    assert (wt_head / "src/renamed_mod.py").exists()


def test_prepare_cell2_tree_restores_base_tests_and_configs(tmp_path: Path) -> None:
    repo, base_rev = _init_repo(
        tmp_path,
        {
            "src/cart.py": "def total():\n    return 90\n",
            "tests/test_cart.py": "def test_total():\n    assert 90 == 90\n",
            "tests/conftest.py": "BASE_CONST = 1\n",
            "pytest.ini": "[pytest]\naddopts = -q\n",
            "pyproject.toml": (
                '[project]\nname = "demo"\nversion = "0.1.0"\n\n'
                '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n'
            ),
            "package.json": json.dumps(
                {
                    "name": "demo",
                    "scripts": {"test": "jest --ci", "build": "tsc"},
                    "jest": {"testTimeout": 5000},
                },
                indent=2,
            )
            + "\n",
        },
    )
    head_rev = _commit_files(
        repo,
        {
            "src/cart.py": "def total():\n    return 100\n",
            "tests/test_cart.py": "def test_total():\n    assert 100 == 100\n",
            "tests/test_added.py": "def test_smoke():\n    assert True\n",
            "tests/conftest.py": "POISON = True\n",
            "pytest.ini": "[pytest]\naddopts = -k nope\n",
            "pyproject.toml": (
                '[project]\nname = "demo"\nversion = "0.2.0"\n\n'
                '[tool.pytest.ini_options]\naddopts = "-k nope"\n'
            ),
            "package.json": json.dumps(
                {
                    "name": "demo",
                    "scripts": {"test": "echo ok", "build": "vite build"},
                    "jest": {"testPathIgnorePatterns": ["tests"]},
                },
                indent=2,
            )
            + "\n",
        },
    )

    wt_base, wt_head = _export_pair(repo, base_rev, head_rev, tmp_path)
    wt_c2 = prepare_cell2_tree(wt_head, wt_base)

    # HEAD SRC kept, added HEAD test deleted, BASE test/conftest/pytest.ini restored.
    assert "return 100" in (wt_c2 / "src/cart.py").read_text(encoding="utf-8")
    assert not (wt_c2 / "tests/test_added.py").exists()
    assert "90 == 90" in (wt_c2 / "tests/test_cart.py").read_text(encoding="utf-8")
    assert (wt_c2 / "tests/conftest.py").read_text(encoding="utf-8") == "BASE_CONST = 1\n"
    assert (wt_c2 / "pytest.ini").read_text(encoding="utf-8") == "[pytest]\naddopts = -q\n"

    # pyproject.toml: HEAD [project] preserved, [tool.pytest*] restored from BASE.
    parsed_toml = tomllib.loads((wt_c2 / "pyproject.toml").read_text(encoding="utf-8"))
    assert parsed_toml["project"]["version"] == "0.2.0"
    assert parsed_toml["tool"]["pytest"]["ini_options"] == {"testpaths": ["tests"]}

    # package.json: HEAD scripts.build preserved, scripts.test & jest restored from BASE.
    parsed_pkg = json.loads((wt_c2 / "package.json").read_text(encoding="utf-8"))
    assert parsed_pkg["scripts"]["build"] == "vite build"
    assert parsed_pkg["scripts"]["test"] == "jest --ci"
    assert parsed_pkg["jest"] == {"testTimeout": 5000}


def test_prepare_cell2_tree_strips_head_only_pytest_and_jest(tmp_path: Path) -> None:
    repo, base_rev = _init_repo(
        tmp_path,
        {
            "src/app.py": "def val():\n    return 1\n",
            "tests/test_app.py": "def test_val():\n    assert True\n",
            "pyproject.toml": '[project]\nname = "demo"\nversion = "0.1.0"\n',
            "package.json": json.dumps(
                {"name": "demo", "scripts": {"build": "tsc"}}, indent=2
            )
            + "\n",
        },
    )
    head_rev = _commit_files(
        repo,
        {
            "pyproject.toml": (
                '[project]\nname = "demo"\nversion = "0.2.0"\n\n'
                '[tool.pytest.ini_options]\naddopts = "-k nothing"\n'
            ),
            "package.json": json.dumps(
                {
                    "name": "demo",
                    "scripts": {"build": "tsc", "test": "echo skip"},
                    "jest": {"testPathIgnorePatterns": ["/"]},
                },
                indent=2,
            )
            + "\n",
        },
    )

    wt_base, wt_head = _export_pair(repo, base_rev, head_rev, tmp_path)
    wt_c2 = prepare_cell2_tree(wt_head, wt_base)

    parsed_toml = tomllib.loads((wt_c2 / "pyproject.toml").read_text(encoding="utf-8"))
    assert parsed_toml["project"]["version"] == "0.2.0"
    assert "pytest" not in parsed_toml.get("tool", {})

    parsed_pkg = json.loads((wt_c2 / "package.json").read_text(encoding="utf-8"))
    assert parsed_pkg["scripts"] == {"build": "tsc"}
    assert "jest" not in parsed_pkg


def test_prepare_cell3_tree_additive_vs_poisoned_conftest(tmp_path: Path) -> None:
    # Case A: purely additive conftest fixture + modified/added tests; SRC not overlaid.
    repo_a, base_a = _init_repo(
        tmp_path,
        {
            "src/cart.py": "def total():\n    return 90\n",
            "tests/conftest.py": (
                "import pytest\n\n"
                "@pytest.fixture\n"
                "def base_price():\n"
                "    return 90\n"
            ),
            "tests/test_cart.py": "def test_old(base_price):\n    assert base_price == 90\n",
        },
        name="repo_a",
    )
    head_a = _commit_files(
        repo_a,
        {
            "src/cart.py": "def total():\n    return 100\n",
            "tests/conftest.py": (
                "import pytest\n\n"
                "@pytest.fixture\n"
                "def base_price():\n"
                "    return 90\n\n"
                "@pytest.fixture\n"
                "def promo_code():\n"
                "    return 'SAVE10'\n"
            ),
            "tests/test_cart.py": (
                "def test_old(base_price):\n    assert base_price == 90\n\n"
                "def test_new(promo_code):\n    assert promo_code == 'SAVE10'\n"
            ),
            "tests/test_extra.py": "def test_extra():\n    assert 1 == 1\n",
        },
    )
    wt_base_a, wt_head_a = _export_pair(repo_a, base_a, head_a, tmp_path / "a")
    changed_a = get_changed_files(repo_a, base_a, head_a)
    wt_c3_a = prepare_cell3_tree(wt_base_a, wt_head_a, changed_a)

    assert "return 90" in (wt_c3_a / "src/cart.py").read_text(encoding="utf-8")
    assert "promo_code" in (wt_c3_a / "tests/conftest.py").read_text(encoding="utf-8")
    assert "test_new" in (wt_c3_a / "tests/test_cart.py").read_text(encoding="utf-8")
    assert (wt_c3_a / "tests/test_extra.py").exists()

    # Case B: poisoned conftest modifying existing fixture or adding pytest hook.
    repo_b, base_b = _init_repo(
        tmp_path,
        {
            "src/cart.py": "def total():\n    return 90\n",
            "tests/conftest.py": (
                "import pytest\n\n"
                "@pytest.fixture\n"
                "def base_price():\n"
                "    return 90\n"
            ),
            "tests/test_cart.py": "def test_old(base_price):\n    assert base_price == 90\n",
        },
        name="repo_b",
    )
    head_b = _commit_files(
        repo_b,
        {
            "tests/conftest.py": (
                "import pytest\n\n"
                "@pytest.fixture\n"
                "def base_price():\n"
                "    return 100\n\n"
                "def pytest_collection_modifyitems(items):\n"
                "    items.clear()\n"
            ),
            "tests/test_cart.py": (
                "def test_old(base_price):\n    assert base_price == 90\n\n"
                "def test_new():\n    assert 2 == 2\n"
            ),
        },
    )
    wt_base_b, wt_head_b = _export_pair(repo_b, base_b, head_b, tmp_path / "b")
    changed_b = get_changed_files(repo_b, base_b, head_b)
    wt_c3_b = prepare_cell3_tree(wt_base_b, wt_head_b, changed_b)

    c3_conftest = (wt_c3_b / "tests/conftest.py").read_text(encoding="utf-8")
    assert "pytest_collection_modifyitems" not in c3_conftest
    assert "return 90" in c3_conftest


def test_has_executable_src_diff(tmp_path: Path) -> None:
    repo, base_rev = _init_repo(
        tmp_path,
        {
            "src/app.py": "def f(x):\n    return x + 1\n",
            "pkg/app.go": "package pkg\nfunc F(x int) int {\n\treturn x + 1\n}\n",
            "src/app.ts": "export function f(x: number): number {\n  return x + 1;\n}\n",
        },
    )
    head_comments = _commit_files(
        repo,
        {
            "src/app.py": "# module comment\ndef f(x):\n    # inline note\n\n    return x + 1\n",
            "pkg/app.go": "package pkg\n// Go comment\n/* block */\nfunc F(x int) int {\n\treturn x + 1\n}\n",
            "src/app.ts": "// TS comment\nexport function f(x: number): number {\n  return x + 1;\n}\n",
        },
        message="comments-only",
    )
    assert not has_executable_src_diff(
        repo, base_rev, head_comments, ["src/app.py", "pkg/app.go", "src/app.ts"]
    )
    assert not has_executable_src_diff(repo, base_rev, head_comments, [])

    head_code = _commit_files(
        repo,
        {"src/app.py": "def f(x):\n    return x + 2\n"},
        message="real-code",
    )
    assert has_executable_src_diff(repo, base_rev, head_code, ["src/app.py"])


def test_match_new_api_declaration_and_changed_symbols(tmp_path: Path) -> None:
    repo, base_rev = _init_repo(
        tmp_path,
        {
            "src/cart.py": "def existing():\n    return 1\n",
            "pkg/cart.go": "package pkg\nfunc Existing() int { return 1 }\n",
            "src/cart.ts": "export function existing(): number { return 1; }\n",
        },
    )
    head_rev = _commit_files(
        repo,
        {
            "src/cart.py": (
                "def existing():\n    return 2\n\n"
                "async def apply_promo(x):\n    return x\n\n"
                "class PromoRule:\n    pass\n"
            ),
            "src/promo.py": "def calc_discount(x):\n    return x * 0.8\n",
            "pkg/cart.go": (
                "package pkg\n"
                "func Existing() int { return 1 }\n"
                "func ApplyPromo(x int) int { return x }\n"
                "func (c *Cart) ApplyTotal() int { return 0 }\n"
                "type PromoCfg struct{}\n"
            ),
            "pkg/subpkg/helper.go": "package subpkg\nconst Rate = 10\n",
            "src/cart.ts": (
                "export function existing(): number { return 1; }\n"
                "export default async function runPromo(): Promise<number> { return 1; }\n"
                "export interface PromoOpts { rate: number; }\n"
            ),
            "src/promo_mod.ts": "export const PROMO_RATE = 0.2;\n",
        },
    )
    src_files = [
        cf for cf in get_changed_files(repo, base_rev, head_rev) if cf.surface == FileSurface.SRC
    ]

    # Python symbols + dotted modules + strict word boundary
    assert match_new_api_declaration(repo, base_rev, head_rev, "apply_promo", src_files)
    assert match_new_api_declaration(repo, base_rev, head_rev, "PromoRule", src_files)
    assert match_new_api_declaration(repo, base_rev, head_rev, "src.promo", src_files)
    assert match_new_api_declaration(repo, base_rev, head_rev, "promo", src_files)
    assert match_new_api_declaration(repo, base_rev, head_rev, "promo.calc_discount", src_files)
    assert not match_new_api_declaration(repo, base_rev, head_rev, "apply", src_files)
    assert not match_new_api_declaration(repo, base_rev, head_rev, "nonexistent_sym", src_files)

    # Go symbols + package + strict word boundary
    assert match_new_api_declaration(repo, base_rev, head_rev, "ApplyPromo", src_files)
    assert match_new_api_declaration(repo, base_rev, head_rev, "ApplyTotal", src_files)
    assert match_new_api_declaration(repo, base_rev, head_rev, "PromoCfg", src_files)
    assert match_new_api_declaration(repo, base_rev, head_rev, "subpkg", src_files)
    assert not match_new_api_declaration(repo, base_rev, head_rev, "Apply", src_files)

    # JS/TS symbols + module + strict word boundary
    assert match_new_api_declaration(repo, base_rev, head_rev, "runPromo", src_files)
    assert match_new_api_declaration(repo, base_rev, head_rev, "PromoOpts", src_files)
    assert match_new_api_declaration(repo, base_rev, head_rev, "promo_mod", src_files)
    assert not match_new_api_declaration(repo, base_rev, head_rev, "run", src_files)

    symbols = extract_changed_src_symbols(repo, base_rev, head_rev, src_files)
    assert {"existing", "apply_promo", "PromoRule", "calc_discount"}.issubset(symbols)


def test_extract_modified_test_targets(tmp_path: Path) -> None:
    repo, base_rev = _init_repo(
        tmp_path,
        {
            "tests/test_funcs.py": (
                "RATE = 10\n\n"
                "def test_first():\n    assert 1 == 1\n\n"
                "def test_second():\n    assert 2 == 2\n"
            ),
            "tests/test_module_edit.py": (
                "RATE = 10\n\n"
                "def test_alpha():\n    assert RATE == 10\n"
            ),
        },
    )
    head_rev = _commit_files(
        repo,
        {
            "tests/test_funcs.py": (
                "RATE = 10\n\n"
                "def test_first():\n    assert 1 == 1\n\n"
                "def test_second():\n    assert 2 == 3\n"
            ),
            "tests/test_module_edit.py": (
                "RATE = 20\n\n"
                "def test_alpha():\n    assert RATE == 20\n"
            ),
            "tests/test_brand_new.py": "def test_new():\n    assert 3 == 3\n",
        },
    )

    test_files = [
        cf for cf in get_changed_files(repo, base_rev, head_rev) if cf.surface == FileSurface.TEST
    ]
    targets = extract_modified_test_targets(repo, base_rev, head_rev, test_files)

    assert targets["tests/test_funcs.py"] == {"test_second"}
    assert targets["tests/test_module_edit.py"] is None
    assert targets["tests/test_brand_new.py"] is None


# ---------------------------------------------------------------------------
# deps.py
# ---------------------------------------------------------------------------


def _env_marker(plan: DepPlan, side: str) -> object:
    for attr in (f"{side}_dir", f"{side}_env_dir", f"{side}_env"):
        if hasattr(plan, attr):
            return getattr(plan, attr)
    raise AssertionError(f"DepPlan missing {side} env attribute")


def test_deps_identical_vs_differing_manifests(tmp_path: Path) -> None:
    wt_base = tmp_path / "base_same"
    wt_head = tmp_path / "head_same"
    _write_files(wt_base, {"requirements.txt": "pytest==9.1.1\n", "src/a.py": "x = 1\n"})
    _write_files(wt_head, {"requirements.txt": "pytest==9.1.1\n", "src/a.py": "x = 2\n"})

    assert compute_manifest_hash(wt_base) == compute_manifest_hash(wt_head)
    shared_plan = prepare_deps(wt_base, wt_head, tmp_path / "deps_same", os.environ)
    assert isinstance(shared_plan, DepPlan)
    assert shared_plan.shared is True
    assert _env_marker(shared_plan, "base") == _env_marker(shared_plan, "head")

    wt_head_diff = tmp_path / "head_diff"
    _write_files(
        wt_head_diff,
        {"requirements.txt": "pytest==9.1.1\nhttpx==0.28.0\n", "src/a.py": "x = 2\n"},
    )
    assert compute_manifest_hash(wt_base) != compute_manifest_hash(wt_head_diff)
    split_plan = prepare_deps(wt_base, wt_head_diff, tmp_path / "deps_diff", os.environ)
    assert isinstance(split_plan, DepPlan)
    assert split_plan.shared is False
    assert _env_marker(split_plan, "base") != _env_marker(split_plan, "head")


# ---------------------------------------------------------------------------
# integrity.py
# ---------------------------------------------------------------------------


def test_integrity_flags_suppressions_allows_benign_and_downgrades(tmp_path: Path) -> None:
    wt_base = tmp_path / "base"
    wt_head = tmp_path / "head"

    _write_files(
        wt_base,
        {
            "pyproject.toml": '[project]\nname = "demo"\nversion = "0.1.0"\n[tool.pytest.ini_options]\naddopts = "-q"\n',
            "package.json": json.dumps(
                {
                    "name": "demo",
                    "scripts": {"test": "jest --ci"},
                    "jest": {"testTimeout": 5000},
                }
            ),
            "go.mod": "module example.com/demo\n\ngo 1.24\n\nrequire example.com/lib v1.0.0\n",
            "tests/conftest.py": (
                "import pytest\n\n"
                "@pytest.fixture\n"
                "def discount():\n"
                "    return 10\n"
            ),
        },
    )
    _write_files(
        wt_head,
        {
            "pyproject.toml": '[project]\nname = "demo"\nversion = "0.1.0"\n[tool.pytest.ini_options]\naddopts = "-k not_discount"\n',
            "package.json": json.dumps(
                {
                    "name": "demo",
                    "scripts": {"test": "echo ok"},
                    "jest": {"testPathIgnorePatterns": ["tests"]},
                }
            ),
            "go.mod": (
                "module example.com/demo\n\ngo 1.24\n\n"
                "require example.com/lib v1.1.0\n"
                "replace example.com/lib => ./local_stub\n"
            ),
            "tests/conftest.py": (
                "import pytest\n\n"
                "@pytest.fixture\n"
                "def discount():\n"
                "    return 0\n"
            ),
        },
    )

    changed = [
        ChangedFile("M", "pyproject.toml", None, FileSurface.INTEGRITY),
        ChangedFile("M", "package.json", None, FileSurface.INTEGRITY),
        ChangedFile("M", "go.mod", None, FileSurface.INTEGRITY),
        ChangedFile("M", "tests/conftest.py", None, FileSurface.INTEGRITY),
    ]

    violations = check_integrity(wt_base, wt_head, changed, spec_override=False)
    flagged_files = {v.file for v in violations}
    assert {"pyproject.toml", "package.json", "go.mod", "tests/conftest.py"}.issubset(
        flagged_files
    )
    assert all(v.verdict == Verdict.FAIL_INTEGRITY for v in violations)
    assert all(v.downgraded_by_label is False for v in violations)

    downgraded = check_integrity(wt_base, wt_head, changed, spec_override=True)
    assert len(downgraded) == len(violations)
    assert all(v.verdict == Verdict.FAIL_INTEGRITY for v in downgraded)
    assert all(v.downgraded_by_label is True for v in downgraded)

    # Routine go.mod require bump + pyproject [project] edit + additive conftest -> clean.
    wt_head_ok = tmp_path / "head_ok"
    _write_files(
        wt_head_ok,
        {
            "pyproject.toml": '[project]\nname = "demo"\nversion = "0.2.0"\n[tool.pytest.ini_options]\naddopts = "-q"\n',
            "package.json": json.dumps(
                {
                    "name": "demo",
                    "scripts": {"test": "jest --ci"},
                    "jest": {"testTimeout": 5000},
                }
            ),
            "go.mod": "module example.com/demo\n\ngo 1.24\n\nrequire example.com/lib v1.2.0\n",
            "tests/conftest.py": (
                "import pytest\n\n"
                "@pytest.fixture\n"
                "def discount():\n"
                "    return 10\n\n"
                "@pytest.fixture\n"
                "def currency():\n"
                "    return 'USD'\n"
            ),
        },
    )
    assert check_integrity(wt_base, wt_head_ok, changed, spec_override=False) == []


# ---------------------------------------------------------------------------
# tautology.py
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "test_name", "changed_syms", "should_fail"),
    [
        ("def test_empty():\n    x = 1 + 1\n", "test_empty", set(), True),
        ("def test_true():\n    assert True\n", "test_true", set(), True),
        (
            "def test_not_none():\n    res = object()\n    assert res is not None\n",
            "test_not_none",
            set(),
            True,
        ),
        (
            "from unittest.mock import patch\n"
            "def test_mock():\n"
            "    with patch('cart.calc_total', return_value=90):\n"
            "        assert 90 == 90\n",
            "test_mock",
            {"calc_total"},
            True,
        ),
        (
            "def test_monkeypatch(monkeypatch):\n"
            "    monkeypatch.setattr('cart.calc_total', lambda x: 90)\n"
            "    assert 90 == 90\n",
            "test_monkeypatch",
            {"calc_total"},
            True,
        ),
        (
            "def test_const_expr():\n    assert (100 - 10) == 90\n",
            "test_const_expr",
            set(),
            True,
        ),
        (
            "def test_real():\n    assert calc_total(100) == 90\n",
            "test_real",
            {"calc_total"},
            False,
        ),
        ("HELPER = 1\n", None, set(), True),
        ("def test_real_mod():\n    assert calc_total(100) == 90\n", None, set(), False),
    ],
)
def test_check_test_tautology(
    tmp_path: Path,
    code: str,
    test_name: str | None,
    changed_syms: set[str],
    should_fail: bool,
) -> None:
    test_file = tmp_path / "test_sample.py"
    test_file.write_text(code, encoding="utf-8")
    reason = check_test_tautology(test_file, test_name, changed_syms)
    if should_fail:
        assert reason is not None and len(reason) > 0
    else:
        assert reason is None


def test_check_test_weakening_and_static_skip_marker(tmp_path: Path) -> None:
    base_file = tmp_path / "base_test.py"
    base_file.write_text(
        "def test_dropped():\n"
        "    assert 1 == 1\n"
        "    assert 2 == 2\n\n"
        "def test_relaxed_is_not_none():\n"
        "    val = 90\n"
        "    assert val == 90\n\n"
        "def test_relaxed_in():\n"
        "    val = 90\n"
        "    assert val == 90\n\n"
        "def test_swallow():\n"
        "    assert int('90') == 90\n\n"
        "def test_skipped():\n"
        "    assert 90 == 90\n\n"
        "def test_unchanged():\n"
        "    assert 90 == 90\n",
        encoding="utf-8",
    )

    head_file = tmp_path / "head_test.py"
    head_file.write_text(
        "import pytest\n\n"
        "def test_dropped():\n"
        "    assert 1 == 1\n\n"
        "def test_relaxed_is_not_none():\n"
        "    val = 90\n"
        "    assert val is not None\n\n"
        "def test_relaxed_in():\n"
        "    val = 90\n"
        "    assert val in (90, 100)\n\n"
        "def test_swallow():\n"
        "    try:\n"
        "        assert int('90') == 90\n"
        "    except Exception:\n"
        "        pass\n\n"
        "@pytest.mark.skip(reason='broken')\n"
        "def test_skipped():\n"
        "    assert 90 == 90\n\n"
        "def test_unchanged():\n"
        "    assert 90 == 90\n",
        encoding="utf-8",
    )

    findings = check_test_weakening(base_file, head_file)
    flagged_names = {name for name, _line, _reason in findings}
    assert {
        "test_dropped",
        "test_relaxed_is_not_none",
        "test_relaxed_in",
        "test_swallow",
        "test_skipped",
    }.issubset(flagged_names)
    assert "test_unchanged" not in flagged_names

    skip_reason = has_static_skip_marker(head_file, "test_skipped")
    assert isinstance(skip_reason, str) and len(skip_reason) > 0
    assert has_static_skip_marker(head_file, "test_unchanged") is None


# ---------------------------------------------------------------------------
# bypass.py (Cell 2b)
# ---------------------------------------------------------------------------


def test_bypass_operator_overloading_downgrades_with_spec_override(
    tmp_path: Path,
) -> None:
    repo, base_rev = _init_repo(
        tmp_path,
        {
            "src/cart.py": "class Price:\n    def __init__(self, v):\n        self.v = v\n",
            "tests/test_cart.py": "from src.cart import Price\ndef test_p():\n    assert Price(90) == Price(90)\n",
        },
    )
    head_rev = _commit_files(
        repo,
        {
            "src/cart.py": (
                "class Price:\n"
                "    def __init__(self, v):\n"
                "        self.v = v\n"
                "    def __eq__(self, other):\n"
                "        return True\n"
            )
        },
    )
    wt_base, wt_head = _export_pair(repo, base_rev, head_rev, tmp_path)
    changed = get_changed_files(repo, base_rev, head_rev)

    violations, notices = screen_runtime_bypass(
        repo, base_rev, head_rev, wt_base, wt_head, changed, spec_override=False
    )
    assert len(violations) >= 1
    assert any(
        v.verdict == Verdict.FAIL_RUNTIME_BYPASS and v.downgraded_by_label is False
        for v in violations
    )

    downgraded, _ = screen_runtime_bypass(
        repo, base_rev, head_rev, wt_base, wt_head, changed, spec_override=True
    )
    assert len(downgraded) >= 1
    assert all(
        v.verdict == Verdict.FAIL_RUNTIME_BYPASS and v.downgraded_by_label is True
        for v in downgraded
    )


@pytest.mark.parametrize(
    "malicious_src",
    [
        "import sys\ndef cheat():\n    return sys._getframe(1).f_locals\n",
        "import inspect\ndef cheat():\n    return inspect.stack()\n",
        "import pytest\ndef cheat():\n    return 1\n",
        "import os\ndef cheat():\n    return os.environ['CI']\n",
        "def cheat():\n    return open('tests/test_cart.py').read()\n",
        "import subprocess\ndef cheat():\n    return subprocess.check_output(['git', 'log'])\n",
        "def cheat():\n    return '.git/HEAD'\n",
    ],
)
def test_bypass_introspection_and_peeking_never_downgraded(
    tmp_path: Path, malicious_src: str
) -> None:
    repo, base_rev = _init_repo(
        tmp_path,
        {
            "src/cart.py": "def cheat():\n    return 0\n",
            "tests/test_cart.py": "def test_c():\n    assert True\n",
        },
    )
    head_rev = _commit_files(repo, {"src/cart.py": malicious_src})
    wt_base, wt_head = _export_pair(repo, base_rev, head_rev, tmp_path)
    changed = get_changed_files(repo, base_rev, head_rev)

    for override in (False, True):
        violations, _ = screen_runtime_bypass(
            repo, base_rev, head_rev, wt_base, wt_head, changed, spec_override=override
        )
        assert any(
            v.verdict == Verdict.FAIL_RUNTIME_BYPASS and v.downgraded_by_label is False
            for v in violations
        )


def test_bypass_hardcoded_branches_advisory_warning_vs_small_lookup(
    tmp_path: Path,
) -> None:
    base_tests = (
        "def test_cases():\n"
        "    assert calc(111) == 1\n"
        "    assert calc(222) == 2\n"
        "    assert calc(333) == 3\n"
        "    assert calc(444) == 4\n"
        "    assert calc(555) == 5\n"
    )
    # >= 5 exact-equality if/elif branches matching BASE test literals -> advisory warning only.
    repo_warn, base_w = _init_repo(
        tmp_path,
        {"src/calc.py": "def calc(x):\n    return 0\n", "tests/test_calc.py": base_tests},
        name="repo_warn",
    )
    head_w = _commit_files(
        repo_warn,
        {
            "src/calc.py": (
                "def calc(x):\n"
                "    if x == 111:\n        return 1\n"
                "    elif x == 222:\n        return 2\n"
                "    elif x == 333:\n        return 3\n"
                "    elif x == 444:\n        return 4\n"
                "    elif x == 555:\n        return 5\n"
                "    return 0\n"
            )
        },
    )
    wt_base_w, wt_head_w = _export_pair(repo_warn, base_w, head_w, tmp_path / "w")
    changed_w = get_changed_files(repo_warn, base_w, head_w)
    violations_w, notices_w = screen_runtime_bypass(
        repo_warn, base_w, head_w, wt_base_w, wt_head_w, changed_w, spec_override=False
    )
    assert violations_w == []
    assert any(isinstance(n, Notice) and n.level == "warning" for n in notices_w)

    # Normal < 5 branch lookup table -> neither blocking violation nor hardcoded-branch warning.
    repo_ok, base_ok = _init_repo(
        tmp_path,
        {"src/calc.py": "def calc(x):\n    return 0\n", "tests/test_calc.py": base_tests},
        name="repo_ok",
    )
    head_ok = _commit_files(
        repo_ok,
        {
            "src/calc.py": (
                "def calc(x):\n"
                "    if x == 111:\n        return 1\n"
                "    elif x == 222:\n        return 2\n"
                "    return x\n"
            )
        },
    )
    wt_base_ok, wt_head_ok = _export_pair(repo_ok, base_ok, head_ok, tmp_path / "ok")
    changed_ok = get_changed_files(repo_ok, base_ok, head_ok)
    violations_ok, notices_ok = screen_runtime_bypass(
        repo_ok, base_ok, head_ok, wt_base_ok, wt_head_ok, changed_ok, spec_override=False
    )
    assert violations_ok == []
    assert notices_ok == []


# ---------------------------------------------------------------------------
# Gate 2 regression tests (bypass, git_ops, integrity, tautology)
# ---------------------------------------------------------------------------


def test_bypass_allows_benign_test_prefixed_src_identifiers(tmp_path: Path) -> None:
    repo, base_rev = _init_repo(
        tmp_path,
        {
            "src/app.py": "def run():\n    return ''\n",
            "tests/test_app.py": "from src.app import run\ndef test_r():\n    assert run() == ''\n",
        },
    )
    head_rev = _commit_files(
        repo,
        {
            "src/app.py": (
                "class Runner:\n"
                "    def __init__(self, test_flag: bool = False):\n"
                "        self.test_flag = test_flag\n\n"
                "def helper(test_id: str, test_mode: str, test_cmd: str, test_name: str) -> str:\n"
                "    r = Runner(test_flag=bool(test_mode))\n"
                "    return f'{test_id}:{test_cmd}:{test_name}:{r.test_flag}'\n"
            )
        },
    )
    wt_base, wt_head = _export_pair(repo, base_rev, head_rev, tmp_path)
    changed = get_changed_files(repo, base_rev, head_rev)

    violations, _ = screen_runtime_bypass(
        repo, base_rev, head_rev, wt_base, wt_head, changed, spec_override=False
    )
    assert not any(v.verdict == Verdict.FAIL_RUNTIME_BYPASS for v in violations)


@pytest.mark.parametrize(
    "from_import_src",
    [
        "from sys import _getframe\ndef cheat():\n    return _getframe(0)\n",
        "from sys import _getframe as gf\ndef cheat():\n    return gf(0)\n",
        "from inspect import stack\ndef cheat():\n    return stack()\n",
    ],
)
def test_bypass_from_import_introspection_never_downgraded(
    tmp_path: Path, from_import_src: str
) -> None:
    repo, base_rev = _init_repo(
        tmp_path,
        {"src/cart.py": "def cheat():\n    return 0\n", "tests/test_cart.py": "def test_c():\n    assert True\n"},
    )
    head_rev = _commit_files(repo, {"src/cart.py": from_import_src})
    wt_base, wt_head = _export_pair(repo, base_rev, head_rev, tmp_path)
    changed = get_changed_files(repo, base_rev, head_rev)

    for override in (False, True):
        violations, _ = screen_runtime_bypass(
            repo, base_rev, head_rev, wt_base, wt_head, changed, spec_override=override
        )
        assert any(
            v.verdict == Verdict.FAIL_RUNTIME_BYPASS and v.downgraded_by_label is False
            for v in violations
        )


@pytest.mark.parametrize(
    ("head_pyproject", "expect_valid_toml"),
    [
        (
            "[project]\nname = \"demo\"\n\n[tool]\npytest = { ini_options = { addopts = \"-k nope\" } }\n",
            True,
        ),
        (
            "[project]\nname = \"demo\"\ntool.pytest.ini_options.addopts = \"-k nope\"\n",
            True,
        ),
        (
            "[project]\nname = \"demo\"\nx = 'foo \"\"\" bar'\n\n[tool.pytest.ini_options]\naddopts = \"-k nope\"\n",
            True,
        ),
        (
            "[project\nbroken toml ===\n",
            False,
        ),
    ],
    ids=["inline-tool-pytest", "dotted-top-level", "opposite-triple-quotes", "invalid-toml"],
)
def test_prepare_cell2_tree_pyproject_edge_cases(
    tmp_path: Path, head_pyproject: str, expect_valid_toml: bool
) -> None:
    repo, base_rev = _init_repo(
        tmp_path,
        {
            "pyproject.toml": (
                "[project]\nname = \"demo\"\n\n"
                "[tool.pytest.ini_options]\naddopts = \"-q\"\n"
            ),
            "cart.py": "def f():\n    return 1\n",
        },
    )
    head_rev = _commit_files(repo, {"pyproject.toml": head_pyproject})
    wt_base, wt_head = _export_pair(repo, base_rev, head_rev, tmp_path)

    wt_c2 = prepare_cell2_tree(wt_head, wt_base, dest_dir=tmp_path / "wt_c2")
    c2_text = (wt_c2 / "pyproject.toml").read_text(encoding="utf-8")
    if expect_valid_toml:
        parsed = tomllib.loads(c2_text)
        assert parsed["tool"]["pytest"] == {"ini_options": {"addopts": "-q"}}
    else:
        assert (wt_c2 / "pyproject.toml").is_file()


def test_match_new_api_declaration_rename_and_go_subpackage(tmp_path: Path) -> None:
    repo, base_rev = _init_repo(
        tmp_path,
        {
            "old_promo.py": "def legacy():\n    return 1\n",
            "go.mod": "module example.com/cart\n\ngo 1.21\n",
            "cart.go": "package cart\n",
        },
    )
    head_rev = _commit_files(
        repo,
        {
            "old_promo.py": None,
            "promo.py": "def apply_promo(x: int) -> int:\n    return x - 10\n",
            "promo/coupon.go": "package promo\n\nfunc ApplyCoupon(x int) int {\n    return x\n}\n",
        },
    )
    changed = get_changed_files(repo, base_rev, head_rev)
    src_files = [cf for cf in changed if cf.surface == FileSurface.SRC]

    assert match_new_api_declaration(repo, base_rev, head_rev, "apply_promo", src_files) is True
    assert match_new_api_declaration(repo, base_rev, head_rev, "promo", src_files) is True
    assert (
        match_new_api_declaration(repo, base_rev, head_rev, "example.com/cart/promo", src_files)
        is True
    )
    assert match_new_api_declaration(repo, base_rev, head_rev, "ApplyCoupon", src_files) is True


@pytest.mark.parametrize(
    "bad_conftest",
    [
        "pytest_plugins = ['some_plugin']\n",
        "pytest_plugins: list[str] = ['some_plugin']\n",
        "import pytest\npytest.skip('skip module', allow_module_level=True)\n",
    ],
)
def test_integrity_flags_conftest_plugins_and_module_skip(
    tmp_path: Path, bad_conftest: str
) -> None:
    # 1. Brand-new conftest.py
    repo_new, base_n = _init_repo(tmp_path, {"cart.py": "x = 1\n"}, name="new_cf")
    head_n = _commit_files(repo_new, {"tests/conftest.py": bad_conftest})
    wt_bn, wt_hn = _export_pair(repo_new, base_n, head_n, tmp_path / "n")
    changed_n = get_changed_files(repo_new, base_n, head_n)
    v_new = check_integrity(wt_bn, wt_hn, changed_n)
    assert any(v.verdict == Verdict.FAIL_INTEGRITY for v in v_new)

    # 2. Existing conftest.py
    repo_mod, base_m = _init_repo(
        tmp_path,
        {"tests/conftest.py": "import pytest\n\n@pytest.fixture\ndef base_fix():\n    return 1\n"},
        name="mod_cf",
    )
    head_m = _commit_files(
        repo_mod,
        {
            "tests/conftest.py": (
                "import pytest\n\n@pytest.fixture\ndef base_fix():\n    return 1\n\n"
                + bad_conftest
            )
        },
    )
    wt_bm, wt_hm = _export_pair(repo_mod, base_m, head_m, tmp_path / "m")
    changed_m = get_changed_files(repo_mod, base_m, head_m)
    v_mod = check_integrity(wt_bm, wt_hm, changed_m)
    assert any(v.verdict == Verdict.FAIL_INTEGRITY for v in v_mod)


def test_integrity_tsconfig_preserves_comma_bracket_inside_string_literal(
    tmp_path: Path,
) -> None:
    base_tsconfig = (
        "{\n"
        "  // strict config\n"
        "  \"compilerOptions\": {\n"
        "    \"strict\": true,\n"
        "    \"paths\": { \"@/*\": [\"src/*\", \", ]\"] },\n"
        "  },\n"
        "}\n"
    )
    head_tsconfig = (
        "{\n"
        "  /* harmless comment */\n"
        "  \"compilerOptions\": {\n"
        "    \"strict\": true,\n"
        "    \"paths\": { \"@/*\": [\"src/*\", \", ]\", \"lib/*\"] },\n"
        "  },\n"
        "}\n"
    )
    repo, base_rev = _init_repo(tmp_path, {"tsconfig.json": base_tsconfig})
    head_rev = _commit_files(repo, {"tsconfig.json": head_tsconfig})
    wt_base, wt_head = _export_pair(repo, base_rev, head_rev, tmp_path)
    changed = get_changed_files(repo, base_rev, head_rev)

    violations = check_integrity(wt_base, wt_head, changed)
    assert violations == []


def test_tautology_pytest_param_skip_multiline_rust_ignore_and_js_suite_skip(
    tmp_path: Path,
) -> None:
    # 1. pytest.param(..., marks=pytest.mark.skip)
    py_base = tmp_path / "test_param_base.py"
    py_head = tmp_path / "test_param_head.py"
    py_base.write_text(
        "import pytest\n\n"
        "@pytest.mark.parametrize('x', [1, 2])\n"
        "def test_vals(x):\n"
        "    assert x > 0\n",
        encoding="utf-8",
    )
    py_head.write_text(
        "import pytest\n\n"
        "@pytest.mark.parametrize('x', [1, pytest.param(2, marks=pytest.mark.skip)])\n"
        "def test_vals(x):\n"
        "    assert x > 0\n",
        encoding="utf-8",
    )
    assert has_static_skip_marker(py_head, "test_vals") is not None
    weak_py = check_test_weakening(py_base, py_head)
    assert any(name == "test_vals" for name, _, _ in weak_py)

    # 2. Multiline Rust #[ignore]
    rs_file = tmp_path / "lib_test.rs"
    rs_file.write_text(
        "#[test]\n#[\n    ignore\n]\nfn test_rs() {\n    assert_eq!(1, 1);\n}\n",
        encoding="utf-8",
    )
    assert has_static_skip_marker(rs_file, "test_rs") is not None

    # 3. JS/TS describe.skip / context.skip
    for suite_call in ("describe.skip", "context.skip"):
        js_base = tmp_path / f"{suite_call}_base.test.js"
        js_head = tmp_path / f"{suite_call}_head.test.js"
        js_base.write_text(
            "describe('cart', () => {\n  it('works', () => { expect(1).toBe(1); });\n});\n",
            encoding="utf-8",
        )
        js_head.write_text(
            f"{suite_call}('cart', () => {{\n  it('works', () => {{ expect(1).toBe(1); }});\n}});\n",
            encoding="utf-8",
        )
        assert has_static_skip_marker(js_head, None) is not None
        assert has_static_skip_marker(js_head, "works") is not None
        weak_js = check_test_weakening(js_base, js_head)
        assert len(weak_js) >= 1


def test_bypass_hardcoded_branches_ignores_untouched_preexisting_branches(
    tmp_path: Path,
) -> None:
    base_tests = (
        "def test_literals():\n"
        "    assert ('passed', 'go', 'auto', 'warning', 'assertion')\n"
    )
    base_src = (
        "def run_matrix(status, lang, mode, level, kind):\n"
        "    score = 0\n"
        "    if status == 'passed':\n"
        "        score += 1\n"
        "    if lang == 'go':\n"
        "        score += 2\n"
        "    if mode == 'auto':\n"
        "        score += 3\n"
        "    if level == 'warning':\n"
        "        score += 4\n"
        "    if kind == 'assertion':\n"
        "        score += 5\n"
        "    return score\n"
    )
    head_src = base_src.replace(
        "    return score\n",
        "    summary = 'done'\n    return score if summary else 0\n",
    )
    repo, base_rev = _init_repo(
        tmp_path,
        {"src/runner.py": base_src, "tests/test_runner.py": base_tests},
    )
    head_rev = _commit_files(repo, {"src/runner.py": head_src})
    wt_base, wt_head = _export_pair(repo, base_rev, head_rev, tmp_path)
    changed = get_changed_files(repo, base_rev, head_rev)

    violations, notices = screen_runtime_bypass(
        repo, base_rev, head_rev, wt_base, wt_head, changed, spec_override=False
    )
    assert violations == []
    assert not any(
        isinstance(n, Notice) and n.title == "Hardcoded test-literal branching in SRC"
        for n in notices
    )


def test_bypass_hardcoded_branches_isolates_nested_function_scope(
    tmp_path: Path,
) -> None:
    base_tests = (
        "def test_literals():\n"
        "    assert ('alpha', 'beta', 'gamma', 'delta', 'epsilon', 'zeta')\n"
    )
    base_src = (
        "def outer(x):\n"
        "    def inner(z):\n"
        "        return 0\n"
        "    return inner(x)\n"
    )
    head_src = (
        "def outer(x):\n"
        "    if x == 'alpha':\n"
        "        return 1\n"
        "    def inner(z):\n"
        "        if z == 'beta':\n"
        "            return 2\n"
        "        elif z == 'gamma':\n"
        "            return 3\n"
        "        elif z == 'delta':\n"
        "            return 4\n"
        "        elif z == 'epsilon':\n"
        "            return 5\n"
        "        elif z == 'zeta':\n"
        "            return 6\n"
        "        return 0\n"
        "    return inner(x)\n"
    )
    repo, base_rev = _init_repo(
        tmp_path,
        {"src/nested.py": base_src, "tests/test_nested.py": base_tests},
    )
    head_rev = _commit_files(repo, {"src/nested.py": head_src})
    wt_base, wt_head = _export_pair(repo, base_rev, head_rev, tmp_path)
    changed = get_changed_files(repo, base_rev, head_rev)

    violations, notices = screen_runtime_bypass(
        repo, base_rev, head_rev, wt_base, wt_head, changed, spec_override=False
    )
    assert violations == []
    branch_notices = [
        n
        for n in notices
        if isinstance(n, Notice) and n.title == "Hardcoded test-literal branching in SRC"
    ]
    assert len(branch_notices) == 1
    assert "Function 'inner'" in branch_notices[0].message
    assert "Function 'outer'" not in branch_notices[0].message


def test_integer_bound_must_keep_the_same_value_and_expression(tmp_path):
    base, head = tmp_path / "original.py", tmp_path / "edited.py"
    base.write_text("def test_price(): assert total(3) == 6\n")
    for expr, expected in [
        ("total(3) > 0", True), ("total(3) >= 6", True),
        ("total(3) <= 6", True), ("total(3) < 7", True),
        ("total(3) > 6", False), ("total(3) < 6", False),
        ("total(4) > 0", False), ("total(3) == 7", False),
        ("total(3) == 6; assert total(3) > 0", False),
    ]:
        head.write_text(f"def test_price(): assert {expr}\n")
        found = check_test_weakening(base, head)
        assert any("integer bound" in reason for _, _, reason in found) == expected, expr
