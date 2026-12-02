import io
import hashlib
import json
import os
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

import runner_job
import run_render


class DownloadTests(unittest.TestCase):
    job = {"base": "https://example.invalid", "token": "redacted"}

    def test_retries_transient_transport_and_reads_complete_body(self):
        with patch.object(runner_job.urllib.request, "urlopen", side_effect=[
            urllib.error.URLError("temporary"), io.BytesIO(b"ciphertext")
        ]) as fetch, patch.object(runner_job.time, "sleep") as sleep:
            self.assertEqual(runner_job.download(self.job, "world"), b"ciphertext")
        self.assertEqual(fetch.call_count, 2)
        sleep.assert_called_once_with(1)

    def test_retries_transient_http_but_not_auth_error(self):
        temporary = urllib.error.HTTPError("https://example.invalid", 503, "", {}, None)
        forbidden = urllib.error.HTTPError("https://example.invalid", 403, "", {}, None)
        with patch.object(runner_job.urllib.request, "urlopen", side_effect=[temporary, io.BytesIO(b"ok")]):
            with patch.object(runner_job.time, "sleep"):
                self.assertEqual(runner_job.download(self.job, "clip"), b"ok")
        with patch.object(runner_job.urllib.request, "urlopen", side_effect=forbidden) as fetch:
            with self.assertRaises(SystemExit):
                runner_job.download(self.job, "clip")
        self.assertEqual(fetch.call_count, 1)

    def test_legacy_render_settings_migrate_but_custom_settings_survive(self):
        self.assertEqual(run_render.effective_sets(["fps=30", "msaa=4", "shadow=1024"]),
                         {"fps": 24, "msaa": 0, "shadow": 512})
        self.assertEqual(run_render.effective_sets(["fps=30", "msaa=4", "shadow=512"]),
                         {"fps": 30, "msaa": 4, "shadow": 512})
        self.assertEqual(run_render.clean_opts({}, [])["size"], "960x540")

    def test_kit_fetch_prefetches_all_inputs_concurrently_and_reuses_ciphertext(self):
        data = {n: f"encrypted-{n}".encode() for n in ("kit", "world", "clip")}
        job = {"inputs": {n: {"sha256": hashlib.sha256(v).hexdigest(), "bytes": len(v)} for n, v in data.items()}}
        barrier = threading.Barrier(3, timeout=3)

        def get(_job, name):
            barrier.wait()  # fails if the three downloads are accidentally serialized
            return data[name]

        with tempfile.TemporaryDirectory() as tmp:
            old = os.getcwd()
            try:
                os.chdir(tmp)
                jf = Path(tmp) / "trove-job.json"
                jf.write_text(json.dumps(job), encoding="utf-8")
                with patch.object(runner_job, "job_file", return_value=jf), \
                     patch.object(runner_job, "download", side_effect=get) as fetch, \
                     patch.object(runner_job, "age_decrypt", side_effect=lambda blob: blob):
                    runner_job.cmd_fetch("kit", "work/kit.tar.gz", None)
                    runner_job.cmd_fetch("world", "work/world.tar.gz", None)
                    runner_job.cmd_fetch("clip", "work/clip.tar.gz", None)
                self.assertEqual(fetch.call_count, 3)
                for name, blob in data.items():
                    self.assertEqual((Path("work") / f"{name}.tar.gz").read_bytes(), blob)
                self.assertFalse(list(Path("work").glob(".prefetch-*")))
            finally:
                os.chdir(old)


if __name__ == "__main__":
    unittest.main()
