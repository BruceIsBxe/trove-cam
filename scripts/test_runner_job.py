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
                     patch.object(runner_job, "age_decrypt", side_effect=lambda blob, fatal=True: blob):
                    runner_job.cmd_fetch("kit", "work/kit.tar.gz", None)
                    runner_job.cmd_fetch("world", "work/world.tar.gz", None)
                    runner_job.cmd_fetch("clip", "work/clip.tar.gz", None)
                self.assertEqual(fetch.call_count, 3)
                for name, blob in data.items():
                    self.assertEqual((Path("work") / f"{name}.tar.gz").read_bytes(), blob)
                self.assertFalse(list(Path("work").glob(".prefetch-*")))
            finally:
                os.chdir(old)


class PrefetchTests(unittest.TestCase):
    """render.yml: prefetch (download only, in the background while tools install), then fetch decrypts + checks."""

    plain = {n: f"plain-{n}".encode() for n in ("kit", "world", "clip")}
    job = {"base": "https://example.invalid", "token": "redacted",
           "inputs": {n: {"sha256": hashlib.sha256(v).hexdigest(), "bytes": len(v)} for n, v in plain.items()}}

    @staticmethod
    def decrypt(blob, fatal=True):
        if blob.startswith(b"enc:"):
            return blob[4:]
        if fatal:
            raise SystemExit(1)
        return None

    def run_in_tmp(self, body, download):
        with tempfile.TemporaryDirectory() as tmp:
            old = os.getcwd()
            try:
                os.chdir(tmp)
                jf = Path(tmp) / "trove-job.json"
                jf.write_text(json.dumps(self.job), encoding="utf-8")
                with patch.object(runner_job, "job_file", return_value=jf), \
                     patch.object(runner_job, "download", side_effect=download) as fetch, \
                     patch.object(runner_job, "age_decrypt", side_effect=self.decrypt):
                    body(Path(tmp))
                return fetch
            finally:
                os.chdir(old)

    def fetch_all(self, cache):
        runner_job.cmd_fetch("kit", "work/kit.tar.gz", str(cache))
        runner_job.cmd_fetch("world", "work/world.tar.gz", None)
        runner_job.cmd_fetch("clip", "work/clip.tar.gz", None)
        for name, plain in self.plain.items():
            self.assertEqual(Path(f"work/{name}.tar.gz").read_bytes(), plain)
        self.assertFalse(list(Path("work").glob(".prefetch-*")))

    def test_prefetch_downloads_concurrently_then_fetch_uses_it_and_fills_the_kit_cache(self):
        barrier = threading.Barrier(3, timeout=3)

        def get(_job, name):
            barrier.wait()  # fails if the three downloads are accidentally serialized
            return b"enc:" + self.plain[name]

        def body(tmp):
            cache = tmp / "kit-cache" / "clip-kit.age"
            runner_job.cmd_prefetch(str(cache))
            self.assertEqual(sorted(p.name for p in Path("work").glob(".prefetch-*")),
                             [".prefetch-clip.age", ".prefetch-kit.age", ".prefetch-world.age"])
            self.assertFalse(list(Path("work").glob("*.part")))
            self.fetch_all(cache)
            self.assertEqual(cache.read_bytes(), b"enc:plain-kit")  # saved for actions/cache

        self.assertEqual(self.run_in_tmp(body, get).call_count, 3)

    def test_prefetch_skips_a_cached_kit(self):
        def body(tmp):
            cache = tmp / "clip-kit.age"
            cache.write_bytes(b"enc:plain-kit")
            runner_job.cmd_prefetch(str(cache))
            self.assertFalse(Path("work/.prefetch-kit.age").exists())
            self.fetch_all(cache)

        fetch = self.run_in_tmp(body, lambda _job, name: b"enc:" + self.plain[name])
        self.assertEqual(sorted(c.args[1] for c in fetch.call_args_list), ["clip", "world"])

    def test_damaged_or_failed_prefetch_falls_back_to_a_fresh_download(self):
        calls = []

        def get(_job, name):
            calls.append(name)
            if name == "clip" and calls.count("clip") == 1:
                raise SystemExit(1)  # download() gave up: prefetch must not fail the job
            if name == "world" and calls.count("world") == 1:
                return b"garbage"  # not age for this runner: fetch must download it again
            return b"enc:" + self.plain[name]

        def body(tmp):
            cache = tmp / "clip-kit.age"
            runner_job.cmd_prefetch(str(cache))
            self.assertFalse(Path("work/.prefetch-clip.age").exists())
            self.fetch_all(cache)

        self.run_in_tmp(body, get)
        self.assertEqual(sorted(calls), ["clip", "clip", "kit", "world", "world"])

    def test_wrong_checksum_in_a_prefetched_file_is_not_trusted(self):
        def body(tmp):
            Path("work").mkdir()
            Path("work/.prefetch-world.age").write_bytes(b"enc:tampered")
            runner_job.cmd_fetch("world", "work/world.tar.gz", None)
            self.assertEqual(Path("work/world.tar.gz").read_bytes(), self.plain["world"])

        fetch = self.run_in_tmp(body, lambda _job, name: b"enc:" + self.plain[name])
        self.assertEqual(fetch.call_count, 1)


if __name__ == "__main__":
    unittest.main()
