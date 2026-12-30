"""Environment, label, temp-dir, and deadline configuration for truegreen."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import tempfile
import time
from typing import Mapping, Optional


_SAFE_CHILD_ENV_KEYS = frozenset(
    {
        "PATH",
        "HOME",
        "USERPROFILE",
        "SYSTEMROOT",
        "TMP",
        "TEMP",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "GOPATH",
        "GOMODCACHE",
        "GOCACHE",
        "NODE_PATH",
        "PYTHONUSERBASE",
        "LANG",
        "LC_ALL",
    }
)
_WINDOWS_CHILD_ENV_KEYS = frozenset({"APPDATA", "LOCALAPPDATA", "PATHEXT", "COMSPEC"})


@dataclass(frozen=True)
class TruegreenConfig:
    repo_root: Path
    base_rev: str
    head_rev: str
    pr_labels: tuple[str, ...]
    allow_spec_label: str
    run_head_tests: bool
    runner: str
    test_cmd: Optional[str]
    junit_path: Optional[str]
    install_cmd: Optional[str]
    tmp_root: Path
    deadline_epoch: Optional[float]
    pr_number: str = ""

    @property
    def spec_override_active(self) -> bool:
        return bool(self.allow_spec_label) and self.allow_spec_label in self.pr_labels


def _parse_pr_labels(raw: str) -> tuple[str, ...]:
    text = raw.strip()
    if not text:
        return ()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return tuple(part.strip() for part in text.split(",") if part.strip())
    if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
        return ()
    return tuple(item.strip() for item in parsed if item.strip())


def _is_writable_dir(path: Path, create: bool) -> bool:
    try:
        if path.exists():
            if not path.is_dir():
                return False
        elif create:
            path.mkdir(parents=True, exist_ok=True)
        else:
            return False
        with tempfile.NamedTemporaryFile(dir=path, prefix=".tg_probe_"):
            pass
        return True
    except OSError:
        return False


def _resolve_tmp_root(raw_tmpdir: Optional[str]) -> Path:
    candidate_str = (raw_tmpdir or "").strip()
    if candidate_str:
        # On Windows, POSIX paths like /var/tmp have no drive letter and must fall back.
        if os.name == "nt" and candidate_str.startswith("/"):
            if _is_writable_dir(Path(candidate_str), create=False):
                return Path(candidate_str)
        else:
            candidate = Path(candidate_str)
            if _is_writable_dir(candidate, create=True):
                return candidate
    elif os.name != "nt":
        posix_default = Path("/var/tmp")
        if _is_writable_dir(posix_default, create=True):
            return posix_default

    return Path(tempfile.gettempdir())


def _parse_deadline_epoch(raw: Optional[str]) -> Optional[float]:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        numeric = float(text)
    except ValueError:
        numeric = None
    if numeric is not None:
        return numeric if math.isfinite(numeric) else None

    iso_text = text[:-1] + "+00:00" if text[-1] in {"Z", "z"} else text
    try:
        dt = datetime.fromisoformat(iso_text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _parse_bool(raw: Optional[str], default: bool = True) -> bool:
    if raw is None:
        return default
    text = raw.strip().lower()
    if not text:
        return default
    return text not in {"false", "0", "no", "off"}


def load_config(
    repo_root: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> TruegreenConfig:
    effective_env = os.environ if env is None else env
    effective_root = Path.cwd() if repo_root is None else Path(repo_root)

    base_rev = effective_env.get("CHAINGUARD_BASE_REVISION", "").strip()
    head_rev = effective_env.get("CHECKMATE_HEAD_REF", "HEAD").strip() or "HEAD"
    pr_labels = _parse_pr_labels(effective_env.get("CHECKMATE_PR_LABELS", ""))
    allow_spec_label = effective_env.get(
        "CHECKMATE_ALLOW_SPEC_LABEL", "spec-change"
    ).strip()
    run_head_tests = _parse_bool(effective_env.get("CHECKMATE_RUN_HEAD_TESTS"), True)
    runner = effective_env.get("CHECKMATE_RUNNER", "auto").strip() or "auto"
    test_cmd = (effective_env.get("CHECKMATE_TEST_CMD") or "").strip() or None
    junit_path = (effective_env.get("CHECKMATE_JUNIT_PATH") or "").strip() or None
    install_cmd = (effective_env.get("CHECKMATE_INSTALL_CMD") or "").strip() or None
    tmp_root = _resolve_tmp_root(effective_env.get("TMPDIR"))
    deadline_epoch = _parse_deadline_epoch(effective_env.get("CG_DEADLINE"))

    return TruegreenConfig(
        repo_root=effective_root,
        base_rev=base_rev,
        head_rev=head_rev,
        pr_labels=pr_labels,
        allow_spec_label=allow_spec_label,
        run_head_tests=run_head_tests,
        runner=runner,
        test_cmd=test_cmd,
        junit_path=junit_path,
        install_cmd=install_cmd,
        tmp_root=tmp_root,
        deadline_epoch=deadline_epoch,
        pr_number=effective_env.get("CHECKMATE_PR_NUMBER", "").strip(),
    )


def compute_cell_timeout(
    deadline_epoch: Optional[float],
    remaining_cells: int,
    now: Optional[float] = None,
) -> int:
    if deadline_epoch is None:
        return 180
    current = time.time() if now is None else now
    budget = int((deadline_epoch - current - 5) // max(1, remaining_cells))
    return min(180, max(15, budget))


def build_child_env(
    base_env: Mapping[str, str],
    tmp_root: Path,
    extra: Mapping[str, str] | None = None,
) -> dict[str, str]:
    allowed = (
        _SAFE_CHILD_ENV_KEYS | _WINDOWS_CHILD_ENV_KEYS
        if os.name == "nt"
        else _SAFE_CHILD_ENV_KEYS
    )
    out: dict[str, str] = {}
    for key, value in base_env.items():
        upper = key.upper()
        if upper.startswith("CHECKMATE_"):
            continue
        if upper in allowed:
            out[key] = value
    out["TMPDIR"] = str(tmp_root)
    out["CI"] = "true"
    out["PYTHONUTF8"] = "1"
    out["PYTHONIOENCODING"] = "utf-8"
    if extra:
        for key, value in extra.items():
            if not key.upper().startswith("CHECKMATE_"):
                out[key] = value
    return out
