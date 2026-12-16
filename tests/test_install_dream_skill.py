"""Installer contract for the shared Claude Code and Codex Dream skill."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
SKILL_DIR = ROOT / "skills" / "dream"


def assert_shared_skill_links(home: Path) -> None:
    claude_link = home / ".claude" / "commands" / "dream.md"
    codex_link = home / ".codex" / "skills" / "dream"
    assert claude_link.is_symlink()
    assert claude_link.resolve() == SKILL_DIR / "SKILL.md"
    assert codex_link.is_symlink()
    assert codex_link.resolve() == SKILL_DIR


def test_make_link_skill_installs_both_harnesses(tmp_path: Path) -> None:
    subprocess.run(
        ["make", "link-skill", f"HOME={tmp_path}"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    assert_shared_skill_links(tmp_path)


def test_install_script_installs_both_harnesses(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    uv = bin_dir / "uv"
    uv.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    uv.chmod(0o755)
    env = {**os.environ, "HOME": str(tmp_path), "PATH": f"{bin_dir}:{os.environ['PATH']}"}

    subprocess.run(
        ["bash", str(ROOT / "install.sh")],
        cwd=ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    assert_shared_skill_links(tmp_path)


@pytest.mark.parametrize(
    "relative_destination",
    [Path(".claude/commands/dream.md"), Path(".codex/skills/dream")],
)
def test_make_link_skill_refuses_non_symlink_destination(
    tmp_path: Path, relative_destination: Path
) -> None:
    destination = tmp_path / relative_destination
    destination.mkdir(parents=True)

    result = subprocess.run(
        ["make", "link-skill", f"HOME={tmp_path}"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert "refusing to replace non-symlink" in result.stderr
    assert destination.is_dir()


@pytest.mark.parametrize(
    "relative_destination",
    [Path(".claude/commands/dream.md"), Path(".codex/skills/dream")],
)
def test_install_script_refuses_non_symlink_before_changing_either_link(
    tmp_path: Path, relative_destination: Path
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    uv = bin_dir / "uv"
    uv.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    uv.chmod(0o755)
    destination = tmp_path / relative_destination
    destination.mkdir(parents=True)
    env = {**os.environ, "HOME": str(tmp_path), "PATH": f"{bin_dir}:{os.environ['PATH']}"}

    result = subprocess.run(
        ["bash", str(ROOT / "install.sh")],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert "refusing to replace non-symlink" in result.stderr
    assert destination.is_dir()
    other_destination = (
        tmp_path / ".codex" / "skills" / "dream"
        if relative_destination.parts[0] == ".claude"
        else tmp_path / ".claude" / "commands" / "dream.md"
    )
    assert not other_destination.exists()
