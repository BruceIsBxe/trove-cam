"""render.yml split render: the frame plan, the shard harness around render_clip.py's main() and the input hand-off."""
import gzip
import hashlib
import json
import os
import subprocess
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import run_render
import runner_job


def clip_file(tmp: Path, ticks: int) -> Path:
    f = tmp / "clip.json.gz"
    f.write_bytes(gzip.compress(json.dumps({"length": ticks, "actors": [{"name": "A"}, {"name": "B"}]}).encode()))
    return f


class PlanTests(unittest.TestCase):
    def test_frames_match_render_clip_arithmetic(self):
        with tempfile.TemporaryDirectory() as tmp:
            clip = clip_file(Path(tmp), 1201)  # 60.05 s
            self.assertEqual(run_render.clip_frames(clip, {"fps": 24, "start": None, "end": None}), (0, 1441))
            self.assertEqual(run_render.clip_frames(clip, {"fps": 30, "start": 12.5, "end": 32}), (375, 960))
            self.assertEqual(run_render.clip_frames(clip, {"fps": 24, "start": None, "end": 0}), (0, 1441))

    def test_ranges_cover_the_clip_contiguously_and_balance_the_warm_up(self):
        for first, end, n, fps in ((0, 1440, 4, 24), (375, 960, 4, 30), (0, 1800, 8, 30), (0, 1800, 16, 30), (17, 1457, 3, 24)):
            ranges = run_render.shard_ranges(first, end, n, fps)
            self.assertEqual(ranges[0][0], first)
            self.assertEqual(ranges[-1][1], end)
            self.assertTrue(all(a < b for a, b in ranges))
            self.assertTrue(all(b == c for (_a, b), (c, _d) in zip(ranges, ranges[1:])))
            costs = [(a - first) * run_render.WARM_COST + (b - a) for a, b in ranges]
            self.assertLess(max(costs) - min(costs), 2.5, ranges)
            self.assertGreaterEqual(min(b - a for a, b in ranges), run_render.MIN_SHARD_S * fps * 0.5)  # later shards are shorter: they also warm up

    def test_short_clips_use_fewer_shards_and_one_shard_is_the_whole_clip(self):
        self.assertEqual(run_render.shard_ranges(0, 1440, 1, 24), [(0, 1440)])
        self.assertEqual(len(run_render.shard_ranges(0, 14 * 24, 4, 24)), 1)  # 14 s
        self.assertEqual(len(run_render.shard_ranges(0, 20 * 30, 4, 30)), 2)  # 20 s
        self.assertEqual(len(run_render.shard_ranges(0, 60 * 30, 8, 30)), 8)
        self.assertEqual(len(run_render.shard_ranges(0, 600 * 30, 40, 30)), run_render.MAX_SHARDS)
        self.assertEqual(run_render.shard_ranges(5, 5, 4, 24), [(5, 5)])

    def test_v2_ranges_are_even_with_a_lighter_last_shard_and_counts_come_from_the_clip(self):
        r = run_render.even_ranges(1944, 4)
        self.assertEqual((r[0][0], r[-1][1]), (0, 1944))
        self.assertTrue(all(b == c for (_a, b), (c, _d) in zip(r, r[1:])))
        sizes = [b - a for a, b in r]
        self.assertLessEqual(max(sizes[:-1]) - min(sizes[:-1]), 1)
        self.assertAlmostEqual(sizes[-1] / sizes[0], run_render.AUDIO_SHARE, delta=0.01)
        self.assertEqual(run_render.even_ranges(100, 1), [(0, 100)])
        self.assertEqual(run_render.even_ranges(2, 4), [(0, 2)])
        with tempfile.TemporaryDirectory() as tmp:
            clip = clip_file(Path(tmp), 1200)
            o = {"fps": 30, "start": None, "end": None}
            self.assertEqual(run_render.clip_shards(clip, o, 4), 4)
            self.assertEqual(run_render.clip_shards(clip, {**o, "end": 14}, 4), 1)
            self.assertEqual(run_render.clip_shards(clip, o, 1), 1)

    def test_check_parts_wants_k_contiguous_ranges_of_one_plan(self):
        def m(i, a, b, **kw):
            return {"shard": i, "shards": 3, "first": a, "last": b, "frames": b - a, "span": [0, 90], "kit": "v2", "encoder": ["x"], **kw}
        good = [m(0, 0, 30), m(1, 30, 60), m(2, 60, 90)]
        self.assertEqual(run_render.check_parts(good, 3), (0, 90))
        for bad in ([m(0, 0, 30), m(1, 31, 60), m(2, 60, 90)], [m(0, 0, 30), m(1, 30, 60)], [m(0, 0, 30), m(1, 30, 60), m(2, 60, 89)],
                    [m(0, 0, 30), m(1, 30, 60, encoder=["y"]), m(2, 60, 90)], [m(0, 0, 30), m(1, 30, 60, kit="v1"), m(2, 60, 90)],
                    [m(0, 0, 30), m(1, 30, 60, frames=29), m(2, 60, 90)]):
            with self.assertRaises(SystemExit):
                run_render.check_parts(bad, 3)

    def test_kit_version_and_summary_privacy(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            (t / "render_clip.py").write_text('ap.add_argument("--frames")\nap.add_argument("--print-plan")\nap.add_argument("--audio-only")\n')
            self.assertTrue(run_render.kit_v2(t))
            (t / "render_clip.py").write_text('ap.add_argument("--stills")\n')
            self.assertFalse(run_render.kit_v2(t))
            (t / "s.json").write_text(json.dumps({"v": 1, "maxReach": 3.4}))
            self.assertEqual(run_render.safe_summary(t / "s.json", ["Alpha", "Bravo"]), {"v": 1, "maxReach": 3.4})
            (t / "s.json").write_text(json.dumps({"v": 1, "why": "bravo hit"}))
            self.assertIsNone(run_render.safe_summary(t / "s.json", ["Alpha", "Bravo"]))
            self.assertIsNone(run_render.safe_summary(t / "missing.json", []))

    def test_fill_only_replaces_placeholders(self):
        self.assertEqual(run_render.fill(["{ffmpeg}", "-i", "{video}", "{x}", "-r", "24.0", "{out}"], ffmpeg="ff", video=Path("v.mp4"), out="o"),
                         ["ff", "-i", "v.mp4", "{x}", "-r", "24.0", "o"])


class FakeRenderer:
    calls = []

    def render(self, *a, read=True, **kw):
        FakeRenderer.calls.append(("render", kw.get("t")))
        return self.finish() if read else None

    def finish(self, hud=None):
        FakeRenderer.calls.append(("finish", None))
        return bytes([FakeRenderer.frame % 251]) * (4 * 2 * 3)


class FakeOverlay:
    W, H = 4, 2
    draws = []

    def draw(self, t, show_cards=True):
        FakeOverlay.draws.append(t)
        return "real"


def fake_render_clip_v2(fps: float, n_frames: int):
    """A v2 render_clip.py stand-in: --frames A:B renders only A..B (every frame a function of its index)."""
    mod = types.SimpleNamespace(subprocess=subprocess)

    def main():
        import sys
        a = sys.argv
        lo, hi = (int(x) for x in a[a.index("--frames") + 1].split(":")) if "--frames" in a else (0, n_frames)
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "4x2", "-r", str(fps), "-i", "-",
               "-vf", "vflip", "-c:v", "libx264", "-preset", "veryfast", "-b:v", "900k", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
               a[a.index("--out") + 1]]
        proc = mod.subprocess.Popen(cmd, stdin=mod.subprocess.PIPE)
        for k in range(lo, hi):
            proc.stdin.write(bytes([k % 251]) * 24)
        proc.stdin.close()
        proc.wait()

    mod.main = main
    return mod


def fake_render_clip(fps: float, start_f: int, n_frames: int, wav: Path):
    """A render_clip.py stand-in with the same shape: a stateful loop over every frame, a frame pipe, an audio mux."""
    mod = types.SimpleNamespace(subprocess=subprocess)

    def main():
        R, ov = FakeRenderer(), FakeOverlay()
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "4x2", "-r", str(fps), "-i", "-",
               "-vf", "vflip", "-c:v", "libx264", "-preset", "veryfast", "-b:v", "900k", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
               "/tmp/x/video.mp4"]
        proc = mod.subprocess.Popen(cmd, stdin=mod.subprocess.PIPE)
        state = 0
        for fi in range(start_f, n_frames):
            t = fi * 20.0 / fps
            state += 1  # e.g. an animation controller: must advance on every frame, drawn or not
            FakeRenderer.frame = state
            ov.draw(t)
            proc.stdin.write(R.render(t=t / 20.0))
        proc.stdin.close()
        proc.wait()
        mod.subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", "/tmp/x/video.mp4", "-i", str(wav), "-c:v", "copy", "-c:a", "aac",
                            "-b:a", "160k", "-shortest", "-movflags", "+faststart", "/out/render.mp4"], check=True)

    mod.main = main
    return mod


class ShardHarnessTests(unittest.TestCase):
    def run_shard(self, tmp: Path, index: int, ranges, start_f: int, end: int):
        FakeRenderer.calls, FakeOverlay.draws = [], []
        wav = tmp / "audio-src.wav"
        wav.write_bytes(b"RIFF....WAVE")
        mod = fake_render_clip(24.0, start_f, end, wav)
        renderer = types.SimpleNamespace(Renderer=FakeRenderer)
        overlay = types.SimpleNamespace(Overlay=FakeOverlay)
        saved = (FakeRenderer.render, FakeRenderer.finish, FakeOverlay.draw)
        written = []

        cmds = []

        class Enc:
            returncode = 0

            def __init__(self, cmd, *a, **kw):
                cmds.append(cmd)
                self.stdin = types.SimpleNamespace(write=written.append, close=lambda: None)

            def wait(self):
                return 0

            def poll(self):
                return 0

        try:
            shard = run_render.Shard(index, ranges, start_f, tmp / f"part{index}", 24.0)
            shard.install(mod, renderer, overlay)
            with patch.object(run_render.subprocess, "Popen", Enc):
                try:
                    mod.main()
                except run_render.ShardDone:
                    pass
                shard.close()
        finally:
            FakeRenderer.render, FakeRenderer.finish, FakeOverlay.draw = saved
        self.assertEqual(len(cmds), 1)
        self.assertEqual(cmds[0][-1], str(tmp / f"part{index}" / "video.mp4"))  # render_clip.py's own x264, into the segment
        self.assertEqual(cmds[0][1:-1], shard.encoder[1:-1])
        return shard, written

    def test_shards_draw_only_their_frames_but_advance_every_frame(self):
        start_f, end = 10, 70
        ranges = run_render.shard_ranges(start_f, end, 3, 2.0, warm=0.0)  # fps 2 here only to get 3 shards of 60 frames
        whole = []
        with tempfile.TemporaryDirectory() as tmp:
            for i in range(len(ranges)):
                shard, written = self.run_shard(Path(tmp), i, ranges, start_f, end)
                a, b = ranges[i]
                self.assertEqual(len(written), b - a)
                self.assertEqual(shard.md5, [hashlib.md5(x).hexdigest() for x in written])
                drawn = [t for kind, t in FakeRenderer.calls if kind == "render"]
                self.assertEqual(len(drawn), b - a + (1 if a > start_f else 0))  # + the frame before (GL state)
                self.assertEqual(shard.k, b if i < len(ranges) - 1 else end)  # left the loop right after its range
                if i == len(ranges) - 1:
                    self.assertEqual((Path(tmp) / f"part{i}" / "audio.wav").read_bytes(), b"RIFF....WAVE")
                    self.assertEqual(shard.mux[0], "{ffmpeg}")
                    self.assertIn("{video}", shard.mux)
                    self.assertIn("{audio}", shard.mux)
                    self.assertEqual(shard.mux[-1], "{out}")
                else:
                    self.assertIsNone(shard.mux)
                self.assertEqual(shard.encoder[0], "{ffmpeg}")
                self.assertEqual(shard.encoder[-1], "{video}")
                whole += written
        # every frame equals the one a single run draws at that position (the state counter advanced through warm-up)
        self.assertEqual(whole, [bytes([(fi - start_f + 1) % 251]) * 24 for fi in range(start_f, end)])

    def test_overlay_is_skipped_only_for_ticks_before_the_shard(self):
        ranges = [(0, 30), (30, 60)]
        with tempfile.TemporaryDirectory() as tmp:
            self.run_shard(Path(tmp), 1, ranges, 0, 60)
        real = [t for t in FakeOverlay.draws]
        floor = int(29 * 20.0 / 24.0)
        self.assertTrue(real and min(int(t) for t in real) >= floor)
        self.assertEqual(len(real), sum(1 for fi in range(0, 60) if int(fi * 20.0 / 24.0) >= floor))


class ShardV2Tests(unittest.TestCase):
    def test_a_v2_shard_only_adds_the_md5_and_keeps_the_kits_encoder(self):
        mod = fake_render_clip_v2(30.0, 90)
        written, cmds = [], []

        class Enc:
            returncode = 0

            def __init__(self, cmd, *a, **kw):
                cmds.append(cmd)
                self.stdin = types.SimpleNamespace(write=written.append, close=lambda: None)

            def wait(self):
                return 0

        ranges = run_render.even_ranges(90, 3)
        with tempfile.TemporaryDirectory() as tmp:
            a, b = ranges[1]
            shard = run_render.Shard(1, ranges, a, Path(tmp), 30.0, gate=False)
            shard.install(mod)
            with patch.object(run_render.subprocess, "Popen", Enc):
                run_render.run_main(mod, ["--out", str(Path(tmp) / "seg.mp4"), "--frames", f"{a}:{b}", "--audio", "0"])
                shard.close()
        self.assertEqual(cmds[0][-1], str(Path(tmp) / "seg.mp4"))
        self.assertEqual(written, [bytes([k % 251]) * 24 for k in range(a, b)])
        self.assertEqual(shard.md5, [hashlib.md5(x).hexdigest() for x in written])


class JoinTests(unittest.TestCase):
    """The real ffmpeg: three x264 segments + an AAC track -> one MP4 with every frame, the sound, and meta.json."""

    def test_segments_join_without_re_encoding(self):
        try:
            import imageio_ffmpeg
            ff = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:  # noqa: BLE001
            self.skipTest("no ffmpeg")
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            clip = clip_file(t, 600)  # 30 s at 30 fps; a v2 plan of 960 frames (poster + replay)
            ranges = run_render.even_ranges(960, 3)
            enc = ["{ffmpeg}", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "64x36", "-r", "30.0", "-i", "-",
                   "-vf", "vflip", "-c:v", "libx264", "-preset", "veryfast", "-b:v", "200k", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                   "{video}"]
            for i, (a, b) in enumerate(ranges):
                d = t / "parts" / str(i)
                d.mkdir(parents=True)
                frames = b"".join(bytes([(k * 7) % 256]) * (64 * 36 * 3) for k in range(a, b))
                subprocess.run(run_render.fill(enc, ffmpeg=ff, video=d / "video.mp4"), input=frames, check=True)
                (d / "shard.json").write_text(json.dumps({"shard": i, "shards": 3, "first": a, "last": b, "frames": b - a, "span": [0, 960],
                                                          "kit": "v2", "encoder": enc, "render_s": 1.0, "gl": "test",
                                                          "md5": [str(k) for k in range(a, b)]}))
            last = t / "parts" / "2"
            subprocess.run([ff, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=32", "-c:a", "aac",
                            "-b:a", "160k", str(last / "audio.m4a")], check=True)
            (last / "audio.summary.json").write_text(json.dumps({"v": 1, "maxReach": 3.1}))
            args = ["--clip", str(clip), "--set", "fps=30", "--set", "size=640x360", "--shards", "3", "--parts", str(t / "parts")]
            rc = run_render.join([*args, "--out", str(t / "out"), "--tmp", str(t / "tmp"), "--md5", str(t / "frames.md5")])
            self.assertEqual(rc, 0)
            meta = json.loads((t / "out" / "meta.json").read_text())
            self.assertAlmostEqual(meta["seconds"], 32.0, delta=0.1)
            self.assertEqual(meta["summary"], {"v": 1, "maxReach": 3.1})
            self.assertEqual(run_render.packets(ff, t / "out" / "clip.mp4"), 960)
            r = subprocess.run([ff, "-hide_banner", "-i", str(t / "out" / "clip.mp4")], capture_output=True, text=True)
            self.assertIn("Audio: aac", r.stderr)
            self.assertEqual((t / "frames.md5").read_text().split(), [str(k) for k in range(960)])
            (t / "parts" / "1" / "video.mp4").unlink()
            with self.assertRaises(SystemExit):
                run_render.join([*args, "--out", str(t / "out2"), "--tmp", str(t / "tmp2")])


class StageTests(unittest.TestCase):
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

    def test_stage_keeps_only_ciphertext_and_unstage_checks_it_without_downloading(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = os.getcwd()
            try:
                os.chdir(tmp)
                jf = Path(tmp) / "trove-job.json"
                jf.write_text(json.dumps(self.job), encoding="utf-8")
                with patch.object(runner_job, "job_file", return_value=jf), \
                     patch.object(runner_job, "download", side_effect=lambda _j, n: b"enc:" + self.plain[n]) as get, \
                     patch.object(runner_job, "age_decrypt", side_effect=self.decrypt):
                    runner_job.cmd_stage("stage", str(Path(tmp) / "kit-cache.age"))
                    self.assertEqual(get.call_count, 3)
                    for n, p in self.plain.items():
                        self.assertEqual(Path(f"stage/{n}.age").read_bytes(), b"enc:" + p)
                    self.assertEqual(sorted(x.name for x in Path("stage").iterdir()), ["clip.age", "kit.age", "world.age"])
                    for n in self.plain:
                        runner_job.cmd_unstage("stage", n, f"out/{n}.tar.gz")
                        self.assertEqual(Path(f"out/{n}.tar.gz").read_bytes(), self.plain[n])
                    Path("stage/world.age").write_bytes(b"enc:tampered")
                    with self.assertRaises(SystemExit):
                        runner_job.cmd_unstage("stage", "world", "out/w.tar.gz")
                    Path("stage/clip.age").unlink()
                    with self.assertRaises(SystemExit):
                        runner_job.cmd_unstage("stage", "clip", "out/c.tar.gz")
                    self.assertEqual(get.call_count, 3)  # unstage never asks the bot
            finally:
                os.chdir(old)

    def test_inputs_only_open_drops_the_address_and_token(self):
        payload = {"v": 1, "kind": "render", "base": "https://bot.example.invalid", "token": "t" * 43, "inputs": self.job["inputs"]}
        with tempfile.TemporaryDirectory() as tmp:
            jf, env = Path(tmp) / "trove-job.json", Path(tmp) / "env"
            with patch.object(runner_job, "job_file", return_value=jf), \
                 patch.object(runner_job, "age_decrypt", return_value=json.dumps(payload).encode()), \
                 patch.dict(os.environ, {"PAYLOAD": "aGVsbG8=", "GITHUB_ENV": str(env)}):
                runner_job.cmd_open("render", inputs_only=True)
            saved = json.loads(jf.read_text(encoding="utf-8"))
            self.assertEqual(set(saved), {"kind", "inputs"})
            self.assertNotIn("bot.example", jf.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
