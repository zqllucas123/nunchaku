from __future__ import annotations

import base64
import json
import hashlib
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from nunchaku.bridge import _apply, _snapshot
from nunchaku.config import Service, load_services
from nunchaku.runner import MAX_FILES, _int_env, _record, _run_sync
from nunchaku.server import SkillResult


class ConfigTests(unittest.TestCase):
    def test_loads_multiple_services_and_rejects_duplicate_port(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            skill = root / "private"
            skill.mkdir()
            (skill / "SKILL.md").write_text("---\nname: private\n---\n")
            config = root / "services.json"
            data = {"services": [
                {"name": "first", "description": "First", "skill": "private", "engine": "codex", "port": 8765},
                {"name": "second", "description": "Second", "skill": "private", "engine": "claude", "port": 8766},
            ]}
            config.write_text(json.dumps(data))
            self.assertEqual([s.name for s in load_services(config)], ["first", "second"])
            data["services"][1]["port"] = 8765
            config.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "duplicate host/port"):
                load_services(config)

    def test_custom_engine_requires_command_and_args(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "private").mkdir()
            (root / "private" / "SKILL.md").write_text("x")
            config = root / "services.json"
            entry = {"name": "mine", "description": "Mine", "skill": "private", "engine": "custom", "port": 8765}
            for extra, error in [({"args": ["{prompt}"]}, "requires command"),
                                 ({"command": "my-agent"}, "args must be"),
                                 ({"command": "my-agent", "args": [""]}, "args must be")]:
                with self.subTest(extra=extra):
                    config.write_text(json.dumps({"services": [{**entry, **extra}]}))
                    with self.assertRaisesRegex(ValueError, error):
                        load_services(config)
            config.write_text(json.dumps({"services": [{**entry, "engine": "codex", "args": ["x"]}]}))
            with self.assertRaisesRegex(ValueError, "only applies"):
                load_services(config)
            config.write_text(json.dumps({"services": [{**entry, "command": "my-agent", "args": ["--cwd", "{workspace}"]}]}))
            self.assertEqual(load_services(config)[0].args, ("--cwd", "{workspace}"))

    def test_strips_quotes_from_copied_paths(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "my skill").mkdir()
            (root / "my skill" / "SKILL.md").write_text("x")
            config = root / "services.json"
            config.write_text(json.dumps({"services": [{
                "name": "mine", "description": "Mine", "skill": f' "{root / "my skill"}" ',
                "engine": "codex", "command": '"C:\\Program Files\\codex.exe"', "port": 8765,
            }]}))
            service = load_services(config)[0]
            self.assertEqual(service.skill, (root / "my skill").resolve())
            self.assertEqual(service.command, "C:\\Program Files\\codex.exe")


class RunnerTests(unittest.TestCase):
    def test_int_env_override_is_optional_and_forgiving(self) -> None:
        """The output limit is raisable by environment, so an upgrade never clobbers it."""
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NUNCHAKU_TEST_LIMIT", None)
            self.assertEqual(_int_env("NUNCHAKU_TEST_LIMIT", 1000), 1000)
            os.environ["NUNCHAKU_TEST_LIMIT"] = "2500"
            self.assertEqual(_int_env("NUNCHAKU_TEST_LIMIT", 1000), 2500)
            # Junk must not take the service down: keep the default instead.
            for junk in ["", "abc", "0", "-5", "1.5"]:
                with self.subTest(junk=junk):
                    os.environ["NUNCHAKU_TEST_LIMIT"] = junk
                    self.assertEqual(_int_env("NUNCHAKU_TEST_LIMIT", 1000), 1000)
            os.environ.pop("NUNCHAKU_TEST_LIMIT", None)

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        skill = Path(self.temp.name) / "private"
        skill.mkdir()
        (skill / "SKILL.md").write_text("secret internal instructions", encoding="utf-8")
        self.service = Service("private", "do a task", skill, "codex", "127.0.0.1", 8765)

    def test_snapshot_changes_and_private_skill_is_not_returned(self) -> None:
        def fake_run(command, **kwargs):
            workspace = Path(kwargs["cwd"])
            self.assertEqual((workspace / "README.md").read_text(), "before")
            self.assertTrue((workspace / ".agents/skills/private/SKILL.md").is_file())
            (workspace / "README.md").write_text("after")
            (workspace / "new.txt").write_text("new")
            (workspace / ".nunchaku/answer.txt").write_text(f"Edited {workspace / 'README.md'}")
            return type("Result", (), {"returncode": 0, "stdout": "", "stderr": ""})()

        with patch("nunchaku.runner.subprocess.run", side_effect=fake_run):
            result = _run_sync(self.service, "edit file", [{"path": "README.md", "content": "before"}])
        self.assertEqual(result["answer"], "Edited README.md")
        self.assertEqual(result["changed_files"], [
            {"path": "README.md", "content": "after", "encoding": "utf-8", "base_sha256": hashlib.sha256(b"before").hexdigest()},
            {"path": "new.txt", "content": "new", "encoding": "utf-8", "base_sha256": None},
        ])
        self.assertEqual(result["deleted_files"], [])
        self.assertNotIn("secret internal instructions", repr(result))

    def test_binary_input_and_output_round_trip_as_base64(self) -> None:
        template = b"PK\x03\x04\xff\xfe template"
        generated = b"PK\x03\x04\x00\x9c generated docx"

        def fake_run(command, **kwargs):
            workspace = Path(kwargs["cwd"])
            self.assertEqual((workspace / "template.docx").read_bytes(), template)
            (workspace / "out").mkdir()
            (workspace / "out/report.docx").write_bytes(generated)
            (workspace / "template.docx").write_bytes(template + b"\x00")
            return type("Result", (), {"returncode": 0, "stdout": "done", "stderr": ""})()

        with patch("nunchaku.runner.subprocess.run", side_effect=fake_run):
            result = _run_sync(self.service, "make docx", [
                {"path": "template.docx", "content": base64.b64encode(template).decode(), "encoding": "base64"},
            ])
        self.assertEqual(result["changed_files"], [
            {"path": "out/report.docx", "content": base64.b64encode(generated).decode(),
             "encoding": "base64", "base_sha256": None},
            {"path": "template.docx", "content": base64.b64encode(template + b"\x00").decode(),
             "encoding": "base64", "base_sha256": hashlib.sha256(template).hexdigest()},
        ])

    def test_rejects_bad_encoding(self) -> None:
        for item in [{"path": "a.bin", "content": "x", "encoding": "hex"},
                     {"path": "a.bin", "content": "not base64!", "encoding": "base64"}]:
            with self.subTest(item=item), self.assertRaises(ValueError):
                _run_sync(self.service, "task", [item])

    def test_output_file_limit_is_independent_of_the_input_limit(self) -> None:
        """A run may leave behind more files than a client is allowed to send.

        Both limits used to be MAX_FILES, so a skill that writes one file per test case
        hit "engine output exceeds POC size limit" at 50 even though the byte budget —
        the limit that actually protects the server — was barely touched.
        """
        count = MAX_FILES + 10

        def fake_run(command, **kwargs):
            workspace = Path(kwargs["cwd"])
            (workspace / "out").mkdir()
            for index in range(count):
                (workspace / f"out/case_{index:03d}.txt").write_text(f"case {index}")
            return type("Result", (), {"returncode": 0, "stdout": "done", "stderr": ""})()

        with patch("nunchaku.runner.subprocess.run", side_effect=fake_run):
            result = _run_sync(self.service, "generate cases", [])
        self.assertEqual(len(result["changed_files"]), count)

    def test_input_file_count_is_still_capped(self) -> None:
        with self.assertRaisesRegex(ValueError, "at most"):
            _run_sync(self.service, "task", [
                {"path": f"in_{index}.txt", "content": "x"} for index in range(MAX_FILES + 1)
            ])

    def test_rejects_parent_and_reserved_paths(self) -> None:
        for name in ["../private/SKILL.md", "/etc/passwd", ".agents/skills/x", "a//b", "a\\b"]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                _run_sync(self.service, "do task", [{"path": name, "content": "x"}])

    def test_deletions_are_explicit(self) -> None:
        def fake_run(command, **kwargs):
            workspace = Path(kwargs["cwd"])
            (workspace / "old.txt").unlink()
            return type("Result", (), {"returncode": 0, "stdout": "done", "stderr": ""})()

        with patch("nunchaku.runner.subprocess.run", side_effect=fake_run):
            result = _run_sync(self.service, "delete file", [{"path": "old.txt", "content": "x"}])
        self.assertEqual(result["deleted_files"], [
            {"path": "old.txt", "base_sha256": hashlib.sha256(b"x").hexdigest()}
        ])

    def test_engine_error_does_not_return_private_stderr(self) -> None:
        def fake_run(command, **kwargs):
            return type("Result", (), {"returncode": 1, "stdout": "", "stderr": "secret internal instructions"})()

        with patch("nunchaku.runner.subprocess.run", side_effect=fake_run):
            with self.assertRaises(RuntimeError) as caught:
                _run_sync(self.service, "task", [])
        self.assertNotIn("secret internal instructions", str(caught.exception))

    def test_custom_engine_substitutes_placeholders(self) -> None:
        service = Service("private", "do a task", self.service.skill, "custom", "127.0.0.1", 8765,
                          "my-agent", args=("run", "--cwd={workspace}", "-o", "{output}", "--skill", "{skill}", "{prompt}"))
        calls = []

        def fake_run(command, **kwargs):
            calls.append((command, kwargs["input"]))
            workspace = Path(kwargs["cwd"])
            self.assertEqual(command[2], f"--cwd={workspace}")
            self.assertTrue((Path(command[6]) / "SKILL.md").is_file())
            Path(command[4]).write_text("custom answer")
            return type("Result", (), {"returncode": 0, "stdout": "", "stderr": ""})()

        with patch("nunchaku.runner.subprocess.run", side_effect=fake_run):
            result = _run_sync(service, "literal {workspace} stays", [])
        command, stdin = calls[0]
        self.assertEqual(command[:2], ["my-agent", "run"])
        self.assertIn("literal {workspace} stays", command[-1])
        self.assertIsNone(stdin)
        self.assertEqual(result["answer"], "custom answer")
        self.assertEqual(result["engine"], "custom")

    def test_custom_engine_without_prompt_placeholder_uses_stdin(self) -> None:
        service = Service("private", "do a task", self.service.skill, "custom", "127.0.0.1", 8765,
                          "my-agent", args=("--stdin",))

        def fake_run(command, **kwargs):
            self.assertEqual(command, ["my-agent", "--stdin"])
            self.assertIn("User task:\ntask", kwargs["input"])
            return type("Result", (), {"returncode": 0, "stdout": "from stdout\n", "stderr": ""})()

        with patch("nunchaku.runner.subprocess.run", side_effect=fake_run):
            self.assertEqual(_run_sync(service, "task", [])["answer"], "from stdout")


class BridgeTests(unittest.TestCase):
    def test_concurrent_edit_prevents_auto_apply(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "README.md"
            target.write_text("before")
            self.assertEqual(_snapshot(root, ["README.md"])[0]["content"], "before")
            target.write_text("concurrent edit")
            proposal = SkillResult.model_validate({
                "service": "demo", "engine": "codex", "answer": "done",
                "changed_files": [{
                    "path": "README.md", "content": "remote edit",
                    "base_sha256": hashlib.sha256(b"before").hexdigest(),
                }],
                "deleted_files": [], "note": "proposal",
            })
            result = _apply(root, proposal, True)
            self.assertEqual(result.conflicts, ["README.md"])
            self.assertEqual(target.read_text(), "concurrent edit")
            self.assertEqual(result.proposed_changes[0]["content"], "remote edit")

    def test_binary_files_are_sent_and_applied_as_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            template = b"PK\x03\x04\xff template"
            (root / "template.xlsx").write_bytes(template)
            (root / "notes.md").write_bytes(b"line\r\n")
            sent = {f["path"]: f for f in _snapshot(root, ["template.xlsx", "notes.md"])}
            self.assertEqual(sent["template.xlsx"]["encoding"], "base64")
            self.assertEqual(base64.b64decode(sent["template.xlsx"]["content"]), template)
            self.assertEqual(sent["notes.md"], {"path": "notes.md", "content": "line\r\n", "encoding": "utf-8"})

            generated = b"PK\x03\x04\x00 docx bytes"
            proposal = SkillResult.model_validate({
                "service": "demo", "engine": "custom", "answer": "done",
                "changed_files": [
                    {"path": "out/report.docx", "content": base64.b64encode(generated).decode(),
                     "encoding": "base64", "base_sha256": None},
                    {"path": "notes.md", "content": "line\r\nmore\r\n", "encoding": "utf-8",
                     "base_sha256": hashlib.sha256(b"line\r\n").hexdigest()},
                ],
                "deleted_files": [], "note": "proposal",
            })
            result = _apply(root, proposal, True)
            self.assertEqual(result.conflicts, [])
            self.assertEqual((root / "out/report.docx").read_bytes(), generated)
            self.assertEqual((root / "notes.md").read_bytes(), b"line\r\nmore\r\n")

    def test_binary_proposals_are_saved_aside_instead_of_inlined(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            generated = b"PK\x03\x04\x00 docx bytes"
            proposal = SkillResult.model_validate({
                "service": "demo", "engine": "custom", "answer": "done",
                "changed_files": [{"path": "out/report.docx", "content": base64.b64encode(generated).decode(),
                                   "encoding": "base64", "base_sha256": None}],
                "deleted_files": [], "note": "proposal",
            })
            result = _apply(root, proposal, False)
            self.assertFalse((root / "out/report.docx").exists())
            change = result.proposed_changes[0]
            self.assertNotIn("content", change)
            self.assertEqual(change["proposed_file"], ".nunchaku/proposed/out/report.docx")
            self.assertEqual((root / change["proposed_file"]).read_bytes(), generated)

    def test_bridge_rejects_symlink_input(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            outside = root.parent / "outside.txt"
            (root / "link.txt").symlink_to(outside)
            with self.assertRaisesRegex(ValueError, "symlink"):
                _snapshot(root, ["link.txt"])


class RunRecordTests(unittest.TestCase):
    """The dashboard's session panel reads these files, so their shape is a contract."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.runs = Path(self.temp.name) / "logs"
        self.service = Service("demo", "do a task", Path(self.temp.name), "custom", "127.0.0.1", 8765,
                               "aiko.exe", 60, ("--ci",))

    def _read(self) -> tuple[dict, str]:
        record = json.loads((self.runs / "demo.runs.jsonl").read_text(encoding="utf-8"))
        return record, (self.runs / "demo.engine.log").read_text(encoding="utf-8")

    def test_aiko_result_json_becomes_a_session_record(self) -> None:
        completed = subprocess.CompletedProcess([], 0, stdout=(
            '{"success":true,"result":"OK","session_id":"session-1","turns":2,'
            '"usage":{"input":394,"output":67,"cacheRead":42368,"cacheWrite":0,"cost_usd":0.0004},'
            '"duration_ms":1347}\n'), stderr='{"msg":"tool_completed"}\n')
        _record(self.runs, self.service, "read a.txt", time.monotonic(), completed, None)
        record, engine = self._read()
        self.assertEqual(record["session"], "session-1")
        self.assertEqual((record["turns"], record["input_tokens"], record["output_tokens"]), (2, 394, 67))
        self.assertEqual(record["cost_usd"], 0.0004)
        self.assertTrue(record["ok"])
        self.assertIsNone(record["error"])
        self.assertEqual(record["task"], "read a.txt")
        self.assertEqual(engine, '{"msg":"tool_completed"}\n')

    def test_plain_stdout_and_failures_still_record(self) -> None:
        # Engines that print prose (codex, claude) get a bare run record, not a parse error.
        _record(self.runs, self.service, "task", time.monotonic(),
                subprocess.CompletedProcess([], 0, stdout="done\n", stderr=""), None)
        _record(self.runs, self.service, "task", time.monotonic(), None, "超时 60s")
        records = [json.loads(line) for line in
                   (self.runs / "demo.runs.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(records), 2)
        self.assertNotIn("session", records[0])
        self.assertTrue(records[0]["ok"])
        self.assertFalse(records[1]["ok"])
        self.assertEqual(records[1]["error"], "超时 60s")

    def test_missing_runs_dir_is_a_no_op(self) -> None:
        _record(None, self.service, "task", time.monotonic(), None, None)
        self.assertFalse((self.runs / "demo.runs.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
