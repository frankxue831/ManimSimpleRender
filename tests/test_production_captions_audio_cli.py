"""Unit tests for the thin scene_production.captions and scene_production.audio CLIs."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scene_production import audio, captions


class CaptionsCLITests(unittest.TestCase):
    def test_bind_verify_and_verify_revision_delegate_and_emit_json(self):
        with patch.object(
            captions,
            "bind",
            return_value={"status": "success", "manifest_path": "/tmp/captions-1/manifest.json"},
        ) as mock_bind:
            out = io.StringIO()
            with redirect_stdout(out):
                code = captions.main(
                    [
                        "bind",
                        "--from-run",
                        "/abs/run/result.json",
                        "--events",
                        "/abs/events.json",
                        "--output-dir",
                        "/abs/out",
                        "--tool-timeout",
                        "45",
                    ]
                )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["status"], "success")
        mock_bind.assert_called_once_with(
            "/abs/run/result.json", "/abs/events.json", "/abs/out", tool_timeout=45.0
        )

        with patch.object(
            captions, "verify_sidecar", return_value={"status": "success", "fps": 30}
        ) as mock_verify:
            out = io.StringIO()
            with redirect_stdout(out):
                code = captions.main(["verify", "--manifest", "/abs/captions/manifest.json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["fps"], 30)
        mock_verify.assert_called_once_with("/abs/captions/manifest.json")

        with patch.object(
            captions,
            "verify_text_revision",
            return_value={"status": "success", "changed_event_pointer": "/events/0/text"},
        ) as mock_rev:
            out = io.StringIO()
            with redirect_stdout(out):
                code = captions.main(
                    [
                        "verify-revision",
                        "--before",
                        "/abs/before/manifest.json",
                        "--after",
                        "/abs/after/manifest.json",
                    ]
                )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["changed_event_pointer"], "/events/0/text")
        mock_rev.assert_called_once_with("/abs/before/manifest.json", "/abs/after/manifest.json")

    def test_validation_error_exits_2_with_stderr_message(self):
        err = io.StringIO()
        with patch.object(captions, "verify_sidecar", side_effect=ValueError("bad manifest")):
            with redirect_stderr(err):
                with self.assertRaises(SystemExit) as ctx:
                    captions.main(["verify", "--manifest", "/abs/bad.json"])
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("captions failed: bad manifest", err.getvalue())

    def test_non_ascii_cue_text_emits_ascii_safe_json_under_cp1252_stdout(self):
        cjk_payload = {
            "status": "success",
            "cues": [{"id": "c1", "text": "你好世界 — 字幕测试"}],
            "manifest_path": "/tmp/captions-cjk/manifest.json",
        }
        raw = io.BytesIO()
        cp1252_out = io.TextIOWrapper(raw, encoding="cp1252", errors="strict")
        with patch.object(captions, "bind", return_value=cjk_payload):
            with redirect_stdout(cp1252_out):
                code = captions.main(
                    [
                        "bind",
                        "--from-run",
                        "/abs/run/result.json",
                        "--events",
                        "/abs/events.json",
                        "--output-dir",
                        "/abs/out",
                    ]
                )
        cp1252_out.flush()
        self.assertEqual(code, 0)
        text = raw.getvalue().decode("ascii")
        self.assertEqual(json.loads(text)["cues"][0]["text"], "你好世界 — 字幕测试")


class AudioCLITests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def test_bind_verify_and_preview_delegate_and_emit_json(self):
        cues_file = self.root / "cues.json"
        cues_file.write_text(
            json.dumps({"c1": "/abs/c1.wav", "c2": "/abs/c2.wav"}), encoding="utf-8"
        )
        with patch.object(
            audio,
            "bind_audio",
            return_value={"status": "checked_requires_listening", "manifest_path": "/abs/m.json"},
        ) as mock_bind:
            out = io.StringIO()
            with redirect_stdout(out):
                code = audio.main(
                    [
                        "bind",
                        "--captions",
                        "/abs/captions/manifest.json",
                        "--cues",
                        str(cues_file),
                        "--output-dir",
                        "/abs/audio-bind",
                        "--tool-timeout",
                        "60",
                    ]
                )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["status"], "checked_requires_listening")
        mock_bind.assert_called_once_with(
            "/abs/captions/manifest.json",
            {"c1": "/abs/c1.wav", "c2": "/abs/c2.wav"},
            "/abs/audio-bind",
            tool_timeout=60.0,
        )

        with patch.object(
            audio, "verify_audio", return_value={"status": "checked_requires_listening"}
        ) as mock_verify:
            out = io.StringIO()
            with redirect_stdout(out):
                code = audio.main(["verify", "--manifest", "/abs/audio-bind/manifest.json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["status"], "checked_requires_listening")
        mock_verify.assert_called_once_with("/abs/audio-bind/manifest.json")

        with patch.object(
            audio,
            "preview_audio",
            return_value={"status": "preview_created_requires_review"},
        ) as mock_preview:
            out = io.StringIO()
            with redirect_stdout(out):
                code = audio.main(
                    [
                        "preview",
                        "--manifest",
                        "/abs/audio-bind/manifest.json",
                        "--output-dir",
                        "/abs/audio-preview",
                        "--tool-timeout",
                        "90",
                    ]
                )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["status"], "preview_created_requires_review")
        mock_preview.assert_called_once_with(
            "/abs/audio-bind/manifest.json", "/abs/audio-preview", tool_timeout=90.0
        )

    def test_bind_rejects_duplicate_cue_keys_or_non_mapping_cues_with_exit_2(self):
        dup = self.root / "dup.json"
        dup.write_text('{"c1": "/a.wav", "c1": "/b.wav"}', encoding="utf-8")
        err = io.StringIO()
        with redirect_stderr(err):
            with self.assertRaises(SystemExit) as ctx:
                audio.main(
                    [
                        "bind",
                        "--captions",
                        "/abs/captions/manifest.json",
                        "--cues",
                        str(dup),
                        "--output-dir",
                        "/abs/out",
                    ]
                )
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("duplicate JSON key", err.getvalue())

        bad_list = self.root / "list.json"
        bad_list.write_text('["/a.wav"]', encoding="utf-8")
        err = io.StringIO()
        with redirect_stderr(err):
            with self.assertRaises(SystemExit) as ctx:
                audio.main(
                    [
                        "bind",
                        "--captions",
                        "/abs/captions/manifest.json",
                        "--cues",
                        str(bad_list),
                        "--output-dir",
                        "/abs/out",
                    ]
                )
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("cues mapping JSON", err.getvalue())

    def test_audio_cli_non_ascii_output_emits_ascii_safe_json_under_cp1252_stdout(self):
        cues_file = self.root / "cues-cjk.json"
        cues_file.write_text(json.dumps({"c1": "/abs/c1.wav"}), encoding="utf-8")
        cjk_payload = {
            "status": "checked_requires_listening",
            "cues": [{"id": "c1", "text": "你好世界 — 配音"}],
            "manifest_path": "/abs/audio/manifest.json",
        }
        raw = io.BytesIO()
        cp1252_out = io.TextIOWrapper(raw, encoding="cp1252", errors="strict")
        with patch.object(audio, "bind_audio", return_value=cjk_payload):
            with redirect_stdout(cp1252_out):
                code = audio.main(
                    [
                        "bind",
                        "--captions",
                        "/abs/captions/manifest.json",
                        "--cues",
                        str(cues_file),
                        "--output-dir",
                        "/abs/audio-out",
                    ]
                )
        cp1252_out.flush()
        self.assertEqual(code, 0)
        text = raw.getvalue().decode("ascii")
        self.assertEqual(json.loads(text)["cues"][0]["text"], "你好世界 — 配音")


if __name__ == "__main__":
    unittest.main()
