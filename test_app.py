import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch

import app


class WebAppTests(unittest.TestCase):
    def test_download_command_is_an_argv_list_with_bounded_options(self):
        command, manifest, captions = app.build_command(
            {
                "action": "download",
                "channel_url": "https://www.youtube.com/@Example/videos",
                "limit": "3",
                "workers": "2",
                "languages": "en,zh-Hans",
                "request_delay": "2",
                "verbose": True,
            }
        )
        self.assertIn("download", command)
        self.assertIn("--limit", command)
        self.assertIn("3", command)
        self.assertIn("--verbose", command)
        self.assertIn("--request-delay", command)
        self.assertEqual(manifest.parent / "captions", captions)
        self.assertIn("example-", manifest.parent.name)

    def test_command_rejects_an_unsafe_worker_count(self):
        with self.assertRaises(ValueError):
            app.build_command({"action": "download", "channel_url": "https://www.youtube.com/@example", "workers": 99})

    def test_saved_channels_support_legacy_folders_without_channel_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / "starterstory-15c31156"
            folder.mkdir()
            app.yt_captions.write_manifest(folder / "videos.csv", [])
            with patch.object(app, "OUTPUT_ROOT", root):
                channels = app.list_saved_channels()
                summary = app.saved_channel_summary("starterstory-15c31156")
        self.assertEqual(len(channels), 1)
        self.assertEqual(channels[0]["channel_url"], "https://www.youtube.com/@starterstory")
        self.assertEqual(summary["folder_name"], "starterstory-15c31156")

    def test_downloaded_captions_exposes_only_saved_vtt_tracks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / "example-12345678"
            row = app.yt_captions.empty_row("video1", "https://example.test/video1", "Example", "", "videos")
            row["status"] = app.yt_captions.COMPLETE
            row["caption_path"] = "captions/video1"
            app.yt_captions.write_manifest(folder / "videos.csv", [row])
            vtt = folder / "captions" / "video1" / "auto" / "video1.en.vtt"
            vtt.parent.mkdir(parents=True)
            vtt.write_text("WEBVTT", encoding="utf-8")
            with patch.object(app, "OUTPUT_ROOT", root):
                downloads = app.downloaded_captions("example-12345678")
        self.assertEqual(downloads[0]["video_id"], "video1")
        self.assertEqual(downloads[0]["tracks"][0]["url"], "/api/caption-files/example-12345678/video1/auto/video1.en.vtt")


if __name__ == "__main__":
    unittest.main()
