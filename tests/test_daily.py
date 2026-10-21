import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


BASH = "C:/Program Files/Git/bin/bash.exe" if os.name == "nt" else shutil.which("bash")


@unittest.skipUnless(BASH and Path(BASH).exists(), "bash is required")
class TestDaily(unittest.TestCase):
    def run_daily(self, source):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shutil.copyfile(Path(__file__).resolve().parents[1] / "daily.sh", root / "daily.sh")
            uv = root / ".local" / "bin" / "uv"
            uv.parent.mkdir(parents=True)
            uv.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "$COMMAND_LOG"\n', encoding="utf-8", newline="\n")
            uv.chmod(0o755)
            log = root / "commands.log"
            env = {**os.environ, "HOME": root.as_posix(), "COMMAND_LOG": log.as_posix(),
                   "SWARM_DAILY_SOURCE": source, "SWARM_DAILY_DIR": "daily", "SWARM_DAILY_LLM": "mock"}
            result = subprocess.run([BASH, "daily.sh"], cwd=root, env=env, capture_output=True, text=True)
            commands = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
            return result, commands

    def test_hyperliquid_passes_source_to_preflight_and_snapshot(self):
        result, commands = self.run_daily("hyperliquid")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("run python -m cipher_swarm preflight --source hyperliquid", commands)
        self.assertTrue(any("snapshot --source hyperliquid --out " in command for command in commands))

    def test_live_keeps_default_preflight_and_snapshot(self):
        result, commands = self.run_daily("live")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("run python -m cipher_swarm preflight", commands)
        self.assertTrue(any("snapshot --source live --out " in command for command in commands))

    def test_synthetic_skips_preflight_and_keeps_default_snapshot(self):
        result, commands = self.run_daily("synthetic")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any("preflight" in command for command in commands))
        self.assertTrue(any("snapshot --out " in command for command in commands))

    def test_invalid_source_is_rejected(self):
        result, commands = self.run_daily("other")
        self.assertEqual(result.returncode, 2)
        self.assertIn("SWARM_DAILY_SOURCE must be", result.stderr)
        self.assertEqual(commands, [])
