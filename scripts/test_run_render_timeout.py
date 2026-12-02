import os
import subprocess
import sys
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class RenderTimeoutTests(unittest.TestCase):
    def test_native_stall_cannot_hold_runner_forever(self):
        env = {**os.environ, "TROVE_RENDER_TIMEOUT_S": "1"}
        code = "import time, scripts.run_render as r; r.render=lambda _: time.sleep(10); r.main(['kit'])"
        start = time.monotonic()
        done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=5)
        self.assertEqual(done.returncode, 124)
        self.assertLess(time.monotonic() - start, 3)
        self.assertIn("render: timed out after 1s", done.stdout)

    def test_timer_cancels_after_success(self):
        env = {**os.environ, "TROVE_RENDER_TIMEOUT_S": "1"}
        code = "import scripts.run_render as r; r.render=lambda _: 42; print(r.main(['kit']))"
        done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=5)
        self.assertEqual(done.returncode, 0)
        self.assertIn("42", done.stdout)


if __name__ == "__main__":
    unittest.main()
