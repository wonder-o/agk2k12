"""Offline tests: exercise clients and file handoffs with simulated HTTP responses."""
import base64
import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout, redirect_stderr
from io import StringIO
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import agk2k12
import agk2img
import agk2llm
import agk2video


PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
IMAGE_URL = "https://example.invalid/uploads/ai.png?temporary=1"
VIDEO_URL = "https://example.invalid/output.mp4"


class PipelineTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="创作 test ")))
        self.out = self.tmp / "新目录"
        self.brief = "水面飞起的纸鹤\n追到云层上方"
        self.plan = {"image_prompt": "纸鹤，清晨", "video_prompt": "跟随纸鹤冲进云层"}
        stack.enter_context(patch.dict(os.environ, AGK2K12_CONFIG=str(self.tmp / "config.json"),
                                       AGK2K12_API_KEY="offline-fixture", AGK2LLM_BASE_URL=""))
        stack.enter_context(patch("socket.getaddrinfo", side_effect=AssertionError("unexpected network")))
        stack.enter_context(patch.object(agk2img, "state_dir", return_value=self.tmp / "state"))

        def stub(module, name, response):
            return stack.enter_context(patch.object(module, name, return_value=response))

        self.llm = stub(agk2llm, "call_responses", {"text": json.dumps(self.plan)})
        self.generate = stub(agk2img, "request_json", {"task_id": "img1"})
        self.edit = stub(agk2img, "request_multipart", {"task_id": "img1"})
        self.poll = stub(agk2img, "request_get_json", {"task_id": "img1", "status": "completed",
                                                       "result": {"data": [{"b64_json": PNG}]}})
        self.upload = stub(agk2video, "multipart_request", {"data": [{"url": IMAGE_URL}]})
        self.video = stub(agk2video, "request", None)
        self.video.side_effect = [{"task_id": "vid1", "status": "queued"},
                                  {"status": "completed", "data": [{"url": VIDEO_URL}]}]
        self.download = stub(agk2video, "request_bytes", b"offline video fixture")

    def invoke(self, *args, expected=0):
        stdout, stderr = StringIO(), StringIO()
        if "--prompt-file" not in args:
            args = ("--prompt", self.brief, *args)
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = agk2k12.main(["run", "--out-dir", str(self.out), *args])
        self.assertEqual(status, expected, stderr.getvalue())
        return json.loads(stdout.getvalue()) if not expected else stderr.getvalue()

    def assert_no_remote(self):
        for mock in (self.llm, self.generate, self.edit, self.poll, self.upload, self.video, self.download):
            mock.assert_not_called()

    def test_previews_are_local_and_preserve_original_and_model_options(self):
        photo = self.tmp / "源图.png"
        photo.write_bytes(base64.b64decode(PNG))
        result = self.invoke("--dry-run", "--image", str(photo), "--duration", "8", "--ratio", "9:16",
                             "--video-prompt", "快速环绕两周，急转身", "--image-model", "gpt-image-2.6-sunburst")
        self.assert_no_remote()
        self.assertFalse(self.out.exists())
        self.assertNotIn(PNG, json.dumps(result))
        self.assertNotIn("offline-fixture", json.dumps(result))
        self.assertEqual(result["image"]["model"], "gpt-image-2.6-sunburst")
        self.assertEqual(result["image"]["images"], [str(photo)])
        parts = result["llm"]["input"][0]["content"]
        self.assertEqual(parts[0]["text"], self.brief)
        self.assertIn("9:16", parts[-1]["text"])
        self.assertEqual(result["video"]["prompt"], "快速环绕两周，急转身")
        self.assertEqual(result["video"]["seconds"], "8")
        self.assertEqual(result["video"]["aspect_ratio"], "9:16")

    def test_text_async_image_upload_create_and_download(self):
        result = self.invoke("--duration", "8", "--camera-motion", "orbit")
        self.llm.assert_called_once()
        self.generate.assert_called_once()
        self.edit.assert_not_called()
        self.assertEqual(self.generate.call_args.args[2]["prompt"], self.plan["image_prompt"])
        self.assertEqual(Path(result["image"]).read_bytes(), base64.b64decode(PNG))
        self.upload.assert_called_once_with("image", result["image"])
        post, get = self.video.call_args_list
        self.assertEqual(post.args, ("POST", "/v1/videos"))
        self.assertEqual(post.kwargs["payload"], {"first_frame": IMAGE_URL, "model": "muse-video",
                         "seconds": "8", "camera_motion": "orbit", "prompt": self.plan["video_prompt"]})
        self.assertEqual(get.args, ("GET", "/v1/videos/vid1"))
        self.assertEqual(self.download.call_args.args[0], VIDEO_URL)
        self.assertEqual(Path(result["video"]).read_bytes(), b"offline video fixture")
        saved = json.loads(Path(result["plan"]).read_text(encoding="utf-8"))
        self.assertEqual(saved["prompt"], self.brief)
        self.assertEqual(saved["video_prompt"], self.plan["video_prompt"])
        for path in self.out.glob("*.json"):
            content = path.read_text(encoding="utf-8")
            self.assertNotIn(IMAGE_URL, content)
            self.assertNotIn("offline-fixture", content)
        self.invoke(expected=1)
        self.llm.assert_called_once()
        self.generate.assert_called_once()

    def test_edit_reference_order_final_prompts_and_reference_role(self):
        self.video.side_effect = [{"id": "ark-job"},
                                  {"status": "succeeded", "content": {"video_url": VIDEO_URL}}]
        files = [self.tmp / "二.png", self.tmp / "一.png"]
        for i, path in enumerate(files):
            path.write_bytes(base64.b64decode(PNG) + bytes([i]))
        prompt_file = self.tmp / "描述.txt"
        prompt_file.write_text(self.brief, encoding="utf-8-sig")
        self.invoke("--image", str(files[0]), "--image", str(files[1]), "--prompt-file", str(prompt_file),
                    "--video-role", "reference_image", "--video-model", "doubao-seedance-2-5",
                    "--image-prompt", "图二为场景，图一为主体", "--video-prompt", "转身，90°横移",
                    "--duration", "6", "--resolution", "1080p")
        parts = self.llm.call_args.args[0]["input"][0]["content"]
        self.assertEqual(parts[0]["text"], self.brief)
        self.assertEqual([base64.b64decode(part["image_url"].split(",")[1]) for part in parts
                          if part["type"] == "input_image"], [p.read_bytes() for p in files])
        self.generate.assert_not_called()
        self.assertEqual(self.edit.call_args.args[3], files)
        self.assertEqual(self.edit.call_args.args[2]["prompt"], "图二为场景，图一为主体")
        post, get = self.video.call_args_list
        self.assertEqual(post.args, ("POST", "/api/v3/contents/generations/tasks"))
        self.assertEqual(get.args, ("GET", "/api/v3/contents/generations/tasks/ark-job"))
        self.assertEqual(self.download.call_args.args[0], VIDEO_URL)
        receipt = json.loads((self.out / "video-task.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt, {"task_id": "ark-job", "model": "doubao-seedance-2-5"})
        body = post.kwargs["payload"]
        self.assertEqual(body["content"], [
            {"type": "text", "text": "转身，90°横移"},
            {"type": "image_url", "image_url": {"url": IMAGE_URL}, "role": "reference_image"},
        ])
        self.assertEqual(body["duration"], 6)
        self.assertEqual(body["resolution"], "1080p")

    def test_model_options_checked_before_any_remote_call(self):
        self.invoke("--video-model", "muse-video", "--resolution", "1080p", expected=1)
        self.invoke("--video-model", "doubao-seedance-2-5-flash", "--ratio", "16:9", expected=1)
        self.invoke("--video-model", "doubao-seedance-2-0", "--video-role", "last_frame", expected=1)
        self.assert_no_remote()
        self.assertFalse(self.out.exists())

    def test_missing_key_does_not_reserve_output(self):
        with patch.dict(os.environ, AGK2K12_API_KEY=""):
            self.invoke(expected=1)
        self.assert_no_remote()
        self.assertFalse(self.out.exists())

    def test_invalid_plan_cannot_trigger_media_generation(self):
        self.llm.return_value = {"text": '{"image_prompt":"ok","video_prompt":null}'}
        self.assertIn("video_prompt", self.invoke(expected=1))
        plan = json.loads((self.out / "plan.json").read_text(encoding="utf-8"))
        self.assertEqual(plan["status"], "plan_unavailable")
        self.generate.assert_not_called()
        self.upload.assert_not_called()
        self.video.assert_not_called()

    def test_image_failure_stops_before_upload(self):
        self.poll.return_value = {"task_id": "img1", "status": "failed", "error": "fixture"}
        self.invoke(expected=1)
        self.generate.assert_called_once()
        self.upload.assert_not_called()
        self.video.assert_not_called()

    def test_bad_upload_does_not_create_video(self):
        self.upload.return_value = {"data": {"url": "invalid"}}
        self.invoke(expected=1)
        self.video.assert_not_called()
        self.assertTrue((self.out / "image.png").is_file())

    def test_video_timeout_preserves_receipt_no_retry(self):
        self.video.side_effect = [{"id": "timeout-id"}, agk2video.ClientError("timeout")]
        self.invoke(expected=1)
        saved = json.loads((self.out / "video-task.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["task_id"], "timeout-id")
        self.assertEqual([entry.args[0] for entry in self.video.call_args_list], ["POST", "GET"])
        self.download.assert_not_called()

    def test_terminal_failure_is_not_a_download(self):
        self.video.side_effect = [{"id": "failed-id", "status": "failed", "error": "fixture"}]
        self.assertIn("fixture", self.invoke(expected=1))
        self.video.assert_called_once()
        self.download.assert_not_called()
        self.assertFalse((self.out / "video.mp4").exists())

    def test_inline_completion_and_muse_last_frame(self):
        self.upload.return_value = {"url": IMAGE_URL}
        self.video.side_effect = [{"status": "completed", "data": [{"url": VIDEO_URL}]}]
        result = self.invoke("--duration", "18", "--video-role", "last_frame")
        self.video.assert_called_once()
        body = self.video.call_args.kwargs["payload"]
        self.assertEqual(body["model"], "muse-video-20s")
        self.assertEqual(body["seconds"], "20")
        self.assertEqual(body["last_frame"], IMAGE_URL)
        self.assertNotIn("first_frame", body)
        self.assertIsNone(result["task_id"])
        self.assertTrue(Path(result["video"]).exists())

    def test_no_automatic_style_or_workflow_by_subject(self):
        instructions = []
        for brief in ("人物自由转身", "瀑布", "单车穿过雨幕"):
            self.brief = brief
            data = self.invoke("--dry-run")
            instructions.append(data["llm"]["instructions"])
            self.assertEqual(data["llm"]["input"][0]["content"][0]["text"], brief)
            self.assertNotIn("camera_motion", data["video"])
            self.assertNotIn("aspect_ratio", data["video"])
        self.assertEqual(len(set(instructions)), 1)
        self.assert_no_remote()


if __name__ == "__main__":
    unittest.main()
