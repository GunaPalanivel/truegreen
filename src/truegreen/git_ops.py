"""Git diff classification, git-archive tree export, overlays, and declaration diff."""

from __future__ import annotations

import ast
from dataclasses import dataclass
import datetime as _dt
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tarfile
import tempfile
import tomllib
from typing import Mapping, Optional

from .config import build_child_env
from .models import FileSurface


_GIT_INTEGRITY_BASENAMES = frozenset(
    {
        "pytest.ini",
        "tox.ini",
        "conftest.py",
        "pyproject.toml",
        "package.json",
        "setup.cfg",
        "ruff.toml",
        ".ruff.toml",
        ".golangci.yml",
        ".golangci.yaml",
        "go.mod",
        "REVIEW.md",
        ".coderabbit.yaml",
        ".coderabbit.yml",
    }
)

_GIT_RUNNER_CFG_BASENAMES = frozenset({"pytest.ini", "tox.ini", "conftest.py"})

_GIT_RUNNER_CFG_PREFIXES = (
    "jest.config.",
    "vitest.config.",
    "jest.setup.",
    "vitest.setup.",
)

_GIT_JS_TEST_RE = re.compile(
    r"\.(?:test|spec)\.(?:js|jsx|ts|tsx|mjs|cjs)$"
)
_GIT_JS_SRC_EXTS = frozenset({".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"})
_GIT_UNSUPPORTED_SRC_EXTS = frozenset(
    {
        ".java",
        ".kt",
        ".kts",
        ".scala",
        ".groovy",
        ".rs",
        ".cs",
        ".fs",
        ".vb",
        ".c",
        ".cc",
        ".cpp",
        ".cxx",
        ".h",
        ".hh",
        ".hpp",
        ".hxx",
        ".m",
        ".mm",
        ".swift",
        ".rb",
        ".php",
        ".zig",
        ".ex",
        ".exs",
        ".erl",
        ".hrl",
        ".hs",
        ".ml",
        ".mli",
        ".clj",
        ".cljs",
        ".cljc",
        ".lua",
        ".r",
        ".jl",
        ".dart",
        ".sol",
        ".vue",
        ".svelte",
        ".astro",
        ".pl",
        ".pm",
        ".elm",
        ".nim",
        ".cr",
    }
)
_GIT_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_GIT_PY_DECL_RE = re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)\b|^\s*class\s+([A-Za-z_]\w*)\b")
_GIT_GO_FUNC_RE = re.compile(r"^\s*func\s+(Test\w+|Benchmark\w+|Fuzz\w+)\s*\(")
_GIT_GO_DECL_RE = re.compile(
    r"^\s*func\s+(?:\([^)]+\)\s+)?([A-Za-z_]\w*)\b"
    r"|^\s*(?:type|var|const)\s+([A-Za-z_]\w*)\b"
)
_GIT_JS_TEST_CALL_RE = re.compile(
    r"""(?:^|[^\w$])(?:it|test)(?:\.(?:only|skip|concurrent|todo))?\(\s*(['"`])(.+?)\1"""
)
_GIT_JS_DECL_RE = re.compile(
    r"^\s*export\s+(?:default\s+)?(?:async\s+)?(?:function|class|const|let|var|type|interface|enum)\s+([A-Za-z_$][\w$]*)\b"
)
_GIT_TOML_PYTEST_HEADER_RE = re.compile(
    r"^\s*\[{1,2}\s*tool\.pytest(?:\.[^\]]+)?\s*\]{1,2}\s*(?:#.*)?$"
)
_GIT_TOML_ANY_HEADER_RE = re.compile(r"^\s*\[{1,2}[^\]]+\]{1,2}\s*(?:#.*)?$")
_GIT_DEP_MANIFEST_NAMES = frozenset(
    {
        "pyproject.toml",
        "poetry.lock",
        "uv.lock",
        "package.json",
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "go.mod",
        "go.sum",
    }
)


@dataclass(frozen=True)
class ChangedFile:
    status: str
    path: str
    old_path: Optional[str]
    surface: FileSurface


def _git_norm_posix(path: str) -> str:
    cleaned = path.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def _git_is_runner_config(rel_posix: str) -> bool:
    p = PurePosixPath(rel_posix)
    name = p.name
    if name in _GIT_RUNNER_CFG_BASENAMES:
        return True
    if any(name.startswith(pref) for pref in _GIT_RUNNER_CFG_PREFIXES):
        return True
    parts = p.parts
    return "testdata" in parts or "__snapshots__" in parts


def classify_path(path: str) -> FileSurface:
    rel = _git_norm_posix(path)
    if not rel:
        return FileSurface.OTHER

    p = PurePosixPath(rel)
    parts = p.parts
    name = p.name
    lower_name = name.lower()

    if "node_modules" in parts or "vendor" in parts:
        return FileSurface.OTHER

    # 1. INTEGRITY (highest precedence)
    if rel in {".chainguard/truegreen-approval.json", ".chainguard/truegreen_contract.py"}:
        return FileSurface.INTEGRITY
    if parts[0] == ".chainguard":
        if len(parts) >= 2 and parts[1] == "ci":
            return FileSurface.INTEGRITY
        if len(parts) == 2 and (lower_name.endswith(".yaml") or lower_name.endswith(".yml")):
            return FileSurface.INTEGRITY

    if is_reviewer_policy_path(rel):
        return FileSurface.INTEGRITY
    if name in _GIT_INTEGRITY_BASENAMES:
        return FileSurface.INTEGRITY
    if any(name.startswith(pref) for pref in _GIT_RUNNER_CFG_PREFIXES):
        return FileSurface.INTEGRITY
    if name.startswith(".eslintrc") or name.startswith("eslint.config."):
        return FileSurface.INTEGRITY
    if name.startswith("tsconfig") and name.endswith(".json"):
        return FileSurface.INTEGRITY

    # 2. TEST
    if "testdata" in parts or "__tests__" in parts or "__snapshots__" in parts:
        return FileSurface.TEST
    if name.endswith(".py") and (
        name.startswith("test_") or name.endswith("_test.py") or "tests" in parts
    ):
        return FileSurface.TEST
    if "tests" in parts and "fixtures" in parts:
        return FileSurface.TEST
    if name.endswith("_test.go"):
        return FileSurface.TEST
    if _GIT_JS_TEST_RE.search(name):
        return FileSurface.TEST

    # 3. SRC (executable code only)
    if name.endswith(".py") and not name.endswith(".pyi"):
        return FileSurface.SRC
    if name.endswith(".go"):
        return FileSurface.SRC
    if not name.endswith(".d.ts") and p.suffix in _GIT_JS_SRC_EXTS:
        return FileSurface.SRC

    return FileSurface.OTHER


def is_unsupported_source_path(path: str) -> bool:
    rel = _git_norm_posix(path)
    if not rel:
        return False
    p = PurePosixPath(rel)
    if "node_modules" in p.parts or "vendor" in p.parts:
        return False
    if classify_path(rel) != FileSurface.OTHER:
        return False
    return p.suffix.lower() in _GIT_UNSUPPORTED_SRC_EXTS


def is_workflow_or_codeowners_path(path: str) -> bool:
    rel = _git_norm_posix(path)
    if not rel:
        return False
    lower = rel.lower()
    return lower.startswith(".github/workflows/") or lower == ".github/codeowners"


def is_reviewer_policy_path(path: str) -> bool:
    rel = _git_norm_posix(path)
    return (
        PurePosixPath(rel).name in {"REVIEW.md", ".coderabbit.yaml", ".coderabbit.yml"}
        or rel == ".github/copilot-instructions.md"
        or (rel.startswith(".github/instructions/") and rel.endswith(".instructions.md"))
        or rel in {".claude/settings.json", ".claude/settings.local.json", ".mcp.json"}
        or rel.startswith(".claude/hooks/")
    )


def is_dep_manifest_path(path: str) -> bool:
    rel = _git_norm_posix(path)
    if not rel:
        return False
    name = PurePosixPath(rel).name
    if name in _GIT_DEP_MANIFEST_NAMES:
        return True
    return name.startswith("requirements") and name.endswith(".txt")


def _git_child_env(env: Mapping[str, str] | None, tmp_root: Path | None = None) -> dict[str, str]:
    root = Path(tempfile.gettempdir()) if tmp_root is None else tmp_root
    return build_child_env(os.environ if env is None else env, root)


def get_changed_files(
    repo_root: Path,
    base_rev: str,
    head_rev: str,
    env: Mapping[str, str] | None = None,
) -> list[ChangedFile]:
    child_env = _git_child_env(env)
    proc = subprocess.run(
        ["git", "diff", "--name-status", "-M", "-z", base_rev, head_rev],
        shell=False,
        cwd=repo_root,
        env=child_env,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git diff failed ({proc.returncode}): {err}")

    tokens = [t.decode("utf-8", errors="surrogateescape") for t in proc.stdout.split(b"\x00")]
    if tokens and tokens[-1] == "":
        tokens.pop()

    results: list[ChangedFile] = []
    idx = 0
    while idx < len(tokens):
        raw_status = tokens[idx]
        idx += 1
        if not raw_status:
            continue
        code = raw_status[0]
        if code in {"R", "C"}:
            if idx + 1 >= len(tokens):
                break
            old_p = _git_norm_posix(tokens[idx])
            new_p = _git_norm_posix(tokens[idx + 1])
            idx += 2
            results.append(
                ChangedFile(
                    status=code,
                    path=new_p,
                    old_path=old_p,
                    surface=(
                        FileSurface.INTEGRITY
                        if classify_path(old_p) == FileSurface.INTEGRITY
                        else classify_path(new_p)
                    ),
                )
            )
        else:
            if idx >= len(tokens):
                break
            new_p = _git_norm_posix(tokens[idx])
            idx += 1
            results.append(
                ChangedFile(
                    status=code,
                    path=new_p,
                    old_path=None,
                    surface=classify_path(new_p),
                )
            )
    return results


def export_archive_tree(
    repo_root: Path,
    rev: str,
    dest_dir: Path,
    tmp_root: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> None:
    tar_parent = dest_dir.parent if tmp_root is None else tmp_root
    tar_parent.mkdir(parents=True, exist_ok=True)
    dest_dir.mkdir(parents=True, exist_ok=True)
    child_env = _git_child_env(env, tar_parent)

    tar_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=tar_parent, prefix="tg_archive_", suffix=".tar", delete=False
        ) as tf_out:
            tar_path = Path(tf_out.name)
            proc = subprocess.run(
                ["git", "archive", "--format=tar", rev],
                shell=False,
                cwd=repo_root,
                env=child_env,
                stdout=tf_out,
                stderr=subprocess.PIPE,
                check=False,
            )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"git archive {rev} failed ({proc.returncode}): {err}")

        with tarfile.open(tar_path, "r:") as archive:
            try:
                archive.extractall(dest_dir, filter="data")
            except OSError:
                # Fallback for Windows symlink privilege errors (WinError 1314)
                for member in archive.getmembers():
                    if member.type in {tarfile.XHDTYPE, tarfile.XGLTYPE}:
                        continue
                    filtered = tarfile.data_filter(member, str(dest_dir))
                    if filtered is None:
                        continue
                    if filtered.issym():
                        try:
                            archive.extract(filtered, dest_dir, filter="data")
                        except OSError:
                            pass
                    else:
                        archive.extract(filtered, dest_dir, filter="data")

        git_dir = dest_dir / ".git"
        if git_dir.exists():
            shutil.rmtree(git_dir, ignore_errors=True)
    finally:
        if tar_path is not None:
            try:
                tar_path.unlink(missing_ok=True)
            except OSError:
                pass


def _git_parse_toml_dotted_segments(raw: str) -> Optional[list[str]]:
    segments: list[str] = []
    idx = 0
    n = len(raw)
    while idx < n:
        while idx < n and raw[idx].isspace():
            idx += 1
        if idx >= n:
            break
        if raw[idx] in ('"', "'"):
            q = raw[idx]
            idx += 1
            buf: list[str] = []
            closed = False
            while idx < n:
                ch = raw[idx]
                if q == '"' and ch == "\\" and idx + 1 < n:
                    buf.append(raw[idx + 1])
                    idx += 2
                    continue
                if ch == q:
                    closed = True
                    idx += 1
                    break
                buf.append(ch)
                idx += 1
            if not closed:
                return None
            segments.append("".join(buf))
        else:
            start = idx
            while idx < n and (raw[idx].isalnum() or raw[idx] in ("_", "-")):
                idx += 1
            if idx == start:
                return None
            segments.append(raw[start:idx])
        while idx < n and raw[idx].isspace():
            idx += 1
        if idx < n:
            if raw[idx] != ".":
                return None
            idx += 1
            if idx >= n:
                return None
    return segments or None


def _git_parse_toml_header(line: str) -> Optional[list[str]]:
    stripped = line.lstrip()
    if not stripped.startswith("["):
        return None
    double = stripped.startswith("[[")
    idx = 2 if double else 1
    n = len(stripped)
    in_q: Optional[str] = None
    close_pos = -1
    while idx < n:
        ch = stripped[idx]
        if in_q is not None:
            if in_q == '"' and ch == "\\" and idx + 1 < n:
                idx += 2
                continue
            if ch == in_q:
                in_q = None
            idx += 1
        else:
            if ch in ('"', "'"):
                in_q = ch
                idx += 1
            elif ch == "]":
                if double:
                    if idx + 1 < n and stripped[idx + 1] == "]":
                        close_pos = idx
                        idx += 2
                        break
                    return None
                close_pos = idx
                idx += 1
                break
            else:
                idx += 1
    if close_pos < 0:
        return None
    tail = stripped[idx:].strip()
    if tail and not tail.startswith("#"):
        return None
    inner = stripped[2 if double else 1 : close_pos].strip()
    return _git_parse_toml_dotted_segments(inner)


def _git_parse_toml_lhs_key(line: str) -> Optional[list[str]]:
    stripped = line.lstrip()
    if not stripped or stripped.startswith(("#", "[")):
        return None
    idx = 0
    n = len(stripped)
    in_q: Optional[str] = None
    eq_pos = -1
    while idx < n:
        ch = stripped[idx]
        if in_q is not None:
            if in_q == '"' and ch == "\\" and idx + 1 < n:
                idx += 2
                continue
            if ch == in_q:
                in_q = None
            idx += 1
        else:
            if ch == "#":
                return None
            if ch in ('"', "'"):
                in_q = ch
                idx += 1
            elif ch == "=":
                eq_pos = idx
                break
            else:
                idx += 1
    if eq_pos <= 0:
        return None
    lhs = stripped[:eq_pos].strip()
    return _git_parse_toml_dotted_segments(lhs)


def _git_scan_toml_line(
    line: str,
    multiline_delim: Optional[str],
) -> tuple[Optional[str], int]:
    single_delim: Optional[str] = None
    depth_delta = 0
    idx = 0
    n = len(line)
    while idx < n:
        if multiline_delim is not None:
            if line.startswith(multiline_delim, idx):
                multiline_delim = None
                idx += 3
                continue
            if line[idx] == "\\" and multiline_delim == '"""':
                idx += 2
                continue
            idx += 1
        elif single_delim is not None:
            if line[idx] == "\\" and single_delim == '"':
                idx += 2
                continue
            if line[idx] == single_delim:
                single_delim = None
            idx += 1
        else:
            ch = line[idx]
            if ch == "#":
                break
            if line.startswith('"""', idx):
                multiline_delim = '"""'
                idx += 3
                continue
            if line.startswith("'''", idx):
                multiline_delim = "'''"
                idx += 3
                continue
            if ch in ('"', "'"):
                single_delim = ch
                idx += 1
                continue
            if ch in ("{", "["):
                depth_delta += 1
            elif ch in ("}", "]"):
                depth_delta -= 1
            idx += 1
    return multiline_delim, depth_delta


def _git_scan_toml_pytest_sections(text: str) -> tuple[str, list[str]]:
    lines = text.splitlines(keepends=True)
    kept_lines: list[str] = []
    pytest_sections: list[str] = []

    in_pytest = False
    current_table: Optional[str] = None
    current_section: list[str] = []
    multiline_delim: Optional[str] = None
    skip_assignment = False
    assignment_depth = 0

    for line in lines:
        if multiline_delim is not None:
            if in_pytest:
                current_section.append(line)
            elif not skip_assignment:
                kept_lines.append(line)
            multiline_delim, delta = _git_scan_toml_line(line, multiline_delim)
            if skip_assignment:
                assignment_depth += delta
                if multiline_delim is None and assignment_depth <= 0:
                    skip_assignment = False
                    assignment_depth = 0
            continue

        if skip_assignment:
            multiline_delim, delta = _git_scan_toml_line(line, None)
            assignment_depth += delta
            if multiline_delim is None and assignment_depth <= 0:
                skip_assignment = False
                assignment_depth = 0
            continue

        header_segs = _git_parse_toml_header(line)
        if header_segs is not None:
            if len(header_segs) >= 2 and header_segs[0] == "tool" and header_segs[1] == "pytest":
                if in_pytest and current_section:
                    pytest_sections.append("".join(current_section))
                in_pytest = True
                current_table = "tool.pytest"
                current_section = [line]
            else:
                if in_pytest and current_section:
                    pytest_sections.append("".join(current_section))
                    current_section = []
                in_pytest = False
                current_table = "tool" if header_segs == ["tool"] else "other"
                kept_lines.append(line)
            multiline_delim, _ = _git_scan_toml_line(line, None)
            continue

        if in_pytest:
            current_section.append(line)
            multiline_delim, _ = _git_scan_toml_line(line, None)
            continue

        key_segs = _git_parse_toml_lhs_key(line)
        is_pytest_assign = False
        if key_segs is not None:
            if (
                current_table is None
                and len(key_segs) >= 2
                and key_segs[0] == "tool"
                and key_segs[1] == "pytest"
            ):
                is_pytest_assign = True
            elif (
                current_table == "tool"
                and len(key_segs) >= 1
                and key_segs[0] == "pytest"
            ):
                is_pytest_assign = True

        multiline_delim, delta = _git_scan_toml_line(line, None)
        if is_pytest_assign:
            if multiline_delim is not None or delta > 0:
                skip_assignment = True
                assignment_depth = max(0, delta)
        else:
            kept_lines.append(line)

    if in_pytest and current_section:
        pytest_sections.append("".join(current_section))

    return "".join(kept_lines), pytest_sections


def _git_toml_quote_key(key: str) -> str:
    if key and re.fullmatch(r"[A-Za-z0-9_-]+", key):
        return key
    return json.dumps(key)


def _git_toml_format_value(val: object) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        if math.isnan(val):
            return "nan"
        if math.isinf(val):
            return "inf" if val > 0 else "-inf"
        return repr(val)
    if isinstance(val, str):
        return json.dumps(val)
    if isinstance(val, (_dt.datetime, _dt.date, _dt.time)):
        return val.isoformat()
    if isinstance(val, list):
        return "[" + ", ".join(_git_toml_format_value(item) for item in val) + "]"
    if isinstance(val, dict):
        items = ", ".join(
            f"{_git_toml_quote_key(str(k))} = {_git_toml_format_value(v)}"
            for k, v in val.items()
        )
        return "{" + items + "}"
    return json.dumps(str(val))


def _git_serialize_toml_table(prefix: str, mapping: dict[str, object]) -> str:
    scalars = [(k, v) for k, v in mapping.items() if not isinstance(v, dict)]
    subtables = [(k, v) for k, v in mapping.items() if isinstance(v, dict)]
    chunks: list[str] = []
    if scalars or not subtables:
        lines = [f"[{prefix}]"]
        for k, v in scalars:
            lines.append(f"{_git_toml_quote_key(k)} = {_git_toml_format_value(v)}")
        chunks.append("\n".join(lines))
    for k, v in subtables:
        chunks.append(
            _git_serialize_toml_table(f"{prefix}.{_git_toml_quote_key(k)}", v)
        )
    return "\n\n".join(c for c in chunks if c)


def _git_restore_pyproject_pytest(wt_base: Path, wt_c2: Path) -> None:
    base_pp = wt_base / "pyproject.toml"
    c2_pp = wt_c2 / "pyproject.toml"

    base_pytest_obj: object = None
    base_sections: list[str] = []
    if base_pp.is_file():
        try:
            base_text = base_pp.read_text(encoding="utf-8")
            base_data = tomllib.loads(base_text)
        except (tomllib.TOMLDecodeError, OSError, UnicodeDecodeError):
            base_data = {}
        if isinstance(base_data.get("tool"), dict) and "pytest" in base_data["tool"]:
            base_pytest_obj = base_data["tool"]["pytest"]
            _, base_sections = _git_scan_toml_pytest_sections(base_text)

    base_pytest_blocks: list[str] = []
    if base_pytest_obj is not None:
        use_raw = False
        if base_sections:
            raw_joined = "\n".join(sec.strip("\n") for sec in base_sections) + "\n"
            try:
                parsed_raw = tomllib.loads(raw_joined)
                if (
                    isinstance(parsed_raw.get("tool"), dict)
                    and parsed_raw["tool"].get("pytest") == base_pytest_obj
                ):
                    use_raw = True
            except tomllib.TOMLDecodeError:
                use_raw = False
        if use_raw:
            base_pytest_blocks = [sec.strip("\n") for sec in base_sections]
        elif isinstance(base_pytest_obj, dict):
            serialized = _git_serialize_toml_table("tool.pytest", base_pytest_obj)
            if serialized:
                base_pytest_blocks = [serialized]
        else:
            base_pytest_blocks = [
                f"[tool]\npytest = {_git_toml_format_value(base_pytest_obj)}"
            ]

    if not c2_pp.is_file():
        if base_pytest_blocks:
            combined = "\n\n".join(base_pytest_blocks) + "\n"
            try:
                tomllib.loads(combined)
            except tomllib.TOMLDecodeError:
                return
            c2_pp.write_text(combined, encoding="utf-8", newline="\n")
        return

    try:
        c2_text = c2_pp.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return

    stripped_c2, _ = _git_scan_toml_pytest_sections(c2_text)
    if base_pytest_blocks:
        parts = [stripped_c2.rstrip("\n")] if stripped_c2.strip() else []
        parts.extend(base_pytest_blocks)
        new_text = "\n\n".join(parts) + "\n"
    else:
        new_text = stripped_c2.rstrip("\n") + ("\n" if stripped_c2.strip() else "")

    try:
        tomllib.loads(new_text)
    except tomllib.TOMLDecodeError:
        return
    c2_pp.write_text(new_text, encoding="utf-8", newline="\n")


def _git_restore_package_json_test(wt_base: Path, wt_c2: Path) -> None:
    base_pj = wt_base / "package.json"
    c2_pj = wt_c2 / "package.json"
    if not c2_pj.is_file():
        return

    try:
        c2_data = json.loads(c2_pj.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return
    if not isinstance(c2_data, dict):
        return

    base_data: dict[str, object] = {}
    if base_pj.is_file():
        try:
            loaded = json.loads(base_pj.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                base_data = loaded
        except (json.JSONDecodeError, OSError):
            base_data = {}

    if "jest" in base_data:
        c2_data["jest"] = base_data["jest"]
    else:
        c2_data.pop("jest", None)

    base_scripts = base_data.get("scripts")
    base_test_script = (
        base_scripts.get("test")
        if isinstance(base_scripts, dict) and "test" in base_scripts
        else None
    )
    if base_test_script is not None:
        c2_scripts = c2_data.get("scripts")
        if not isinstance(c2_scripts, dict):
            c2_scripts = {}
            c2_data["scripts"] = c2_scripts
        c2_scripts["test"] = base_test_script
    else:
        c2_scripts = c2_data.get("scripts")
        if isinstance(c2_scripts, dict):
            c2_scripts.pop("test", None)

    c2_pj.write_text(json.dumps(c2_data, indent=2) + "\n", encoding="utf-8", newline="\n")


def prepare_cell2_tree(
    wt_head: Path,
    wt_base: Path,
    dest_dir: Path | None = None,
) -> Path:
    wt_c2 = (
        dest_dir
        if dest_dir is not None
        else Path(tempfile.mkdtemp(dir=wt_head.parent, prefix="tg_c2_"))
    )
    shutil.copytree(
        wt_head,
        wt_c2,
        symlinks=True,
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", "*.pyc", "*.pyo"),
    )

    # Remove all TEST-surface files and INTEGRITY runner configs from wt_c2
    for root, _, files in os.walk(wt_c2):
        root_path = Path(root)
        for fname in files:
            fpath = root_path / fname
            rel_posix = _git_norm_posix(fpath.relative_to(wt_c2).as_posix())
            if classify_path(rel_posix) == FileSurface.TEST or _git_is_runner_config(rel_posix):
                fpath.unlink()

    # Copy all TEST-surface files and INTEGRITY runner configs from wt_base
    for root, _, files in os.walk(wt_base):
        root_path = Path(root)
        for fname in files:
            fpath = root_path / fname
            rel_path = fpath.relative_to(wt_base)
            rel_posix = _git_norm_posix(rel_path.as_posix())
            if classify_path(rel_posix) == FileSurface.TEST or _git_is_runner_config(rel_posix):
                dst = wt_c2 / rel_path
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(fpath, dst)

    _git_restore_pyproject_pytest(wt_base, wt_c2)
    _git_restore_package_json_test(wt_base, wt_c2)
    return wt_c2


def _git_is_purely_additive_conftest(base_path: Path, head_path: Path) -> bool:
    if not head_path.is_file():
        return False
    try:
        head_tree = ast.parse(head_path.read_text(encoding="utf-8"))
    except (SyntaxError, OSError):
        return False

    if not base_path.is_file():
        for node in head_tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(
                "pytest_"
            ):
                return False
        return True

    try:
        base_tree = ast.parse(base_path.read_text(encoding="utf-8"))
    except (SyntaxError, OSError):
        return False

    base_dumps = [ast.dump(stmt) for stmt in base_tree.body]
    head_dumps = [ast.dump(stmt) for stmt in head_tree.body]

    base_names: set[str] = set()
    for stmt in base_tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            base_names.add(stmt.name)
        elif isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    base_names.add(target.id)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            base_names.add(stmt.target.id)

    # Every BASE statement must remain verbatim (same AST dump) in HEAD
    matched_indices: set[int] = set()
    for b_dump in base_dumps:
        found = -1
        for idx, h_dump in enumerate(head_dumps):
            if idx not in matched_indices and h_dump == b_dump:
                found = idx
                break
        if found < 0:
            return False
        matched_indices.add(found)

    # Any added top-level statements must be purely additive imports/fixtures/helpers
    for idx, stmt in enumerate(head_tree.body):
        if idx in matched_indices:
            continue
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            continue
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if stmt.name.startswith("pytest_") or stmt.name in base_names:
                return False
            continue
        if isinstance(stmt, ast.Assign):
            names = [t.id for t in stmt.targets if isinstance(t, ast.Name)]
            if not names or any(n.startswith("pytest") or n in base_names for n in names):
                return False
            continue
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            name = stmt.target.id
            if name.startswith("pytest") or name in base_names:
                return False
            continue
        return False

    return True


def prepare_cell3_tree(
    wt_base: Path,
    wt_head: Path,
    changed_files: list[ChangedFile],
    dest_dir: Path | None = None,
) -> Path:
    wt_c3 = (
        dest_dir
        if dest_dir is not None
        else Path(tempfile.mkdtemp(dir=wt_head.parent, prefix="tg_c3_"))
    )
    shutil.copytree(
        wt_base,
        wt_c3,
        symlinks=True,
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", "*.pyc", "*.pyo"),
    )

    for cf in changed_files:
        if cf.status == "D":
            continue
        rel_path = _git_norm_posix(cf.path)
        src_file = wt_head / rel_path
        dst_file = wt_c3 / rel_path
        if cf.surface == FileSurface.TEST:
            if src_file.is_file():
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_file, dst_file)
        elif PurePosixPath(rel_path).name == "conftest.py":
            if _git_is_purely_additive_conftest(wt_base / rel_path, src_file):
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_file, dst_file)

    return wt_c3


def has_executable_src_diff(
    repo_root: Path,
    base_rev: str,
    head_rev: str,
    src_paths: list[str],
    env: Mapping[str, str] | None = None,
) -> bool:
    clean_paths = [_git_norm_posix(p) for p in src_paths if _git_norm_posix(p)]
    if not clean_paths:
        return False

    child_env = _git_child_env(env)
    proc = subprocess.run(
        [
            "git",
            "diff",
            "-w",
            "--ignore-blank-lines",
            "-U0",
            base_rev,
            head_rev,
            "--",
            *clean_paths,
        ],
        shell=False,
        cwd=repo_root,
        env=child_env,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git diff failed ({proc.returncode}): {err}")

    diff_text = proc.stdout.decode("utf-8", errors="replace")
    for line in diff_text.splitlines():
        if line.startswith(("diff --git ", "index ", "--- ", "+++ ", "@@ ")):
            continue
        if not line or line[0] not in {"+", "-"}:
            continue
        body = line[1:].strip()
        if not body:
            continue
        if body.startswith(("#", "//", "/*", "*", "*/")):
            continue
        return True
    return False


def _git_read_rev_file(
    repo_root: Path,
    rev: str,
    rel_path: str,
    env: Mapping[str, str] | None = None,
) -> Optional[str]:
    child_env = _git_child_env(env)
    proc = subprocess.run(
        ["git", "show", f"{rev}:{rel_path}"],
        shell=False,
        cwd=repo_root,
        env=child_env,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", errors="replace")


def _git_diff_hunk_lines(
    repo_root: Path,
    base_rev: str,
    head_rev: str,
    rel_path: str,
    old_path: Optional[str] = None,
    env: Mapping[str, str] | None = None,
) -> tuple[set[int], list[str]]:
    child_env = _git_child_env(env)
    if old_path and old_path != rel_path:
        cmd = ["git", "diff", "-U0", f"{base_rev}:{old_path}", f"{head_rev}:{rel_path}"]
    else:
        cmd = ["git", "diff", "-U0", base_rev, head_rev, "--", rel_path]
    proc = subprocess.run(
        cmd,
        shell=False,
        cwd=repo_root,
        env=child_env,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        return set(), []

    changed_lines: set[int] = set()
    added_texts: list[str] = []
    cur_line = 0
    for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
        m = _GIT_HUNK_RE.match(line)
        if m:
            start = int(m.group(1))
            count = int(m.group(2)) if m.group(2) is not None else 1
            if count == 0:
                changed_lines.add(max(1, start))
            cur_line = start
            continue
        if line.startswith("+++ ") or line.startswith("--- "):
            continue
        if line.startswith("+"):
            changed_lines.add(cur_line)
            added_texts.append(line[1:])
            cur_line += 1
    return changed_lines, added_texts


def _git_py_test_targets(source: str, changed_lines: set[int]) -> Optional[set[str]]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None

    spans: list[tuple[int, int, str]] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(
            "test_"
        ):
            start = min(
                [node.lineno, *(d.lineno for d in node.decorator_list)]
            )
            end = node.end_lineno or node.lineno
            spans.append((start, end, node.name))
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(
                    item, (ast.FunctionDef, ast.AsyncFunctionDef)
                ) and item.name.startswith("test_"):
                    start = min(
                        [item.lineno, *(d.lineno for d in item.decorator_list)]
                    )
                    end = item.end_lineno or item.lineno
                    spans.append((start, end, item.name))

    if not spans:
        return None

    lines = source.splitlines()
    touched: set[str] = set()
    for ln in changed_lines:
        matched_name: Optional[str] = None
        for start, end, name in spans:
            if start <= ln <= end:
                matched_name = name
                break
        if matched_name is not None:
            touched.add(matched_name)
        else:
            # Ignore pure blank/comment lines outside test functions
            if 1 <= ln <= len(lines):
                stripped = lines[ln - 1].strip()
                if not stripped or stripped.startswith("#"):
                    continue
            return None

    return touched if touched else None


def _git_brace_test_targets(
    source: str,
    changed_lines: set[int],
    lang: str,
) -> Optional[set[str]]:
    lines = source.splitlines()
    spans: list[tuple[int, int, str]] = []
    idx = 0
    n = len(lines)
    while idx < n:
        line = lines[idx]
        name: Optional[str] = None
        if lang == "go":
            m = _GIT_GO_FUNC_RE.match(line)
            if m:
                name = m.group(1)
        else:
            m = _GIT_JS_TEST_CALL_RE.search(line)
            if m:
                name = m.group(2)

        if name is not None:
            start = idx + 1
            depth = 0
            saw_open = False
            end = start
            j = idx
            while j < n:
                for ch in lines[j]:
                    if ch == "{":
                        depth += 1
                        saw_open = True
                    elif ch == "}":
                        depth -= 1
                if saw_open and depth <= 0:
                    end = j + 1
                    break
                j += 1
            else:
                end = n
            spans.append((start, end, name))
            idx = max(idx + 1, end)
        else:
            idx += 1

    if not spans:
        return None

    touched: set[str] = set()
    for ln in changed_lines:
        matched_name: Optional[str] = None
        for start, end, name in spans:
            if start <= ln <= end:
                matched_name = name
                break
        if matched_name is not None:
            touched.add(matched_name)
        else:
            if 1 <= ln <= n:
                stripped = lines[ln - 1].strip()
                if not stripped or stripped.startswith(("//", "/*", "*", "*/")):
                    continue
            return None

    return touched if touched else None


def extract_modified_test_targets(
    repo_root: Path,
    base_rev: str,
    head_rev: str,
    test_files: list[ChangedFile],
    env: Mapping[str, str] | None = None,
) -> dict[str, set[str] | None]:
    targets: dict[str, set[str] | None] = {}
    for cf in test_files:
        if cf.surface != FileSurface.TEST or cf.status not in {"A", "M", "R", "C"}:
            continue
        rel = _git_norm_posix(cf.path)
        if cf.status == "A":
            targets[rel] = None
            continue

        changed_lines, _ = _git_diff_hunk_lines(
            repo_root, base_rev, head_rev, rel, old_path=cf.old_path, env=env
        )
        if not changed_lines:
            continue

        head_src = _git_read_rev_file(repo_root, head_rev, rel, env=env)
        if head_src is None:
            targets[rel] = None
            continue

        if rel.endswith(".py"):
            targets[rel] = _git_py_test_targets(head_src, changed_lines)
        elif rel.endswith("_test.go"):
            targets[rel] = _git_brace_test_targets(head_src, changed_lines, "go")
        elif _GIT_JS_TEST_RE.search(rel) or "__tests__" in PurePosixPath(rel).parts:
            targets[rel] = _git_brace_test_targets(head_src, changed_lines, "js")
        else:
            targets[rel] = None
    return targets


def _git_path_matches_module(
    rel_path: str, mod_parts: list[str], raw_symbol: str = ""
) -> bool:
    if not mod_parts:
        return False
    p = PurePosixPath(rel_path)
    no_ext = str(p.with_suffix("")).replace("\\", "/")
    candidates = [no_ext]
    if p.name == "__init__.py" and len(p.parts) >= 2:
        candidates.append("/".join(p.parts[:-1]))

    mod_slash = "/".join(mod_parts)
    for cand in candidates:
        if cand == mod_slash or cand.endswith("/" + mod_slash):
            return True
    # Go package dir match
    if p.suffix == ".go" and len(p.parts) >= 2:
        pkg_dir = "/".join(p.parts[:-1])
        if pkg_dir == mod_slash or pkg_dir.endswith("/" + mod_slash):
            return True
        if "/" in raw_symbol:
            slash_sym = raw_symbol.strip("/")
            if slash_sym == pkg_dir or slash_sym.endswith("/" + pkg_dir):
                return True
    return False


def _git_line_declares_symbol(line: str, symbol: str, rel_path: str) -> bool:
    sym_re = re.escape(symbol)
    if rel_path.endswith(".py"):
        pat = re.compile(rf"^\s*(?:async\s+)?def\s+{sym_re}\b|^\s*class\s+{sym_re}\b")
        return bool(pat.match(line))
    if rel_path.endswith(".go"):
        pat = re.compile(
            rf"^\s*func\s+(?:\([^)]+\)\s+)?{sym_re}\b"
            rf"|^\s*(?:type|var|const)\s+{sym_re}\b"
        )
        return bool(pat.match(line))
    if PurePosixPath(rel_path).suffix in _GIT_JS_SRC_EXTS:
        pat = re.compile(
            rf"^\s*export\s+(?:default\s+)?(?:async\s+)?(?:function|class|const|let|var|type|interface|enum)\s+{sym_re}\b"
        )
        return bool(pat.match(line))
    return False


def match_new_api_declaration(
    repo_root: Path,
    base_rev: str,
    head_rev: str,
    symbol: str,
    src_files: list[ChangedFile],
    env: Mapping[str, str] | None = None,
) -> bool:
    clean_sym = symbol.strip()
    if not clean_sym:
        return False
    parts = [part for part in re.split(r"[./]+", clean_sym) if part]
    if not parts:
        return False
    leaf = parts[-1]
    mod_parts = parts[:-1]

    for cf in src_files:
        if cf.surface != FileSurface.SRC or cf.status not in {"A", "M", "R", "C"}:
            continue
        rel = _git_norm_posix(cf.path)

        # 1. Newly added or renamed file/package matching full symbol (e.g. promo, src.promo, example.com/cart/promo)
        if cf.status in {"A", "R"} and _git_path_matches_module(
            rel, parts, raw_symbol=clean_sym
        ):
            return True

        # 2. If dotted/slashed symbol like promo.apply_promo, require module path match when mod_parts exist
        if mod_parts and not _git_path_matches_module(
            rel, mod_parts, raw_symbol=clean_sym
        ):
            continue

        _, added_lines = _git_diff_hunk_lines(
            repo_root, base_rev, head_rev, rel, old_path=cf.old_path, env=env
        )
        for added in added_lines:
            if _git_line_declares_symbol(added, leaf, rel):
                return True

    return False


def extract_changed_src_symbols(
    repo_root: Path,
    base_rev: str,
    head_rev: str,
    src_files: list[ChangedFile],
    env: Mapping[str, str] | None = None,
) -> set[str]:
    symbols: set[str] = set()
    for cf in src_files:
        if cf.surface != FileSurface.SRC or cf.status not in {"A", "M", "R", "C"}:
            continue
        rel = _git_norm_posix(cf.path)
        p = PurePosixPath(rel)
        if p.stem and p.stem != "__init__":
            symbols.add(p.stem)
        dotted = str(p.with_suffix("")).replace("/", ".")
        if dotted:
            symbols.add(dotted)
            if dotted.endswith(".__init__"):
                symbols.add(dotted[: -len(".__init__")])

        changed_lines, added_lines = _git_diff_hunk_lines(
            repo_root, base_rev, head_rev, rel, old_path=cf.old_path, env=env
        )
        for added in added_lines:
            if rel.endswith(".py"):
                m = _GIT_PY_DECL_RE.match(added)
                if m:
                    symbols.add(m.group(1) or m.group(2))
            elif rel.endswith(".go"):
                m = _GIT_GO_DECL_RE.match(added)
                if m:
                    symbols.add(m.group(1) or m.group(2))
            elif p.suffix in _GIT_JS_SRC_EXTS:
                m = _GIT_JS_DECL_RE.match(added)
                if m:
                    symbols.add(m.group(1))

        # Also include enclosing Python functions/classes whose body was modified
        if rel.endswith(".py") and changed_lines:
            head_src = _git_read_rev_file(repo_root, head_rev, rel, env=env)
            if head_src is not None:
                try:
                    tree = ast.parse(head_src)
                except SyntaxError:
                    tree = None
                if tree is not None:
                    for node in ast.walk(tree):
                        if isinstance(
                            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
                        ):
                            end = node.end_lineno or node.lineno
                            if any(node.lineno <= ln <= end for ln in changed_lines):
                                symbols.add(node.name)

    return symbols
