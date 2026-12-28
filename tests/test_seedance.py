"""Offline contract tests for the Ark task API."""
import json
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import agk2video as video


BASE = "https://llm.aigokey.com/api/v3/contents/generations/tasks"
MODELS = ("doubao-seedance-2-0-fast", "doubao-seedance-2-0", "doubao-seedance-2-0-mini",
          "doubao-seedance-2-5-flash", "doubao-seedance-2-5")
URL = "https://example.invalid/video.mp4?signature=fixture"


class SeedanceTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.object(video, "api_key", return_value="offline-key"))
        self.active = stack.enter_context(patch.object(video, "effective_model", return_value="muse-video"))
        self.http = stack.enter_context(patch.object(video, "urlopen"))

    def respond(self, *responses):
        self.http.reset_mock()
        self.http.side_effect = [BytesIO(r if isinstance(r, bytes) else json.dumps(r).encode()) for r in responses]

    def invoke(self, *argv, expected=0):
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = video.main(argv)
        self.assertEqual(code, expected, stderr.getvalue())
        return json.loads(stdout.getvalue()) if stdout.getvalue() else stderr.getvalue()

    def preview(self, model, *args):
        result = self.invoke("create", "--model", model, "--dry-run", *args)
        self.http.assert_not_called()
        self.assertEqual(result["url"], BASE)
        return result["body"]

    def test_all_five_models_submit_poll_and_download_without_gateway_key(self):
        for model in MODELS:
            with self.subTest(model=model):
                dest = self.directory / f"{model}.mp4"
                self.respond({"id": "job-1"}, {"status": "queued"}, {"status": "running"},
                             {"status": "succeeded", "content": {"video_url": URL, "last_frame_url": "frame"},
                              "usage": {"completion_tokens": 50}}, b"video")
                result = self.invoke("create", "--model", model, "--prompt", "纸鹤飞过海面", "--duration", "6",
                                     "--resolution", "720P", "--ratio", "16:9", "--no-watermark",
                                     "--return-last-frame", "--poll-interval", "0", "--download", str(dest))
                requests = [c.args[0] for c in self.http.call_args_list]
                self.assertEqual([(r.get_method(), r.full_url) for r in requests],
                                 [("POST", BASE)] + [("GET", BASE + "/job-1")] * 3 + [("GET", URL)])
                for req in requests[:-1]:
                    self.assertEqual(req.get_header("Authorization"), "Bearer offline-key")
                    self.assertEqual(req.get_header("Content-type"), "application/json")
                self.assertFalse(requests[-1].has_header("Authorization"))
                self.assertEqual(json.loads(requests[0].data), {
                    "model": model, "content": [{"type": "text", "text": "纸鹤飞过海面"}],
                    "duration": 6, "resolution": "720p", "ratio": "16:9",
                    "watermark": False, "return_last_frame": True,
                })
                self.assertEqual(dest.read_bytes(), b"video")
                self.assertEqual(result["content"]["last_frame_url"], "frame")
                self.assertEqual(result["usage"]["completion_tokens"], 50)

    def test_native_body_and_cli_options(self):
        body = {"model": MODELS[-1], "content": [
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}, "role": "reference_image"},
            {"type": "text", "text": "参考图像的构图"},
            {"type": "video_url", "video_url": {"url": "asset://v"}, "role": "reference_video"},
            {"type": "audio_url", "audio_url": {"url": "asset://a"}, "role": "reference_audio"},
        ], "omni_reference_task_type": "reference", "duration": 30, "output_format": "mov"}
        path = self.directory / "body.json"
        path.write_text(json.dumps(body), encoding="utf-8")
        result = self.preview(MODELS[-1], "--body-file", str(path), "--service-tier", "flex",
                              "--execution-expires-after", "3600", "--safety-identifier", "test")
        self.assertEqual(result, dict(body, service_tier="flex", execution_expires_after=3600,
                                      safety_identifier="test"))

    def test_roles_search_and_draft(self):
        body = self.preview(MODELS[1], "--image-url", "asset://i", "--video-url", "asset://v",
                            "--audio-url", "data:audio/wav;base64,YQ==", "--web-search", "--priority", "9")
        self.assertEqual([p["role"] for p in body["content"]],
                         ["reference_image", "reference_video", "reference_audio"])
        self.assertEqual(body["tools"], [{"type": "web_search"}])
        self.assertEqual(body["priority"], 9)
        self.assertNotIn("web_search", body)
        draft = self.preview(MODELS[-1], "--first-frame", "asset://a", "--last-frame", "asset://b", "--draft")
        self.assertEqual([p["role"] for p in draft["content"]], ["first_frame", "last_frame"])
        self.assertEqual((draft["ratio"], draft["resolution"]), ("adaptive", "480p"))
        final = self.preview(MODELS[-1], "--draft-task-id", "cgt-test", "--resolution", "4K")
        self.assertEqual(final["content"], [{"type": "draft_task", "draft_task": {"id": "cgt-test"}}])
        self.assertEqual(final["resolution"], "4k")
        edit = self.preview(MODELS[-2], "--reference-task-type", "edit", "--video-url", URL)
        self.assertEqual((edit["ratio"], edit["duration"]), ("adaptive", -1))
        self.assertEqual(self.preview(MODELS[-2], "--audio-url", "asset://a")["content"][0]["type"], "audio_url")

    def test_reject_invalid_combinations_before_http(self):
        cases = [
            (0, "--resolution", "1080p"), (1, "--duration", "16"), (1, "--audio-url", "asset://a"),
            (1, "--priority", "10"), (1, "--service-tier", "flex"), (2, "--last-frame", "asset://b"),
            (2, "--first-frame", "asset://a", "--reference-image", "asset://b"),
            (3, "--draft"), (3, "--output-format", "mov"), (3, "--resolution", "4k"),
            (3, "--images-json", json.dumps(["asset://i"] * 11)),
            (3, "--videos-json", json.dumps(["asset://v"] * 6)),
            (3, "--audios-json", json.dumps(["asset://a"] * 6)),
            (4, "--web-search"), (4, "--priority", "0"), (4, "--draft-task-id", "cgt-x"),
            (4, "--first-frame", "asset://a", "--ratio", "9:16"), (4, "--video-url", "data:video/mp4;base64,YQ=="),
            (4, "--reference-video", URL, "--reference-task-type", "edit", "--duration", "6"),
        ]
        for index, *args in cases:
            with self.subTest(args=args):
                self.invoke("create", "--model", MODELS[index], "--prompt", "test", *args, expected=1)
        for content in ([], [{"type": "text", "text": ""}], [{"type": "video_url", "video_url": {"url": URL}}],
                        [{"type": "image_url", "image_url": {"url": URL}}] * 2):
            self.invoke("create", "--model", MODELS[1], "--extra-json", json.dumps({"content": content}), expected=1)
        self.http.assert_not_called()

    def test_lookup_by_id_model_or_configuration_and_delete(self):
        self.respond({"status": "running"}, {"status": "queued"}, {"status": "succeeded"},
                     {"status": "running"}, {})
        self.invoke("get", "cgt-1")
        self.invoke("get", "custom-id", "--model", MODELS[-1])
        self.invoke("wait", "cgt-2")
        self.active.return_value = MODELS[0]
        report = self.invoke("doctor", "--check", "--task-id", "opaque-id")
        self.assertEqual(report["video_endpoint"], BASE)
        self.assertEqual(self.invoke("delete", "cgt-3"), {})
        reqs = [c.args[0] for c in self.http.call_args_list]
        self.assertEqual([req.full_url for req in reqs],
                         [BASE + "/" + i for i in ("cgt-1", "custom-id", "cgt-2", "opaque-id", "cgt-3")])
        self.assertEqual(reqs[-1].get_method(), "DELETE")
        self.assertIsNone(reqs[-1].data)
        self.assertEqual(reqs[-1].get_header("Content-type"), "application/json")

    def test_no_legacy_fallback_or_resubmission(self):
        dest = self.directory / "missing.mp4"
        for status in ("failed", "expired", "cancelled"):
            failure = {"status": status, "error": {"code": "InvalidParameter", "message": "failed"}}
            self.respond(failure)
            self.assertEqual(self.invoke("wait", "cgt-x", "--download", str(dest), expected=1), failure)
            self.http.assert_called_once()
        self.respond({"status": "succeeded", "data": [{"url": URL}]})
        self.assertIn("content.video_url", self.invoke("get", "cgt-x", "--download", str(dest), expected=1))
        self.http.assert_called_once()
        self.assertFalse(dest.exists())
        self.respond({"task_id": "wrong"})
        self.assertIn("缺少 id", self.invoke("create", "--model", MODELS[1], "--prompt", "x", expected=1))
        self.http.assert_called_once()
        self.respond({"id": "job"}, {"status": "running"})
        self.invoke("create", "--model", MODELS[-1], "--prompt", "x", "--wait", "--wait-timeout", "0", expected=1)
        self.assertEqual(self.http.call_count, 2)

    def test_other_models_retain_v1_route(self):
        for model in set(video.SUPPORTED_MODELS) - set(MODELS):
            self.assertEqual(video.video_endpoint(model), "/v1/videos")
        self.respond({"status": "completed"}, b"legacy")
        self.invoke("get", "vid-1", "--model", "muse-video", "--download", str(self.directory / "old.mp4"))
        self.assertTrue(self.http.call_args.args[0].full_url.endswith("/v1/videos/vid-1/content"))


if __name__ == "__main__":
    unittest.main()
