"""Tests for the container start script."""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "docker" / "start-vsummary.sh"


@pytest.fixture
def run_script(tmp_path):
    """Run the script with a saved login and a stand-in for the bot command."""
    profile = tmp_path / "notebooklm" / "profiles" / "default"
    profile.mkdir(parents=True)
    (profile / "master_token.json").write_text("{}")
    (profile / "storage_state.json").write_text("{}")
    commands = tmp_path / "bin"
    commands.mkdir()
    bot = commands / "vsummary"
    bot.write_text("#!/bin/sh\necho default bot\n")
    bot.chmod(0o755)

    def run(*arguments):
        return subprocess.run(
            ["sh", SCRIPT, *arguments],
            env={
                "PATH": f"{commands}:{os.environ['PATH']}",
                "NOTEBOOKLM_HOME": str(tmp_path / "notebooklm"),
                "NOTEBOOKLM_PROFILE": "default",
            },
            capture_output=True,
            text=True,
            check=False,
        )

    run.profile = profile
    return run


def test_starts_the_bot_by_default(run_script):
    assert run_script().stdout == "default bot\n"


def test_starts_another_command_with_its_arguments(run_script):
    assert run_script("printf", "%s|", "a b", "c").stdout == "a b|c|"


def test_checks_the_login_before_another_command(run_script):
    (run_script.profile / "master_token.json").unlink()

    result = run_script("echo", "started")

    assert result.returncode == 1
    assert "master_token.json" in result.stderr
    assert result.stdout == ""
