from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from nunchaku.config import Service
from nunchaku.gateway import BlockLimiter, _audit


class BlockLimiterTests(unittest.TestCase):
    def test_three_blocks_trigger_cooldown(self) -> None:
        now = [0.0]
        limiter = BlockLimiter(limit=3, window=60, cooldown=30, clock=lambda: now[0])
        for _ in range(3):
            limiter.record("k", True)
        with self.assertRaisesRegex(RuntimeError, "too many blocked requests"):
            limiter.check("k")
        now[0] = 31.0
        limiter.check("k")  # cooldown expired

    def test_window_expires_old_events(self) -> None:
        now = [0.0]
        limiter = BlockLimiter(limit=2, window=10, cooldown=5, clock=lambda: now[0])
        limiter.record("k", True)
        now[0] = 11.0
        limiter.record("k", True)
        limiter.check("k")

    def test_clean_calls_do_not_count(self) -> None:
        now = [0.0]
        limiter = BlockLimiter(limit=1, window=60, cooldown=30, clock=lambda: now[0])
        limiter.record("k", False)
        limiter.check("k")


class AuditTests(unittest.TestCase):
    def test_audit_event_has_counts_not_content(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "services.json"
            config.write_text("{}", encoding="utf-8")
            service = Service("svc", "d", root / "skill", "codex", "127.0.0.1", 8765)
            key = type("Key", (), {"id": "k1"})()
            result = type("Result", (), {
                "redacted": True,
                "blocked_files": ["a.md"],
                "changed_files": [],
                "deleted_files": [],
            })()
            _audit(config, service, key, result)
            text = (root / ".nunchaku" / "logs" / "audit.jsonl").read_text(encoding="utf-8")
            record = json.loads(text.strip())
            self.assertEqual(record["key_id"], "k1")
            self.assertEqual(record["blocked_files"], 1)
            self.assertTrue(record["redacted"])
            self.assertNotIn("secret", text)


if __name__ == "__main__":
    unittest.main()
