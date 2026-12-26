import json
import os
import subprocess
import sys
import tempfile
import unittest
from io import BytesIO, StringIO
from unittest.mock import patch
from urllib.error import HTTPError
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import agk2llm

class Agk2LlmTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="agk2llm-")
        self.env = patch.dict(os.environ, AGK2K12_CONFIG=str(Path(self.tmp.name) / "config.json"),
                              AGK2K12_API_KEY="", AGK2LLM_BASE_URL="")
        self.env.start()
        self.addCleanup(self.env.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def test_defaults_and_supported_models(self):
        self.assertEqual(agk2llm.effective_model(), "gpt-6.3-astra")
        self.assertEqual(agk2llm.SUPPORTED_MODELS, ("gpt-6.3-astra", "gpt-6.2-sol"))
        self.assertTrue(agk2llm.get_base_url().endswith("/v1"))

    def test_configure_and_model(self):
        code = agk2llm.main(["configure", "--api-key", "local-test-key", "--model", "gpt-6.2-sol"])
        self.assertEqual(code, 0)
        self.assertEqual(agk2llm.effective_model(), "gpt-6.2-sol")
        self.assertEqual(agk2llm.api_key(False), "local-test-key")

    def test_responses_payload_has_input_not_messages(self):
        args = type("Args", (), {"prompt": "分析", "prompt_file": None, "stdin": False,
                                  "system": None, "image": [], "image_url": [], "model": None,
                                  "json": True, "max_output_tokens": 500, "command": "analyze"})
        payload = agk2llm.make_payload(args)
        self.assertEqual(payload["model"], "gpt-6.3-astra")
        self.assertIn("input", payload)
        self.assertNotIn("messages", payload)
        self.assertEqual(payload["text"]["format"]["type"], "json_object")
        self.assertNotIn("instructions", payload)

    def test_dry_run_does_not_require_api_key_or_call_network(self):
        env = dict(os.environ)
        env["AGK2K12_CONFIG"] = str(Path(self.tmp.name) / "no-config.json")
        result = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts" / "agk2llm.py"),
                                 "plan", "--prompt", "做一张图", "--dry-run"],
                                cwd=ROOT.parent, capture_output=True, encoding="utf8", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["url"], "https://llm.aigokey.com/v1/responses")
        self.assertNotIn("Authorization", data["body"])

    def test_review_accepts_text_or_one_image(self):
        for refs in ([], ["--image-url", "https://example.com/a.png"]):
            args = agk2llm.parser().parse_args(["review", "--prompt", "检查", *refs])
            payload = agk2llm.make_payload(args)
            self.assertNotIn("instructions", payload)
            self.assertEqual(len(payload["input"][0]["content"]), 2 if refs else 1)

    def test_user_system_is_used_without_an_appended_preset(self):
        for command in ("ask", "plan", "analyze", "review"):
            args = agk2llm.parser().parse_args([command, "--system", "只写对白", "--prompt", "场景甲"])
            self.assertEqual(agk2llm.make_payload(args)["instructions"], "只写对白")

    def test_model_set_uses_shared_llm_field(self):
        self.assertEqual(agk2llm.main(["model", "set", "gpt-6.2-sol"]), 0)
        self.assertEqual(agk2llm.load_config(), {"llm_model": "gpt-6.2-sol"})
        self.assertEqual(agk2llm.effective_model(), "gpt-6.2-sol")

    def test_extract_responses_output_text_and_nested_content(self):
        self.assertEqual(agk2llm.response_text({"output_text": "ok"}), "ok")
        nested = {"output": [{"type": "message", "content": [{"type": "output_text", "text": "nested"}]}]}
        self.assertEqual(agk2llm.response_text(nested), "nested")
        with self.assertRaises(agk2llm.ClientError):
            agk2llm.response_text({"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}})

    def test_rejects_chat_completions_base_url(self):
        os.environ["AGK2LLM_BASE_URL"] = "https://example.com/v1/chat/completions"
        with self.assertRaises(agk2llm.ClientError):
            agk2llm.get_base_url()
        os.environ.pop("AGK2LLM_BASE_URL")

    @patch("time.sleep")
    @patch("agk2llm.urlopen")
    def test_stops_at_first_success(self, urlopen, sleep):
        os.environ["AGK2K12_API_KEY"] = "test-key"
        for model in agk2llm.SUPPORTED_MODELS:
            for failures in range(5):
                with self.subTest(model=model, failures=failures):
                    urlopen.reset_mock()
                    sleep.reset_mock()
                    urlopen.side_effect = [
                        *[TimeoutError("timeout") for _ in range(failures)],
                        BytesIO(b'{"output_text":"OK","id":"resp_test"}'),
                    ]
                    payload = {"model": model, "input": "test"}
                    with patch("sys.stderr", new_callable=StringIO):
                        result = agk2llm.call_responses(payload, 12)
                    self.assertEqual(result["text"], "OK")
                    self.assertEqual(result["response_id"], "resp_test")
                    self.assertEqual(urlopen.call_count, failures + 1)
                    sleep.assert_not_called()
                    for request in urlopen.call_args_list:
                        self.assertEqual(json.loads(request.args[0].data), payload)
                        self.assertEqual(request.kwargs["timeout"], 12)

    @patch("time.sleep")
    @patch("agk2llm.urlopen")
    def test_cli_fails_after_five_attempts_and_reports_final_error(self, urlopen, sleep):
        os.environ["AGK2K12_API_KEY"] = "test-key"
        urlopen.side_effect = [
            HTTPError("https://example.com", 429, "Busy", {}, BytesIO(b"busy")),
            BytesIO(b"invalid json"),
            BytesIO(b'{"status":"incomplete"}'),
            BytesIO(b'{"output":[{"content":[{"type":"output_text","text":" "}]}]}'),
            BytesIO(b'{"error":{"message":"last error"},"output_text":"partial"}'),
        ]
        with patch("sys.stderr", new_callable=StringIO) as stderr:
            code = agk2llm.main(["ask", "--prompt", "test"])
        self.assertEqual(code, 1)
        self.assertEqual(urlopen.call_count, 5)
        sleep.assert_not_called()
        self.assertEqual(stderr.getvalue().count("立即重试"), 4)
        self.assertIn("连续 5 次失败", stderr.getvalue())
        self.assertIn("last error", stderr.getvalue())

if __name__ == "__main__":
    unittest.main()
