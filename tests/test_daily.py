from datetime import datetime, timezone
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


BASH = "C:/Program Files/Git/bin/bash.exe" if os.name == "nt" else shutil.which("bash")


@unittest.skipUnless(BASH and Path(BASH).exists(), "bash is required")
class TestDaily(unittest.TestCase):
    def run_daily(self, source, prepare=None):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            if prepare:
                (root / "daily").mkdir()
                prepare(root / "daily")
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
            self.files = sorted(f.name for f in (root / "daily").iterdir()) if (root / "daily").exists() else []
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

    def test_leftover_tmp_snapshot_for_today_is_removed(self):
        today = datetime.now(timezone.utc).strftime("%Y%m%d")

        def prepare(daily):
            for name in (f"snap-{today}.db.tmp", f"snap-{today}.db.tmp-journal", "snap-20000101.db.tmp"):
                (daily / name).write_bytes(b"partial")

        result, _ = self.run_daily("hyperliquid", prepare)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(f"snap-{today}.db.tmp", self.files)
        self.assertNotIn(f"snap-{today}.db.tmp-journal", self.files)
        self.assertIn("snap-20000101.db.tmp", self.files)  # only the same day's leftovers

    def test_same_day_rerun_gets_a_suffixed_run_id(self):
        today = datetime.now(timezone.utc).strftime("%Y%m%d")
        result, commands = self.run_daily("hyperliquid", lambda daily: (daily / "scores.db").write_bytes(b""))
        self.assertEqual(result.returncode, 0, result.stderr)
        run = next(command for command in commands if " run --llm " in command)
        self.assertRegex(run, rf"--run-id daily-{today}-\d{{4}} ")

    def test_invalid_source_is_rejected(self):
        result, commands = self.run_daily("other")
        self.assertEqual(result.returncode, 2)
        self.assertIn("SWARM_DAILY_SOURCE must be", result.stderr)
        self.assertEqual(commands, [])
