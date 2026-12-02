import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import run_render


class FitTest(unittest.TestCase):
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
