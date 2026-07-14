import unittest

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


if __name__ == "__main__":
    unittest.main()
