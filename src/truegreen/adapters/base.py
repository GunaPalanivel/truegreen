"""Runner adapter protocol, ID normalization, failure classification, and JUnit XML."""

from __future__ import annotations

import os
from pathlib import Path
import re
from typing import Mapping, Optional, Protocol
import sys
import xml.etree.ElementTree as ET

from ..config import build_child_env
from ..git_ops import ChangedFile
from ..models import FailureKind, TestResult


_BASE_DID_NOT_RAISE_RE = re.compile(r"\bDID NOT RAISE\b")
_BASE_JUNIT_ASSERTION_MESSAGE_RE = re.compile(r"^(?:AssertionError\b|assert\s)")
_BASE_ESM_MISSING_EXPORT_RE = re.compile(
    r"The requested module ['\"]([^'\"]+)['\"] does not provide an export named ['\"]([^'\"]+)['\"]"
)
_BASE_SYNTAX_RE = re.compile(
    r"\b(?:SyntaxError|IndentationError|TabError)\b"
    r"|syntax error:"
    r"|expected\s+(?:';'|\)|operand),\s+found"
    r"|Unexpected token\b"
    r"|\bTS(?:1005|1109)\b"
)
_BASE_MISSING_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"No module named ['\"]([^'\"]+)['\"]"), "single"),
    (
        re.compile(r"cannot import name ['\"]([^'\"]+)['\"] from ['\"]([^'\"]+)['\"]"),
        "from_import",
    ),
    (re.compile(r"cannot import name ['\"]([^'\"]+)['\"]"), "single"),
    (
        re.compile(r"module ['\"]([^'\"]+)['\"] has no attribute ['\"]([^'\"]+)['\"]"),
        "mod_attr",
    ),
    (
        re.compile(
            r"(?:type object ['\"][^'\"]+['\"]|['\"][^'\"]+['\"] object) has no attribute ['\"]([^'\"]+)['\"]"
        ),
        "single",
    ),
    (
        re.compile(r"NameError:\s*(?:free variable|name) ['\"]([^'\"]+)['\"] is not defined"),
        "single",
    ),
    (re.compile(r"\bundefined:\s*([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)?)"), "single"),
    (
        re.compile(
            r"\S+\.([A-Za-z_]\w*)\s+undefined\s+\(type\s+[^\n]+?\s+has no field or method\s+\1\)"
        ),
        "single",
    ),
    (re.compile(r'cannot find package "([^"]+)"'), "single"),
    (re.compile(r"package ([^\s]+) is not in (?:std|GOROOT)"), "single"),
    (re.compile(r"Cannot find module ['\"]([^'\"]+)['\"]"), "single"),
    (
        re.compile(r"ReferenceError:\s*([A-Za-z_$][\w$]*) is not defined"),
        "single",
    ),
    (
        re.compile(
            r"(?:TypeError:[ \t]*|(?:^|\n)name:[ \t]*TypeError[ \t]*\r?\n(?:(?:code|error):[^\n]*\r?\n)*(?:error:[ \t]*)?)"
            r"(?:[A-Za-z_$][\w$]*\.)?([A-Za-z_$][\w$]*) is not a function"
        ),
        "single",
    ),
    (re.compile(r"has no exported member ['\"]([^'\"]+)['\"]"), "single"),
    (re.compile(r"Cannot find name ['\"]([^'\"]+)['\"]"), "single"),
)
_BASE_SIGNATURE_RE = re.compile(
    r"TypeError:.*(?:"
    r"takes \d+(?: to \d+)? positional arguments?(?: but \d+ (?:was|were) given)?"
    r"|takes from \d+ to \d+ positional arguments"
    r"|missing \d+ required (?:positional|keyword-only) arguments?"
    r"|got an unexpected keyword argument"
    r"|positional argument follows"
    r")"
    r"|not enough arguments in call to"
    r"|too many arguments in call to"
    r"|cannot use .+ as .+"
    r"|wrong number of arguments"
    r"|Expected \d+ arguments?, but got \d+"
    r"|\bTS(?:2554|2345)\b"
)
_BASE_ASSERTION_RE = re.compile(
    r"\b(?:AssertionError|ERR_ASSERTION)\b"
    r"|(?:^|\s)E\s+assert\b"
    r"|Error:\s+Not equal:"
    r"|expected\s+.+,\s+got\s+"
    r"|want\s+.+,\s+got\s+"
    r"|\bgot(?:\s*[:=]|\s+)[^\n]+?\bwant(?:\s*[:=]|\s+|$)"
    r"|=\s*[^\n,]+,\s*want(?:\s|:|$)"
    r"|\bexpect\("
    r"|\.(?:toBe|toEqual|toStrictEqual)\("
    r"|!=\s*"
)
_BASE_INFRA_RE = re.compile(
    r"\b(?:TimeoutExpired|PermissionError|MemoryError|CalledProcessError|ConnectionRefusedError)\b"
    r"|timed out"
    r"|No space left on device"
    r"|Segmentation fault"
    r"|\b(?:EACCES|ENOMEM)\b"
)
_BASE_FILE_LINE_RE = re.compile(r"([^\s:'\"<>]+?\.(?:py|go|[cm]?[jt]sx?)):(\d+):")


class RunnerAdapter(Protocol):
    name: str
    wolfi_package: str

    def detect(self, wt_dir: Path, changed_files: list[ChangedFile]) -> bool: ...

    def is_available(
        self, wt_dir: Path, env: Mapping[str, str] | None = None
    ) -> tuple[bool, Optional[str]]: ...

    def collect_test_ids(
        self, wt_dir: Path, env: Mapping[str, str], timeout: int
    ) -> tuple[set[str], Optional[str]]: ...

    def run(
        self,
        wt_dir: Path,
        env: Mapping[str, str],
        timeout: int,
        target_tests: list[str] | None = None,
    ) -> list[TestResult]: ...


def _base_norm_prefixes(wt_dir: Path) -> list[str]:
    candidates = [
        os.path.realpath(wt_dir),
        os.path.abspath(wt_dir),
        str(wt_dir),
    ]
    prefixes: list[str] = []
    seen: set[str] = set()
    for cand in candidates:
        norm = os.path.normcase(cand).replace("\\", "/").rstrip("/")
        if norm and norm not in seen:
            seen.add(norm)
            prefixes.append(norm)
    prefixes.sort(key=len, reverse=True)
    return prefixes


def normalize_test_id(raw_id: str, wt_dir: Path) -> str:
    text = raw_id.strip()
    if not text:
        return ""

    path_part, sep, rest = text.partition("::")
    slashed = path_part.replace("\\", "/")
    norm_slashed = os.path.normcase(slashed).replace("\\", "/").rstrip("/")

    rel = slashed
    for prefix in _base_norm_prefixes(wt_dir):
        if norm_slashed == prefix:
            rel = "." if sep else ""
            break
        if norm_slashed.startswith(prefix + "/"):
            rel = slashed[len(prefix) + 1 :]
            break

    while rel.startswith("./"):
        rel = rel[2:]
    if rel != ".":
        rel = rel.lstrip("/")
    return f"{rel}{sep}{rest}" if sep else rel


def base_test_id(test_id: str, runner_name: str = "") -> str:
    rname = runner_name.strip().lower()
    path_part, first_sep, rest = test_id.partition("::")

    if rname == "pytest":
        if first_sep:
            if "[" in rest and rest.endswith("]"):
                rest = rest.split("[", 1)[0]
            return f"{path_part}{first_sep}{rest}"
        if "[" in test_id and test_id.endswith("]"):
            return test_id.split("[", 1)[0]
        return test_id

    if not rname:
        if first_sep:
            if "[" in rest and rest.endswith("]") and " " not in rest.split("[", 1)[0]:
                rest = rest.split("[", 1)[0]
                return f"{path_part}{first_sep}{rest}"
        elif "[" in test_id and test_id.endswith("]") and " " not in test_id.split("[", 1)[0]:
            return test_id.split("[", 1)[0]

    head, sep, leaf = test_id.rpartition("::")
    if not sep:
        head = ""
        leaf = test_id

    if rname == "go" or (
        not rname
        and "/" in leaf
        and " " not in leaf
        and leaf.startswith(("Test", "Benchmark", "Fuzz", "Example"))
    ):
        leaf = leaf.split("/", 1)[0]

    return f"{head}{sep}{leaf}" if sep else leaf


def _base_is_windows_apps_path(path_str: str) -> bool:
    if os.name != "nt":
        return False
    for probe in (path_str, os.path.realpath(path_str)):
        parts = os.path.normcase(os.path.abspath(probe)).split(os.sep)
        if "windowsapps" in parts:
            return True
    return False


def resolve_python_executable(env: Mapping[str, str]) -> str:
    names = ("python3.13", "python3", "python")
    exts = (".exe", "") if os.name == "nt" else ("",)
    search_dirs: list[str] = []

    venv_val = (env.get("VIRTUAL_ENV") or "").strip().strip('"')
    if venv_val:
        sub_dirs = ("Scripts", "bin") if os.name == "nt" else ("bin",)
        for sub in sub_dirs:
            venv_bin = os.path.join(venv_val, sub)
            if os.path.isdir(venv_bin):
                search_dirs.append(venv_bin)

    path_val = env.get("PATH", "")
    if path_val:
        for directory in path_val.split(os.pathsep):
            dir_clean = directory.strip().strip('"')
            if dir_clean:
                search_dirs.append(dir_clean)

    for dir_clean in search_dirs:
        if _base_is_windows_apps_path(dir_clean):
            continue
        for exe_name in names:
            for ext in exts:
                cand = os.path.join(dir_clean, exe_name + ext)
                if (
                    os.path.isfile(cand)
                    and os.access(cand, os.X_OK)
                    and not _base_is_windows_apps_path(cand)
                ):
                    return cand
    return sys.executable


def _base_child_env(env: Mapping[str, str], tmp_root: Path) -> dict[str, str]:
    extra: dict[str, str] = {"PYTHONDONTWRITEBYTECODE": "1"}
    keys = ["VIRTUAL_ENV", "PIP_CACHE_DIR", "NPM_CONFIG_CACHE", "PYTHONPATH"]
    if os.name == "nt":
        keys.extend(["APPDATA", "LOCALAPPDATA", "PATHEXT", "COMSPEC"])
    for key in keys:
        if key in env:
            extra[key] = env[key]
    return build_child_env(env, tmp_root, extra=extra)


def _base_normalize_esm_module(mod: str, export_name: str) -> str:
    raw = mod.strip()
    if raw.startswith("file://") or raw.startswith("/") or (len(raw) >= 2 and raw[1] == ":"):
        clean = Path(raw.removeprefix("file://")).stem
        return f"{clean}.{export_name}" if clean else export_name
    if raw.startswith(("./", "../")):
        clean = raw
        while clean.startswith(("./", "../")):
            clean = clean[2:] if clean.startswith("./") else clean[3:]
        for ext in (".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx"):
            if clean.endswith(ext):
                clean = clean[: -len(ext)]
                break
        clean = clean.strip("/")
        return f"{clean}.{export_name}" if clean else export_name
    return export_name


def classify_failure_kind(text: str) -> tuple[FailureKind, Optional[str]]:
    if not text or not text.strip():
        return FailureKind.OTHER, None

    if _BASE_DID_NOT_RAISE_RE.search(text):
        return FailureKind.ASSERTION, None

    esm_match = _BASE_ESM_MISSING_EXPORT_RE.search(text)
    if esm_match:
        return FailureKind.MISSING_SYMBOL, _base_normalize_esm_module(
            esm_match.group(1), esm_match.group(2)
        )

    if _BASE_SYNTAX_RE.search(text):
        return FailureKind.SYNTAX, None

    for pattern, mode in _BASE_MISSING_PATTERNS:
        match = pattern.search(text)
        if match:
            if mode == "from_import":
                sym, mod = match.group(1), match.group(2)
                if "(" not in mod and "unknown location" not in mod:
                    return FailureKind.MISSING_SYMBOL, f"{mod}.{sym}"
                return FailureKind.MISSING_SYMBOL, sym
            if mode == "mod_attr":
                return FailureKind.MISSING_SYMBOL, f"{match.group(1)}.{match.group(2)}"
            sym_val = match.group(1)
            if sym_val.endswith((".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx")):
                sym_val = Path(sym_val).stem
            return FailureKind.MISSING_SYMBOL, sym_val

    if _BASE_SIGNATURE_RE.search(text):
        return FailureKind.SIGNATURE, None

    if _BASE_ASSERTION_RE.search(text):
        return FailureKind.ASSERTION, None

    if _BASE_INFRA_RE.search(text):
        return FailureKind.INFRA, None

    return FailureKind.OTHER, None


def _base_resolve_file_from_dotted(
    dotted: str, wt_dir: Path
) -> tuple[Optional[str], list[str]]:
    parts = [part for part in dotted.split(".") if part]
    for idx in range(len(parts), 0, -1):
        mod_rel = "/".join(parts[:idx])
        py_file = wt_dir / f"{mod_rel}.py"
        if py_file.is_file():
            return f"{mod_rel}.py", parts[idx:]
        init_file = wt_dir / mod_rel / "__init__.py"
        if init_file.is_file():
            return f"{mod_rel}/__init__.py", parts[idx:]

    # Fallback when test directory lacks __init__.py (e.g. classname="test_foo" for tests/test_foo.py)
    if wt_dir.is_dir():
        for idx in range(len(parts), 0, -1):
            suffix = "/".join(parts[:idx]) + ".py"
            matches: list[str] = []
            for root, dirs, files in os.walk(wt_dir):
                dirs[:] = sorted(
                    d
                    for d in dirs
                    if d
                    not in {
                        ".git",
                        "node_modules",
                        "vendor",
                        ".venv",
                        "venv",
                        "__pycache__",
                    }
                )
                root_path = Path(root)
                for fname in sorted(files):
                    if not fname.endswith(".py"):
                        continue
                    rel = (root_path / fname).relative_to(wt_dir).as_posix()
                    if rel == suffix or rel.endswith("/" + suffix):
                        matches.append(rel)
            if len(matches) == 1:
                return matches[0], parts[idx:]
    return None, parts


def _base_extract_file_line(
    text: str, wt_dir: Path
) -> tuple[Optional[str], Optional[int]]:
    fallback: tuple[Optional[str], Optional[int]] = (None, None)
    for match in _BASE_FILE_LINE_RE.finditer(text):
        raw_path, line_str = match.group(1), match.group(2)
        norm_rel = normalize_test_id(raw_path, wt_dir)
        try:
            line_num: Optional[int] = int(line_str)
        except ValueError:
            line_num = None
        if (wt_dir / norm_rel).is_file():
            return norm_rel, line_num
        if fallback[0] is None and not os.path.isabs(raw_path) and not raw_path.startswith(("/", "\\")):
            fallback = (norm_rel, line_num)
    return fallback


def parse_junit_xml(xml_path: Path, wt_dir: Path) -> list[TestResult]:
    tree = ET.parse(xml_path)
    root = tree.getroot()
    testcases: list[ET.Element] = []
    if root.tag == "testcase":
        testcases = [root]
    else:
        testcases = list(root.iter("testcase"))

    results: list[TestResult] = []
    for tc in testcases:
        classname = (tc.attrib.get("classname") or "").strip()
        name = (tc.attrib.get("name") or "").strip()
        file_attr = (tc.attrib.get("file") or "").strip()
        line_attr = (tc.attrib.get("line") or "").strip()

        error_el = tc.find("error")
        fail_el = tc.find("failure")
        skip_el = tc.find("skipped")

        err_msg_attr = error_el.attrib.get("message", "") if error_el is not None else ""
        is_collection_err = error_el is not None and (
            not classname
            or not name
            or classname == "pytest"
            or "collection" in err_msg_attr.lower()
        )

        rel_file: Optional[str] = None
        cls_parts: list[str] = []
        if file_attr:
            rel_file = normalize_test_id(file_attr, wt_dir)
            if classname:
                _, cls_parts = _base_resolve_file_from_dotted(classname, wt_dir)
        elif is_collection_err:
            probe = name if (not classname or classname == "pytest") else classname
            if probe and probe != "pytest":
                norm_probe = normalize_test_id(probe, wt_dir)
                if ("/" in norm_probe or norm_probe.endswith(".py")) and (wt_dir / norm_probe).is_file():
                    rel_file = norm_probe
                else:
                    rel_file, _ = _base_resolve_file_from_dotted(probe, wt_dir)
        elif classname:
            rel_file, cls_parts = _base_resolve_file_from_dotted(classname, wt_dir)

        line_no: Optional[int] = None
        if line_attr.isdigit():
            line_no = int(line_attr)

        if error_el is not None:
            raw_msg = "\n".join(
                part
                for part in (err_msg_attr.strip(), (error_el.text or "").strip())
                if part
            )
            fk, sym = classify_failure_kind(raw_msg)
            status = "error"
        elif fail_el is not None:
            fail_msg_attr = (fail_el.attrib.get("message") or "").strip()
            raw_msg = "\n".join(
                part
                for part in (fail_msg_attr, (fail_el.text or "").strip())
                if part
            )
            # Pytest includes source excerpts and asserted values in the failure body.
            # A quoted runner diagnostic there does not change the assertion's kind.
            if _BASE_JUNIT_ASSERTION_MESSAGE_RE.match(fail_msg_attr):
                fk, sym = FailureKind.ASSERTION, None
            else:
                fk, sym = classify_failure_kind(raw_msg)
            status = "failed"
        elif skip_el is not None:
            skip_msg = (skip_el.attrib.get("message") or "").strip()
            skip_type = (skip_el.attrib.get("type") or "").lower()
            raw_msg = "\n".join(
                part for part in (skip_msg, (skip_el.text or "").strip()) if part
            )
            status = (
                "xfailed"
                if "xfail" in skip_type or "xfail" in skip_msg.lower()
                else "skipped"
            )
            fk, sym = None, None
        else:
            raw_msg = ""
            fk, sym = None, None
            status = "passed"

        if raw_msg and (rel_file is None or line_no is None):
            found_file, found_line = _base_extract_file_line(raw_msg, wt_dir)
            if rel_file is None and found_file is not None:
                rel_file = found_file
            if line_no is None and found_line is not None:
                line_no = found_line

        if is_collection_err:
            scope = "module"
            test_id = rel_file or normalize_test_id(
                name or classname or "<module>", wt_dir
            )
        else:
            scope = "test"
            if rel_file:
                if cls_parts:
                    test_id = f"{rel_file}::{'::'.join(cls_parts)}::{name}"
                elif name:
                    test_id = f"{rel_file}::{name}"
                else:
                    test_id = rel_file
            elif classname and name:
                test_id = normalize_test_id(f"{classname}::{name}", wt_dir)
            else:
                test_id = normalize_test_id(name or classname or "<unknown>", wt_dir)

        results.append(
            TestResult(
                test_id=test_id,
                scope=scope,
                status=status,
                failure_kind=fk,
                message=raw_msg,
                file=rel_file,
                line=line_no,
                missing_symbol=sym,
            )
        )

    return results
