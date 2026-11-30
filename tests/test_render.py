"""Renders one real Reel and checks it against the Instagram Reels requirements (needs ffmpeg)."""
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from render.reel import ROOT, SpecError, render_reel, validate


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg not installed")
class RenderTests(unittest.TestCase):
    def test_render_first_queue_item(self):
        item = json.loads((ROOT / "queue" / "queue.json").read_text(encoding="utf-8"))["items"][0]
        with tempfile.TemporaryDirectory() as tmp:
            res = render_reel(item, Path(tmp))
            self.assertAlmostEqual(res["duration"], 7.0, delta=0.1)
            self.assertTrue(res["cover"].exists())
            self.assertLess(res["size"], 5_000_000)


class ValidationTests(unittest.TestCase):
    def test_rejects_overlong_value(self):
        bad = {"id": "NCB-999", "title": ["A", "B"], "stamp": {"text": "OK", "subtitle": "X"}, "footer": "f", "caption": "c",
               "rows": [{"label": "l", "value": "x" * 80}, {"label": "l", "value": "v"}, {"label": "l", "value": "v"}]}
        with self.assertRaises(SpecError):
            validate(bad)

    def test_rejects_wrong_row_count(self):
        bad = {"id": "NCB-998", "title": ["A", "B"], "stamp": {"text": "OK", "subtitle": "X"}, "footer": "f", "caption": "c",
               "rows": [{"label": "l", "value": "v"}]}
        with self.assertRaises(SpecError):
            validate(bad)


if __name__ == "__main__":
    unittest.main()
