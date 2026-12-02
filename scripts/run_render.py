#!/usr/bin/env python3
"""Renders a #reports clip to an MP4 with the game's own clip renderer (tools/cliprender/render_clip.py, from the
encrypted clip kit) instead of filming it with a camera client, then fits the MP4 under Discord's upload cap.

Mojang's Java assets (sounds, font) come from Mojang's own servers at run time, exactly as for the bundle job
(scripts/run_export.py: prepare / lazy_objects / numpy_json); Bedrock textures come from Mojang/bedrock-samples through
the renderer itself. Nothing fetched here is cached by Actions or leaves the runner unencrypted.

  run_render.py probe                    find a working headless OpenGL context (EGL, any device), print its renderer;
                                         exit 1 when there is none (the workflow then uses Xvfb + GLX)
  run_render.py <kit dir> --clip <clip.json.gz> --skins <dir> --world-db <db> --cache <dir> --out <dir> --tmp <dir>
                [--opts <render.json>] [--max-mb 9.0]
      <out>/clip.mp4  the video (<= max-mb MiB)
      <out>/meta.json {bytes, seconds, width, height, view, render_s, encode_s, passes, gl}  (no names, no ids)

Split render (render.yml with RENDER_SHARDS > 1, 2026-12-02): N runners render one clip, each its own frame range.
  run_render.py <same args> --shard <i> --shards <N>
      <out>/frames.mkv   this shard's frames, lossless (x264 RGB, qp 0), <out>/shard.json its range, the md5 of every
                         frame as drawn and render_clip.py's encoder commands,
      <out>/audio.wav    (last shard only) the whole clip's sound. Nothing at all when the clip needs fewer shards.
      render_clip.py's main() runs UNCHANGED over the whole clip in every shard: every frame before the shard's range
      still advances the CPU state in order (player animation controllers, particles and their random numbers, world
      changes, the camera solved for the whole clip), only its OpenGL drawing and read-back are skipped; the frame just
      before the range is drawn too (GL state); the frames of the range go to the lossless file instead of x264.
  run_render.py join --clip .. --opts .. --set .. --shards <N> --parts <dir with 0/ 1/ ..> --out <dir> --tmp <dir>
      the shards' frames in order through render_clip.py's own x264 command (recorded by the shards), its own audio
      mux, then the same fit() -> <out>/clip.mp4 + meta.json, exactly the keys of a single render.
  run_render.py plan --clip .. --opts .. --set .. --shards <N>      prints how many shards this clip uses
  run_render.py mojang                   Mojang's asset index + client jar into $MINECRAFT_DIR (run in the background)

render.json (optional, inside the encrypted clip input, written by the bot):
  {"view": "auto" | "split" | "server" | "player", "viewOf": <player name or null>, "maxMb": 9.0,
   "size": "1280x720", "fps": 30, "msaa": 4, "shadow": 1024, "start": <seconds>, "end": <seconds>}
  --set key=value (the workflow's CPU settings) wins over render.json.
  auto = SERVER | <viewOf>'s view side by side when the clip has two or more players, else the server view alone.

PRIVACY: the renderer's own output (player names, coordinates) is printed here; the workflow sends this script's output
to the encrypted log only. meta.json carries only sizes and seconds, and is the only thing the workflow prints.
Env: MINECRAFT_DIR (required for a render).
"""
from __future__ import annotations

import gzip
import hashlib
import json
import math
import os
import re
import threading
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

VIEWS = ("auto", "split", "server", "player")
SIZE = re.compile(r"^(\d{3,4})x(\d{3,4})$")
AUDIO_KBPS = 96
MUX_KBPS = 8  # mp4 container overhead, generous for these lengths
MAX_VKBPS = 4000  # a short clip does not need more than this at 720p30
MIN_VKBPS = 300
# CPU (Mesa llvmpipe, 4 vCPU GitHub runner) budget, measured 2026-11-28 on a 3-player 60 s clip, SERVER | player split at
# 1280x720 (90-frame bench, s a frame): msaa 4 + shadow 4096 0.84 (cliprender's default map: the full render timed out at
# 25 min), msaa 4 + 1024 0.43, msaa 2 + 2048 0.53, msaa 2 + 1024 0.43, msaa 0 + 1024 0.26, msaa 0 + 4096 0.64.
# The shadow map (drawn per view per frame) is the cost; MSAA 4 costs no more than 2. The old msaa 4 + shadow 1024
# took 730 s + 44 s encode for 60 s. New defaults prioritize turnaround; measure a full live clip before quoting a speedup.
DEFAULTS = {"fps": 24, "msaa": 0, "shadow": 512}


def probe() -> int:
    """A standalone GL 3.3 context: EGL with each device index, else nothing (exit 1)."""
    import moderngl
    for idx in (None, 0, 1, 2, 3):
        if idx is not None:
            os.environ["GLCONTEXT_DEVICE_INDEX"] = str(idx)
        try:
            ctx = moderngl.create_standalone_context(require=330, backend="egl")
        except Exception as e:  # noqa: BLE001
            print(f"egl device {idx if idx is not None else 'default'}: {type(e).__name__}: {str(e)[:120]}")
            continue
        print(f"egl device {idx if idx is not None else 'default'}: {ctx.info.get('GL_RENDERER')} / {ctx.info.get('GL_VERSION')}")
        ctx.release()
        gh_env = os.environ.get("GITHUB_ENV")
        if gh_env:
            with open(gh_env, "a", encoding="utf-8") as f:
                f.write("CLIPRENDER_GL_BACKEND=egl\n")
                if idx is not None:
                    f.write(f"GLCONTEXT_DEVICE_INDEX={idx}\n")
        return 0
    return 1


def clean_opts(raw: object, names: list[str]) -> dict:
    """render.json -> the options used, every value checked. Pure."""
    o = raw if isinstance(raw, dict) else {}
    view = o.get("view") if o.get("view") in VIEWS else "auto"
    want = o.get("viewOf")
    view_of = next((n for n in names if isinstance(want, str) and n.lower() == want.strip().lower()), None)
    try:
        max_mb = min(24.0, max(1.0, float(o.get("maxMb", 9.0))))
    except (TypeError, ValueError):
        max_mb = 9.0
    size = o.get("size") if isinstance(o.get("size"), str) and SIZE.match(o.get("size")) else "960x540"
    w, h = (int(v) for v in size.split("x"))
    if not (320 <= w <= 1920 and 240 <= h <= 1080) or w % 4 or h % 2:
        size = "960x540"
    fps = o.get("fps") if o.get("fps") in (20, 24, 25, 30, 60) else DEFAULTS["fps"]
    msaa = o.get("msaa") if o.get("msaa") in (0, 1, 2, 4, 8) else DEFAULTS["msaa"]
    shadow = o.get("shadow") if o.get("shadow") in (512, 1024, 2048, 4096) else DEFAULTS["shadow"]
    start = o.get("start") if isinstance(o.get("start"), (int, float)) and not isinstance(o.get("start"), bool) and 0 <= o.get("start") < 600 else None
    end = o.get("end") if isinstance(o.get("end"), (int, float)) and not isinstance(o.get("end"), bool) and 0 < o.get("end") <= 600 else None
    if start is not None and end is not None and start >= end:
        start = None
    if view == "auto":
        view = "split" if len(names) >= 2 else "server"
    if view == "split" and len(names) < 2:
        view = "server"
    return {"view": view, "viewOf": view_of, "maxMb": max_mb, "size": size, "fps": fps, "msaa": msaa, "shadow": shadow, "start": start, "end": end}


def parse_sets(items: list[str]) -> dict:
    """--set key=value (numbers as numbers) -> dict; the workflow's choices win over render.json. Pure."""
    out = {}
    for it in items or []:
        k, _, v = it.partition("=")
        try:
            out[k.strip()] = int(v) if re.fullmatch(r"-?\d+", v.strip()) else float(v) if re.fullmatch(r"-?\d+\.\d*", v.strip()) else v.strip()
        except ValueError:
            continue
    return out


def effective_sets(items: list[str]) -> dict:
    settings = parse_sets(items)
    # The original workflow embeds this exact software-renderer baseline. Migrate it without changing a workflow file;
    # a custom RENDER_SET variable still takes precedence.
    return {"fps": 24, "msaa": 0, "shadow": 512} if settings == {"fps": 30, "msaa": 4, "shadow": 1024} else settings


def video_kbps(seconds: float, max_mb: float) -> int:
    """The video bitrate that fits max_mb MiB with the audio and the container. Pure."""
    total = max_mb * 8 * 1048576 / max(1.0, seconds) / 1000
    return int(min(MAX_VKBPS, max(MIN_VKBPS, total - AUDIO_KBPS - MUX_KBPS)))


def scale_for(kbps: int, w: int, h: int, fps: float) -> tuple[int, int]:
    """Smaller frames when the bitrate is too thin for the size (long clips). Pure."""
    bpp = kbps * 1000 / (w * h * fps)
    if bpp >= 0.035:
        return w, h
    f = 0.75 if bpp >= 0.02 else 2 / 3
    return int(w * f) // 4 * 4, int(h * f) // 2 * 2


def ffmpeg_exe() -> str:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def duration(ff: str, path: Path) -> float:
    r = subprocess.run([ff, "-hide_banner", "-i", str(path)], capture_output=True, text=True)
    m = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr)
    if not m:
        raise SystemExit("render: cannot read the video's duration")
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


def encode(ff: str, src: Path, dst: Path, tmp: Path, kbps: int, size: tuple[int, int] | None) -> None:
    """Two-pass x264 at kbps (peaks capped at 1.5x), AAC 96k, faststart."""
    vf = ["-vf", f"scale={size[0]}:{size[1]}:flags=lanczos"] if size else []
    plog = str(tmp / "x264pass")
    common = [ff, "-y", "-hide_banner", "-loglevel", "error", "-i", str(src), *vf, "-c:v", "libx264", "-preset", "medium",
              "-b:v", f"{kbps}k", "-maxrate", f"{int(kbps * 1.5)}k", "-bufsize", f"{kbps * 2}k", "-pix_fmt", "yuv420p",
              "-passlogfile", plog]
    subprocess.run([*common, "-pass", "1", "-an", "-f", "null", os.devnull], check=True)
    subprocess.run([*common, "-pass", "2", "-c:a", "aac", "-b:a", f"{AUDIO_KBPS}k", "-movflags", "+faststart", str(dst)], check=True)


def fit(ff: str, src: Path, dst: Path, tmp: Path, max_mb: float, w: int, h: int, fps: float) -> dict:
    """Encode src into dst under max_mb MiB: the computed bitrate, then 85 % of it up to two more times."""
    secs = duration(ff, src)
    limit = int(max_mb * 1048576)
    # render_clip.py already makes a faststart H.264 MP4 (and AAC when audio is present).
    # Keep those bytes when they fit instead of decoding and encoding the entire clip again.
    if src.stat().st_size <= limit:
        shutil.copyfile(src, dst)
        return {"seconds": round(secs, 2), "width": w, "height": h,
                "kbps": round(src.stat().st_size * 8 / max(1.0, secs) / 1000), "passes": 0}
    kbps = video_kbps(secs, max_mb)
    passes = 0
    for _ in range(3):
        size = scale_for(kbps, w, h, fps)
        encode(ff, src, dst, tmp, kbps, None if size == (w, h) else size)
        passes += 1
        if dst.stat().st_size <= limit:
            return {"seconds": round(secs, 2), "width": size[0], "height": size[1], "kbps": kbps, "passes": passes}
        print(f"encode: {dst.stat().st_size} bytes > {limit} at {kbps}k, again at 85 %", flush=True)
        kbps = max(150, int(kbps * 0.85))
    raise SystemExit(f"render: the video stays over {max_mb} MiB")


def clip_names(clip: Path) -> list[str]:
    doc = json.loads(gzip.decompress(clip.read_bytes()).decode("utf-8"))
    return [str(a.get("name", "")) for a in doc.get("actors", []) if isinstance(a, dict) and a.get("name")]


def source_video_kbps(clip: Path, start: float | None, end: float | None, max_mb: float) -> int:
    """Budget the first encode for Discord. Leave room for the renderer's 160k AAC and MP4 overhead."""
    doc = json.loads(gzip.decompress(clip.read_bytes()).decode("utf-8"))
    seconds = max(1.0, float(doc["length"]) / 20.0)
    if end is not None:
        seconds = min(seconds, end)
    if start is not None:
        seconds = max(1.0, seconds - start)
    return max(MIN_VKBPS, int(video_kbps(seconds, max_mb) * 0.9))


def read_opts(clip: str, opts: str | None, sets: list[str], max_mb: float | None) -> tuple[list[str], dict]:
    """The clip's player names and the options used (render.json + the workflow's --set), as render() uses them."""
    names = clip_names(Path(clip))
    raw = {}
    if opts and Path(opts).is_file():
        try:
            raw = json.loads(Path(opts).read_text(encoding="utf-8"))
        except ValueError:
            raw = {}
    o = clean_opts({**(raw if isinstance(raw, dict) else {}), **effective_sets(sets)}, names)
    if max_mb:
        o["maxMb"] = min(24.0, max(1.0, max_mb))
    return names, o


# ---- split render ----
MAX_SHARDS = 16  # render.yml: inputs + one part per shard + result + log stay under the 20 artifacts the bot lists
MIN_SHARD_S = 7.5  # shorter shards spend more of their time setting the scene up than rendering
# A shard runs every frame before its range without OpenGL (poses, overlay, particles): that costs about this much of a
# drawn frame, so later shards get slightly fewer frames.
WARM_COST = 0.1


def clip_frames(clip: Path, o: dict) -> tuple[int, int]:
    """(first, end) output frame numbers exactly as render_clip.py computes them from --fps / --start / --end
    (range(start_f, n_frames)). Pure apart from reading the clip."""
    doc = json.loads(gzip.decompress(Path(clip).read_bytes()).decode("utf-8"))
    fps = float(str(o["fps"]))
    start = float(str(o["start"])) if o["start"] is not None else 0.0
    end_s = float(str(o["end"])) if o["end"] else int(doc["length"]) / 20.0
    return int(start * fps), int(end_s * fps)


def shard_count(frames: int, fps: float, n: int) -> int:
    """How many of the n runners a clip of `frames` frames uses (at least MIN_SHARD_S seconds each). Pure."""
    return max(1, min(int(n), MAX_SHARDS, int(frames // (MIN_SHARD_S * float(fps)))))


def shard_ranges(first: int, end: int, n: int, fps: float, warm: float = WARM_COST) -> list[tuple[int, int]]:
    """Contiguous [a, b) frame ranges covering first..end, sized so that every shard costs about the same: shard i
    renders n_i frames and warms up through the s_i frames before them, s_i * warm + n_i = C. Pure."""
    frames = end - first
    k = shard_count(frames, fps, n) if frames > 0 else 1
    if k == 1:
        return [(first, end)]
    q = 1.0 - warm
    c = frames * warm / (1.0 - q ** k) if warm > 0 else frames / k
    bounds, s_ = [first], 0.0
    for _ in range(1, k):
        s_ = s_ * q + c
        bounds.append(max(bounds[-1] + 1, first + int(round(s_))))
    bounds.append(end)
    if any(b <= a for a, b in zip(bounds, bounds[1:])):
        return [(first, end)]
    return list(zip(bounds, bounds[1:]))


class ShardDone(Exception):
    """This shard's last frame is written: leave render_clip.py's frame loop (the frames after it are other shards')."""


class Shard:
    """Runs render_clip.py's main() over the whole clip, but draws (OpenGL + read-back) only the frames
    [first - 1, last) and keeps [first, last) in a lossless file; render_clip.py's x264 / audio-mux commands are recorded
    for the join instead of run. Frame numbers count render_clip.py's writes to its encoder pipe."""

    def __init__(self, index: int, ranges: list, clip_first: int, part: Path, ff: str, fps: float):
        self.index, self.ranges = index, ranges
        self.first, self.last = ranges[index]
        self.final = index == len(ranges) - 1
        self.k = clip_first
        self.part, self.ff, self.fps = part, ff, fps
        self.enc = None
        self.frame_bytes = None
        self.written = 0
        self.encoder = None
        self.mux = None
        self.md5 = []

    def draws(self) -> bool:
        return self.first - 1 <= self.k < self.last

    def install(self, mod, renderer, overlay) -> None:
        import numpy as np
        shard = self
        r_render, r_finish, o_draw = renderer.Renderer.render, renderer.Renderer.finish, overlay.Overlay.draw
        # render_clip.py caches the overlay per tick (int(t)); ticks before the one of frame first - 1 never come back
        key_floor = int((self.first - 1) * 20.0 / self.fps)

        def render(self_, *a, **kw):
            return r_render(self_, *a, **kw) if shard.draws() else None

        def finish(self_, *a, **kw):
            return r_finish(self_, *a, **kw) if shard.draws() else None

        def draw(self_, t, *a, **kw):
            if int(t) < key_floor:  # an overlay nobody sees (its tick is over before this shard draws)
                return np.zeros((self_.H, self_.W, 4), dtype=np.uint8)
            return o_draw(self_, t, *a, **kw)

        renderer.Renderer.render, renderer.Renderer.finish, overlay.Overlay.draw = render, finish, draw
        mod.subprocess = _ShardSubprocess(self)

    def open_encoder(self, cmd: list) -> "_ShardPipe":
        size = cmd[cmd.index("-s") + 1]
        w, h = (int(v) for v in size.split("x"))
        self.frame_bytes = w * h * 3
        self.encoder = ["{ffmpeg}", *cmd[1:-1], "{video}"]
        self.part.mkdir(parents=True, exist_ok=True)
        self.enc = subprocess.Popen([self.ff, "-y", "-hide_banner", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
                                     "-s", size, "-r", cmd[cmd.index("-r") + 1], "-i", "-", "-c:v", "libx264rgb", "-qp", "0",
                                     "-preset", "superfast", str(self.part / "frames.mkv")],
                                    stdin=subprocess.PIPE)
        return _ShardPipe(self)

    def frame(self, data) -> None:
        fi, self.k = self.k, self.k + 1
        if self.first <= fi < self.last:
            if data is None or len(data) != self.frame_bytes:
                raise SystemExit(f"render: shard {self.index}: frame {fi} was not drawn")
            self.enc.stdin.write(data)
            self.md5.append(hashlib.md5(data).hexdigest())  # noqa: S324 (frame comparison only)
            self.written += 1
            if fi == self.last - 1 and not self.final:
                raise ShardDone()

    def take_audio(self, cmd: list) -> None:
        ins = [cmd[i + 1] for i, x in enumerate(cmd[:-1]) if x == "-i"]
        if len(ins) != 2:
            raise SystemExit("render: unexpected audio mux command")
        shutil.copyfile(ins[1], self.part / "audio.wav")
        self.mux = ["{ffmpeg}", *("{video}" if x == ins[0] else "{audio}" if x == ins[1] else x for x in cmd[1:-1]), "{out}"]

    def close(self) -> None:
        if self.enc is None:
            raise SystemExit(f"render: shard {self.index}: the renderer never opened its video")
        self.enc.stdin.close()
        if self.enc.wait() != 0:
            raise SystemExit(f"render: shard {self.index}: the lossless encode failed")
        want_k = self.ranges[-1][1] if self.final else self.last
        if self.written != self.last - self.first or self.k != want_k:
            raise SystemExit(f"render: shard {self.index}: wrote {self.written} frames (stopped at {self.k}), "
                             f"planned {self.first}..{self.last} of ..{self.ranges[-1][1]}")
        if self.final and self.mux is None:
            raise SystemExit(f"render: shard {self.index}: no audio")


class _ShardPipe:
    """Stands in for render_clip.py's ffmpeg encoder process (Popen with stdin=PIPE)."""

    def __init__(self, shard: Shard):
        self.shard = shard
        self.stdin = self
        self.returncode = None

    def write(self, data):
        self.shard.frame(data)

    def close(self):
        pass

    def wait(self, *a, **kw):
        self.returncode = 0
        return 0

    def poll(self):
        return self.returncode


class _ShardSubprocess:
    """render_clip.py's `subprocess` while it runs as a shard: its frame pipe and its audio mux are taken over."""

    def __init__(self, shard: Shard):
        self._shard = shard

    def __getattr__(self, name):
        return getattr(subprocess, name)

    def Popen(self, cmd, *a, **kw):  # noqa: N802 (the subprocess API)
        if isinstance(cmd, list) and "rawvideo" in cmd and "-" in cmd:
            return self._shard.open_encoder(cmd)
        return subprocess.Popen(cmd, *a, **kw)

    def run(self, cmd, *a, **kw):
        if isinstance(cmd, list) and cmd.count("-i") == 2 and "copy" in cmd:
            self._shard.take_audio(cmd)
            return subprocess.CompletedProcess(cmd, 0)
        return subprocess.run(cmd, *a, **kw)


def cpu_name() -> str:
    try:
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()[:60]
    except OSError:
        pass
    import platform
    return (platform.processor() or "?")[:60]


def render(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("kit")
    ap.add_argument("--clip", required=True)
    ap.add_argument("--skins", required=True)
    ap.add_argument("--world-db", required=True)
    ap.add_argument("--cache", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--tmp", required=True)
    ap.add_argument("--opts", default=None)
    ap.add_argument("--max-mb", type=float, default=None)
    ap.add_argument("--set", action="append", default=[], help="key=value over render.json (fps, msaa, shadow, size, end, view)")
    ap.add_argument("--shard", type=int, default=None, help="split render: this runner's shard (0..)")
    ap.add_argument("--shards", type=int, default=None, help="split render: runners in all (render.yml RENDER_SHARDS)")
    a = ap.parse_args(argv)
    import run_export  # the same Mojang asset path as the bundle job
    run_export.numpy_json()
    kit = Path(a.kit).resolve()
    out, tmp = Path(a.out), Path(a.tmp)
    names, o = read_opts(a.clip, a.opts, a.set, a.max_mb)
    ranges = shard = None
    if a.shard is not None or a.shards is not None:
        clip_first, clip_end = clip_frames(Path(a.clip), o)
        ranges = shard_ranges(clip_first, clip_end, a.shards or 1, o["fps"])
        if not 0 <= (a.shard or 0) < len(ranges):
            print(f"render: shard {a.shard} idle (this clip uses {len(ranges)} of {a.shards})", flush=True)
            return 0
    out.mkdir(parents=True, exist_ok=True)
    tmp.mkdir(parents=True, exist_ok=True)
    print(f"render: {len(names)} players, view {o['view']}{' of ' + o['viewOf'] if o['viewOf'] else ''}, {o['size']} @ {o['fps']}, "
          f"msaa {o['msaa']}, shadow {o['shadow']}{', start ' + str(o['start']) + ' s' if o['start'] is not None else ''}"
          f"{', end ' + str(o['end']) + ' s' if o['end'] else ''}", flush=True)
    mc = Path(os.environ["MINECRAFT_DIR"]).resolve()
    run_export.prepare(mc)
    tool = kit / "tools" / "cliprender"
    if not (tool / "render_clip.py").is_file():
        raise SystemExit("render: the kit has no tools/cliprender/render_clip.py (rebuild the clip kit)")
    sys.path.insert(0, str(tool))
    from cliprender import mclocal  # noqa: E402 (from the kit)
    run_export.lazy_objects(mclocal, mc)
    import importlib.util
    spec = importlib.util.spec_from_file_location("render_clip", tool / "render_clip.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    from cliprender import renderer  # noqa: E402 (from the kit): render_clip.py passes no shadow size, so set the default
    d = list(renderer.Renderer.__init__.__defaults__ or ())
    if len(d) == 2:  # (samples, shadow_size)
        renderer.Renderer.__init__.__defaults__ = (d[0], o["shadow"])
    raw_mp4 = tmp / "render.mp4"
    raw_kbps = source_video_kbps(Path(a.clip), o["start"], o["end"], o["maxMb"])
    args = ["--clip", a.clip, "--skins", a.skins, "--world-db", a.world_db, "--cache", a.cache, "--out", str(raw_mp4),
            "--fps", str(o["fps"]), "--size", o["size"], "--msaa", str(o["msaa"]), "--vbitrate", f"{raw_kbps}k", "--preset", "veryfast",
            "--tmp", str(tmp / "cliprender")]
    if o["view"] == "split":
        args.append("--split")
    elif o["view"] == "player":
        args += ["--view", "player"]
    if o["viewOf"] and o["view"] in ("split", "player"):
        args += ["--view-of", o["viewOf"]]
    if o["start"] is not None:
        args += ["--start", str(o["start"])]
    if o["end"]:
        args += ["--end", str(o["end"])]
    sys.argv = ["render_clip.py", *args]
    if ranges is not None:
        import imageio_ffmpeg
        from cliprender import overlay  # noqa: E402 (from the kit)
        shard = Shard(a.shard or 0, ranges, clip_first, out, imageio_ffmpeg.get_ffmpeg_exe(), float(str(o["fps"])))
        shard.install(mod, renderer, overlay)
        print(f"render: shard {shard.index + 1}/{len(ranges)}, frames {shard.first}..{shard.last} of {clip_first}..{clip_end}", flush=True)
    t0 = time.time()
    try:
        mod.main()
    except ShardDone:
        pass
    render_s = time.time() - t0
    if shard is not None:
        shard.close()
        info = {"shard": shard.index, "shards": len(ranges), "first": shard.first, "last": shard.last, "frames": shard.written,
                "clip_first": clip_first, "clip_end": clip_end, "size": o["size"], "fps": o["fps"], "encoder": shard.encoder,
                "mux": shard.mux, "render_s": round(render_s, 1), "gl": gl_name(), "cpu": cpu_name(), "md5": shard.md5}
        (out / "shard.json").write_text(json.dumps(info) + "\n", encoding="utf-8")
        print(f"render: shard done {shard.written} frames in {render_s:.0f}s ({info['cpu']})", flush=True)
        return 0
    if not raw_mp4.is_file() or raw_mp4.stat().st_size < 1024:
        raise SystemExit("render: no video came out")
    ff = ffmpeg_exe()
    w, h = (int(v) for v in o["size"].split("x"))
    t1 = time.time()
    enc = fit(ff, raw_mp4, out / "clip.mp4", tmp, o["maxMb"], w, h, o["fps"])
    encode_s = time.time() - t1
    meta = {"bytes": (out / "clip.mp4").stat().st_size, **enc, "view": o["view"], "fps": o["fps"], "msaa": o["msaa"], "shadow": o["shadow"],
            "render_s": round(render_s, 1), "encode_s": round(encode_s, 1), "gl": gl_name()}
    (out / "meta.json").write_text(json.dumps(meta) + "\n", encoding="utf-8")
    print(f"render: done {json.dumps(meta)}", flush=True)
    return 0


def gl_name() -> str:
    try:
        import moderngl
        b = os.environ.get("CLIPRENDER_GL_BACKEND")
        ctx = moderngl.create_standalone_context(require=330, **({"backend": b} if b else {}))
        name = str(ctx.info.get("GL_RENDERER", "?"))[:60]
        ctx.release()
        return name
    except Exception:  # noqa: BLE001
        return "?"


def fill(template: list, **paths) -> list[str]:
    """A recorded command with {ffmpeg} / {video} / {audio} / {out} filled in. Pure."""
    return [str(paths[x[1:-1]]) if isinstance(x, str) and x.startswith("{") and x.endswith("}") and x[1:-1] in paths else str(x)
            for x in template]


def join(argv: list[str]) -> int:
    """The shards' frames -> render_clip.py's own x264 command and audio mux -> fit() -> clip.mp4 + meta.json."""
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--clip", required=True)
    ap.add_argument("--opts", default=None)
    ap.add_argument("--max-mb", type=float, default=None)
    ap.add_argument("--set", action="append", default=[])
    ap.add_argument("--shards", type=int, required=True)
    ap.add_argument("--parts", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--tmp", required=True)
    ap.add_argument("--md5", default=None, help="also write each joined frame's md5 there (selftests)")
    a = ap.parse_args(argv)
    _names, o = read_opts(a.clip, a.opts, a.set, a.max_mb)
    clip_first, clip_end = clip_frames(Path(a.clip), o)
    ranges = shard_ranges(clip_first, clip_end, a.shards, o["fps"])
    out, tmp = Path(a.out), Path(a.tmp)
    out.mkdir(parents=True, exist_ok=True)
    tmp.mkdir(parents=True, exist_ok=True)
    parts = []
    for i, (fa, fb) in enumerate(ranges):
        d = Path(a.parts) / str(i)
        if not (d / "shard.json").is_file() or not (d / "frames.mkv").is_file():
            raise SystemExit(f"join: shard {i} brought no frames")
        m = json.loads((d / "shard.json").read_text(encoding="utf-8"))
        if (m.get("first"), m.get("last"), m.get("frames"), m.get("shards")) != (fa, fb, fb - fa, len(ranges)):
            raise SystemExit(f"join: shard {i} has frames {m.get('first')}..{m.get('last')}, the plan says {fa}..{fb}")
        parts.append((d, m))
    encoder = parts[0][1]["encoder"]
    if not isinstance(encoder, list) or any(m["encoder"] != encoder for _d, m in parts):
        raise SystemExit("join: the shards' encoder commands differ")
    final_dir, final = parts[-1]
    import imageio_ffmpeg
    ff = imageio_ffmpeg.get_ffmpeg_exe()  # the encoder render_clip.py itself runs
    w, h = (int(v) for v in o["size"].split("x"))
    frame_bytes = w * h * 3
    video, raw_mp4 = tmp / "video.mp4", tmp / "render.mp4"
    t0 = time.time()
    enc = subprocess.Popen(fill(encoder, ffmpeg=ff, video=video), stdin=subprocess.PIPE)
    digests = []
    for d, m in parts:
        dec = subprocess.Popen([ff, "-hide_banner", "-loglevel", "error", "-i", str(d / "frames.mkv"), "-f", "rawvideo",
                                "-pix_fmt", "rgb24", "-"], stdout=subprocess.PIPE)
        n = 0
        while True:
            buf = dec.stdout.read(frame_bytes)
            if not buf:
                break
            if len(buf) != frame_bytes:
                raise SystemExit(f"join: shard {m['shard']}: a partial frame")
            enc.stdin.write(buf)
            if a.md5:  # selftests: every decoded frame is the frame the shard drew
                digests.append(hashlib.md5(buf).hexdigest())  # noqa: S324 (frame comparison only)
                if m.get("md5") and (n >= len(m["md5"]) or m["md5"][n] != digests[-1]):
                    raise SystemExit(f"join: shard {m['shard']}: frame {n} is not the frame it drew")
            n += 1
        if dec.wait() != 0 or n != m["frames"]:
            raise SystemExit(f"join: shard {m['shard']}: decoded {n} of {m['frames']} frames")
    enc.stdin.close()
    if enc.wait() != 0:
        raise SystemExit("join: the encode failed")
    if final.get("mux"):
        subprocess.run(fill(final["mux"], ffmpeg=ff, video=video, audio=final_dir / "audio.wav", out=raw_mp4), check=True)
    else:
        shutil.move(str(video), raw_mp4)
    join_s = time.time() - t0
    if a.md5:
        Path(a.md5).write_text("".join(f"{x}\n" for x in digests), encoding="utf-8")
    if not raw_mp4.is_file() or raw_mp4.stat().st_size < 1024:
        raise SystemExit("join: no video came out")
    t1 = time.time()
    fitted = fit(ffmpeg_exe(), raw_mp4, out / "clip.mp4", tmp, o["maxMb"], w, h, o["fps"])
    encode_s = time.time() - t1
    render_s = max(float(m.get("render_s", 0)) for _d, m in parts) + join_s
    meta = {"bytes": (out / "clip.mp4").stat().st_size, **fitted, "view": o["view"], "fps": o["fps"], "msaa": o["msaa"], "shadow": o["shadow"],
            "render_s": round(render_s, 1), "encode_s": round(encode_s, 1), "gl": str(parts[0][1].get("gl", "?"))}
    (out / "meta.json").write_text(json.dumps(meta) + "\n", encoding="utf-8")
    for _d, m in parts:
        print(f"join: shard {m['shard']} frames {m['first']}..{m['last']} render {m.get('render_s')} s on {m.get('cpu', '?')}", flush=True)
    print(f"join: {sum(m['frames'] for _d, m in parts)} frames re-encoded + audio in {join_s:.0f}s", flush=True)
    print(f"render: done {json.dumps(meta)}", flush=True)
    return 0


def plan(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--clip", required=True)
    ap.add_argument("--opts", default=None)
    ap.add_argument("--set", action="append", default=[])
    ap.add_argument("--shards", type=int, required=True)
    a = ap.parse_args(argv)
    _names, o = read_opts(a.clip, a.opts, a.set, None)
    print(len(shard_ranges(*clip_frames(Path(a.clip), o), a.shards, o["fps"])))
    return 0


def main(argv: list[str]) -> int:
    if argv[:1] == ["probe"]:
        return probe()
    if argv[:1] == ["plan"]:
        return plan(argv[1:])
    if argv[:1] == ["mojang"]:
        import run_export
        run_export.prepare(Path(os.environ["MINECRAFT_DIR"]).resolve())
        return 0
    if not argv:
        raise SystemExit(__doc__)
    # A teleport can produce a pathological world region. Do not hold the one-at-a-time
    # bot render queue for the workflow's full 28 minutes if scene setup stalls.
    limit = max(1, int(os.environ.get("TROVE_RENDER_TIMEOUT_S", "480")))
    def timed_out():
        print(f"render: timed out after {limit}s", flush=True)
        os._exit(124)  # stop even when a native mesher or OpenGL call is stuck
    timer = threading.Timer(limit, timed_out)
    timer.daemon = True
    timer.start()
    try:
        return join(argv[1:]) if argv[:1] == ["join"] else render(argv)
    finally:
        timer.cancel()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
