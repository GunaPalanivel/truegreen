"""Dependency manifest hashing and shared vs split environment planning."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tomllib
from typing import Any, Mapping, Optional

from .config import build_child_env


_DEP_IGNORED_DIRS = frozenset(
    {".git", "node_modules", "vendor", ".venv", "venv", "__pycache__"}
)
_DEP_EXACT_NAMES = frozenset(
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


@dataclass
class DepPlan:
    shared: bool
    base_hash: str
    head_hash: str
    base_env: dict[str, str]
    head_env: dict[str, str]
    notes: list[str] = field(default_factory=list)


def _dep_is_manifest_name(name: str) -> bool:
    if name in _DEP_EXACT_NAMES:
        return True
    return name.startswith("requirements") and name.endswith(".txt")


def _dep_extract_pyproject_deps(raw_bytes: bytes) -> bytes:
    try:
        data = tomllib.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return raw_bytes

    subset: dict[str, Any] = {}
    project = data.get("project")
    if isinstance(project, dict):
        proj_deps: dict[str, Any] = {}
        for key in ("dependencies", "optional-dependencies", "requires-python"):
            if key in project:
                proj_deps[key] = project[key]
        if proj_deps:
            subset["project"] = proj_deps

    if "dependency-groups" in data:
        subset["dependency-groups"] = data["dependency-groups"]

    build_sys = data.get("build-system")
    if isinstance(build_sys, dict) and "requires" in build_sys:
        subset["build-system"] = {"requires": build_sys["requires"]}

    tool = data.get("tool")
    if isinstance(tool, dict):
        poetry = tool.get("poetry")
        if isinstance(poetry, dict):
            poetry_deps: dict[str, Any] = {}
            for key in ("dependencies", "dev-dependencies", "group"):
                if key in poetry:
                    poetry_deps[key] = poetry[key]
            if poetry_deps:
                subset["poetry"] = poetry_deps

    return json.dumps(subset, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _dep_extract_package_json_deps(raw_bytes: bytes) -> bytes:
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return raw_bytes
    if not isinstance(data, dict):
        return raw_bytes

    subset: dict[str, Any] = {}
    for key in (
        "dependencies",
        "devDependencies",
        "peerDependencies",
        "optionalDependencies",
        "overrides",
        "resolutions",
        "engines",
    ):
        if key in data:
            subset[key] = data[key]
    return json.dumps(subset, sort_keys=True, separators=(",", ":")).encode("utf-8")


def compute_manifest_hash(tree_dir: Path) -> str:
    hasher = hashlib.sha256()
    if not tree_dir.is_dir():
        return hasher.hexdigest()

    candidates: list[tuple[str, Path]] = []
    for root, dirs, files in os.walk(tree_dir):
        dirs[:] = sorted(d for d in dirs if d not in _DEP_IGNORED_DIRS)
        root_path = Path(root)
        for fname in sorted(files):
            if _dep_is_manifest_name(fname):
                fpath = root_path / fname
                rel = fpath.relative_to(tree_dir).as_posix()
                candidates.append((rel, fpath))

    candidates.sort(key=lambda item: item[0])
    for rel, fpath in candidates:
        raw = fpath.read_bytes()
        name = fpath.name
        if name == "pyproject.toml":
            payload = _dep_extract_pyproject_deps(raw)
        elif name == "package.json":
            payload = _dep_extract_package_json_deps(raw)
        else:
            payload = raw
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(payload)
        hasher.update(b"\x00")

    return hasher.hexdigest()


def _dep_run_install(
    install_cmd: str,
    wt_dir: Path,
    env_dir: Path,
    env: dict[str, str],
) -> None:
    argv = shlex.split(install_cmd)
    if not argv:
        return

    env["PIP_CACHE_DIR"] = str(env_dir / "pip-cache")
    env["NPM_CONFIG_CACHE"] = str(env_dir / "npm-cache")

    cmd0 = Path(argv[0]).name.lower()
    is_pip = cmd0.startswith("pip") or (
        len(argv) >= 3 and argv[1] == "-m" and argv[2] == "pip"
    )
    if is_pip:
        venv_dir = env_dir / "venv"
        if not venv_dir.exists():
            venv_proc = subprocess.run(
                [sys.executable, "-m", "venv", "--system-site-packages", str(venv_dir)],
                shell=False,
                cwd=wt_dir,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
                check=False,
            )
            if venv_proc.returncode != 0:
                raise RuntimeError(
                    f"venv creation failed ({venv_proc.returncode}): {venv_proc.stderr.strip()}"
                )
        bin_dir = venv_dir / ("Scripts" if os.name == "nt" else "bin")
        env["VIRTUAL_ENV"] = str(venv_dir)
        env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
        if cmd0.startswith("pip"):
            pip_exe = bin_dir / ("pip.exe" if os.name == "nt" else "pip")
            if pip_exe.exists():
                argv = [str(pip_exe), *argv[1:]]
        else:
            py_exe = bin_dir / ("python.exe" if os.name == "nt" else "python")
            if py_exe.exists():
                argv = [str(py_exe), *argv[1:]]

    proc = subprocess.run(
        argv,
        shell=False,
        cwd=wt_dir,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(
            f"dependency install command failed ({proc.returncode}): {detail}"
        )

    nm_dir = wt_dir / "node_modules"
    if nm_dir.is_dir():
        existing_np = env.get("NODE_PATH", "")
        parts = [p for p in existing_np.split(os.pathsep) if p]
        if str(nm_dir) not in parts:
            env["NODE_PATH"] = os.pathsep.join([str(nm_dir), *parts])


def prepare_deps(
    wt_base: Path,
    wt_head: Path,
    tmp_root: Path,
    base_env: Mapping[str, str],
    install_cmd: Optional[str] = None,
) -> DepPlan:
    base_hash = compute_manifest_hash(wt_base)
    head_hash = compute_manifest_hash(wt_head)
    shared = base_hash == head_hash

    clean_base_env = build_child_env(base_env, tmp_root)
    clean_head_env = build_child_env(base_env, tmp_root)
    notes: list[str] = []

    if shared:
        shared_dir = tmp_root / "deps" / "shared"
        shared_dir.mkdir(parents=True, exist_ok=True)
        for target_env in (clean_base_env, clean_head_env):
            target_env["PIP_CACHE_DIR"] = str(shared_dir / "pip-cache")
            target_env["NPM_CONFIG_CACHE"] = str(shared_dir / "npm-cache")
        if install_cmd:
            _dep_run_install(install_cmd, wt_base, shared_dir, clean_base_env)
            clean_head_env.update(clean_base_env)
            notes.append(f"installed shared dependencies under {shared_dir}")
        else:
            notes.append("manifest hashes identical; reusing shared environment")
    else:
        base_dir = tmp_root / "deps" / "base"
        head_dir = tmp_root / "deps" / "head"
        base_dir.mkdir(parents=True, exist_ok=True)
        head_dir.mkdir(parents=True, exist_ok=True)
        clean_base_env["PIP_CACHE_DIR"] = str(base_dir / "pip-cache")
        clean_base_env["NPM_CONFIG_CACHE"] = str(base_dir / "npm-cache")
        clean_head_env["PIP_CACHE_DIR"] = str(head_dir / "pip-cache")
        clean_head_env["NPM_CONFIG_CACHE"] = str(head_dir / "npm-cache")
        if install_cmd:
            _dep_run_install(install_cmd, wt_base, base_dir, clean_base_env)
            _dep_run_install(install_cmd, wt_head, head_dir, clean_head_env)
            notes.append(f"installed split dependencies in {base_dir} and {head_dir}")
        else:
            notes.append("manifest hashes differ; isolated base and head environments")

    return DepPlan(
        shared=shared,
        base_hash=base_hash,
        head_hash=head_hash,
        base_env=clean_base_env,
        head_env=clean_head_env,
        notes=notes,
    )
