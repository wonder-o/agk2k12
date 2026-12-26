import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import agk2config
import agk2k12
import agk2img
import agk2llm
import agk2video


class SharedApiConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="agk2k12-config-")
        self.config = Path(self.tmp.name) / "config.json"
        env = patch.dict(os.environ, AGK2K12_CONFIG=str(self.config), AGK2K12_API_KEY="",
                         AGK2LLM_BASE_URL="")
        env.start()
        self.addCleanup(env.stop)
        for name in ("AGK2LLM_CONFIG", "AGK2IMG_CONFIG", "AGK2VIDEO_CONFIG"):
            os.environ.pop(name, None)

    def tearDown(self):
        self.tmp.cleanup()

    def test_one_configure_serves_all_clients(self):
        self.assertEqual(agk2k12.main(["configure", "--api-key", "shared-key"]), 0)
        self.assertEqual(agk2llm.api_key(False), "shared-key")
        self.assertEqual(agk2img.runtime_state()["api_key"], "shared-key")
        self.assertEqual(agk2video.api_key(False), "shared-key")
        self.assertEqual(agk2llm.get_base_url(), "https://llm.aigokey.com/v1")
        self.assertEqual(agk2img.endpoint_url(agk2img.runtime_state(), "images/generations"),
                         "https://llm.aigokey.com/v1/images/generations")
        self.assertEqual(agk2video.api_url("/v1/videos"), "https://llm.aigokey.com/v1/videos")

    def test_clients_keep_model_settings_namespaced(self):
        self.assertEqual(agk2k12.main(["configure", "--api-key", "shared-key"]), 0)
        image_config = agk2img.load_config()
        image_config["image_model"] = "gpt-image-pro"
        agk2img.save_config(image_config)
        llm_config = agk2llm.load_config()
        llm_config["llm_model"] = "gpt-6.2-sol"
        agk2llm.save_config(llm_config)
        video_config = agk2video.load_config()
        video_config["video_model"] = "muse-video-20s"
        agk2video.save_config(video_config)
        self.assertEqual(agk2img.configured_model(), "gpt-image-pro")
        self.assertEqual(agk2llm.effective_model(), "gpt-6.2-sol")
        self.assertEqual(agk2video.effective_model(), "muse-video-20s")
        self.assertEqual(json.loads(self.config.read_text(encoding="utf-8"))["api_key"], "shared-key")


if __name__ == "__main__":
    unittest.main()
