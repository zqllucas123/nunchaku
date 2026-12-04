from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from nunchaku.audit import append


class AuditRotationTests(unittest.TestCase):
    def test_rotation_keeps_the_newest_events(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "audit.jsonl"
            for index in range(300):
                append(path, {"i": index, "pad": "x" * 200}, max_bytes=4096, keep=20)
            lines = path.read_text(encoding="utf-8").splitlines()
        self.assertLessEqual(len(lines), 20)
        self.assertEqual(json.loads(lines[-1])["i"], 299)

    def test_small_file_is_not_rotated(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "audit.jsonl"
            append(path, {"i": 1}, max_bytes=4096, keep=20)
            append(path, {"i": 2}, max_bytes=4096, keep=20)
            lines = path.read_text(encoding="utf-8").splitlines()
        self.assertEqual([json.loads(line)["i"] for line in lines], [1, 2])


if __name__ == "__main__":
    unittest.main()
