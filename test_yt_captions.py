import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yt_captions


class ManifestTests(unittest.TestCase):
    def test_channel_url_is_stable_across_tabs(self):
        base = "https://www.youtube.com/@Example/videos?view=0"
        self.assertEqual(
            yt_captions.normalize_channel_url(base),
            "https://www.youtube.com/@example",
        )

    def test_merge_only_adds_unknown_video_ids(self):
        existing = [yt_captions.empty_row("known", "https://example.test/known", "Known", "2026-01-01T00:00:00Z", "videos")]
        discovered = [
            yt_captions.empty_row("known", "https://example.test/known", "New title", "2026-01-01T00:00:00Z", "videos"),
            yt_captions.empty_row("new", "https://example.test/new", "New", "2026-01-02T00:00:00Z", "shorts"),
        ]
        rows, additions = yt_captions.merge_discoveries(existing, discovered)
        self.assertEqual(additions, 1)
        self.assertEqual([row["video_id"] for row in rows], ["new", "known"])
        self.assertEqual(rows[1]["title"], "Known")

    def test_manifest_round_trip_and_job_selection(self):
        rows = [
            yt_captions.empty_row("pending", "https://example.test/p", "Pending", "", "videos"),
            yt_captions.empty_row("failed", "https://example.test/f", "Failed", "", "videos"),
        ]
        rows[1]["status"] = yt_captions.FAILED
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "videos.csv"
            yt_captions.write_manifest(path, rows)
            loaded = yt_captions.load_manifest(path)
        self.assertEqual(loaded, rows)
        self.assertEqual([row["video_id"] for row in yt_captions.selected_rows(loaded, 5, False, False)], ["pending"])
        self.assertEqual([row["video_id"] for row in yt_captions.selected_rows(loaded, 5, True, False)], ["pending", "failed"])

    def test_caption_download_keeps_manual_and_auto_tracks_separate(self):
        calls = []

        class FakeYDL:
            def __init__(self, options):
                self.options = options

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def extract_info(self, _url, download):
                calls.append((self.options, download))
                track = "manual" if self.options["writesubtitles"] else "auto"
                template = self.options["outtmpl"]["subtitle"]
                destination = Path(template.replace("%(id)s", "testvideo").replace("%(ext)s", "en.vtt"))
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_text(f"{track} caption", encoding="utf-8")

        class FakeYtdlp:
            YoutubeDL = FakeYDL

        row = yt_captions.empty_row("testvideo", "https://example.test/video", "Test", "", "videos")
        with tempfile.TemporaryDirectory() as directory, patch("yt_captions.require_ytdlp", return_value=FakeYtdlp):
            result = yt_captions.download_subtitles(row, Path(directory) / "captions", ["en"])

        self.assertEqual(result.status, yt_captions.COMPLETE)
        self.assertEqual(result.caption_type, "manual,auto")
        self.assertEqual(result.language, "en")
        self.assertTrue(all(download is True for _options, download in calls))


if __name__ == "__main__":
    unittest.main()
