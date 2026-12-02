import gzip
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import run_render


class FitTest(unittest.TestCase):
    def test_first_encode_budget_uses_clip_length_and_end_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            clip = Path(tmp) / "clip.json.gz"
            clip.write_bytes(gzip.compress(json.dumps({"length": 1200, "actors": []}).encode()))
            full = run_render.source_video_kbps(clip, None, None, 9.0)
            short = run_render.source_video_kbps(clip, None, 30.0, 9.0)
            fight = run_render.source_video_kbps(clip, 20.0, 40.0, 9.0)
            self.assertEqual(full, int(run_render.video_kbps(60.0, 9.0) * 0.9))
            self.assertGreater(short, full)
            self.assertEqual(fight, int(run_render.video_kbps(20.0, 9.0) * 0.9))

    def test_player_window_is_validated_before_renderer_receives_it(self):
        opts = run_render.clean_opts({"start": 12, "end": 32}, ["Player"])
        self.assertEqual((opts["start"], opts["end"]), (12, 32))
        self.assertIsNone(run_render.clean_opts({"start": 45, "end": 20}, ["Player"])["start"])
        self.assertIsNone(run_render.clean_opts({"start": True, "end": 20}, ["Player"])["start"])
        self.assertIsNone(run_render.clean_opts({"start": -1, "end": 20}, ["Player"])["start"])

    def test_fitting_renderer_mp4_is_copied_without_second_encode(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, dst = root / "raw.mp4", root / "clip.mp4"
            src.write_bytes(b"sample mp4 bytes" * 100)
            with patch.object(run_render, "duration", return_value=12.0), patch.object(run_render, "encode", side_effect=AssertionError("re-encoded")):
                result = run_render.fit("ffmpeg", src, dst, root, 1.0, 960, 540, 24)
            self.assertEqual(dst.read_bytes(), src.read_bytes())
            self.assertEqual(result["passes"], 0)

    def test_oversized_renderer_mp4_still_uses_bounded_encode(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, dst = root / "raw.mp4", root / "clip.mp4"
            src.write_bytes(b"x" * 1_100_000)
            calls = []

            def encode(_ff, _src, output, _tmp, _kbps, _size):
                calls.append(output)
                output.write_bytes(b"fitted")

            with patch.object(run_render, "duration", return_value=12.0), patch.object(run_render, "encode", side_effect=encode):
                result = run_render.fit("ffmpeg", src, dst, root, 1.0, 960, 540, 24)
            self.assertEqual(len(calls), 1)
            self.assertEqual(result["passes"], 1)


if __name__ == "__main__":
    unittest.main()
