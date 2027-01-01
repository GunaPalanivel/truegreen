from pathlib import Path
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("layout", ["ci/truegreen.yaml", "truegreen.yaml"])
def test_replay_checks_both_committed_presets(tmp_path, layout):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    def replay():
        return subprocess.run(
            [sys.executable, str(ROOT / "scripts/replay_preset.py"), base],
            cwd=tmp_path, text=True, capture_output=True, timeout=60,
        )

    git("init", "-q")
    git("config", "user.name", "Installer")
    git("config", "user.email", "installer@example.invalid")
    git("config", "core.autocrlf", "false")
    preset = tmp_path / ".chainguard" / layout
    preset.parent.mkdir(parents=True)
    preset.write_bytes((ROOT / "presets/v2/python/truegreen.yaml").read_bytes().replace(b"\r\n", b"\n"))
    git("add", ".")
    git("commit", "-qm", "install")
    base = git("rev-parse", "HEAD")
    (tmp_path / "README.md").write_bytes(b"Documentation only\n")
    git("add", ".")
    git("commit", "-qm", "docs")
    result = replay()
    assert result.returncode == 0, result.stderr
    assert "SKIPPED" in result.stdout
    preset.write_bytes(preset.read_bytes() + b"# drift\n")
    git("commit", "-qam", "change preset")
    result = replay()
    assert result.returncode == 2
    assert "preset changed" in result.stderr
    assert "CHECKMATE_REPORT_JSON" not in result.stdout
