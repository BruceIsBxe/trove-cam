#!/usr/bin/env python3
"""Runner side of the Da Club bot's map / bundle / render jobs (map.yml, bundle.yml, render.yml).

PRIVACY: this repository is public, so is the Actions log. This script prints stage words only. The dispatch payload
(age, to .github/cam-runner-recipient.txt) carries the bot's address and a one-time token; both are masked at once and
kept in a 0600 file under $RUNNER_TEMP, never in the log or in $GITHUB_ENV.

  runner_job.py open <map|bundle|render> [--inputs-only]
                                          decrypt + check the payload, write $RUNNER_TEMP/job.json, export KIT_SHA;
                                          --inputs-only keeps only the inputs' sha256 / bytes (no address, no token):
                                          render.yml's shard and join jobs, which never talk to the bot
  runner_job.py prefetch [--cache <file>]  download only (no key needed): the ciphertext of every input of the job that is
                                          not in the kit cache file, all at once, to work/.prefetch-<name>.age. render.yml
                                          runs it in the background while the tools install; fetch then uses those files.
                                          A failed or missing prefetch is not an error: fetch downloads what is missing.
  runner_job.py fetch <name> <dest> [--cache <file>]
                                          GET <base>/runner/v1/input/<name> (Authorization: Bearer <token>), the body is age
                                          to this runner; decrypt, check its sha256 against the payload, write <dest>.
                                          --cache: use that ciphertext file when it is there (kit cache), else save the
                                          downloaded ciphertext there (it stays encrypted to this runner).
                                          A prefetched work/.prefetch-<name>.age is used first when it checks out.
  runner_job.py stage <dir> [--cache <file>]
                                          render.yml's fetch job: every input at once (kit from the cache when there),
                                          each decrypted and checked as in fetch, then only its CIPHERTEXT (age to this
                                          runner, exactly as the bot sent it) written to <dir>/<name>.age for the shard
                                          jobs; the plaintext is dropped
  runner_job.py unstage <dir> <name> <dest>
                                          shard / join jobs: <dir>/<name>.age -> decrypt, check sha256 + size against the
                                          payload, write <dest>. Never downloads (the bot allows 3 reads per input).
Env: PAYLOAD, CAM_RUNNER_AGE_IDENTITY (repository secret), GITHUB_ENV, RUNNER_TEMP.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

INPUT_NAME = re.compile(r"[a-z]{2,12}")
MAX_INPUT = {"kit": 64 << 20, "world": 96 << 20, "clip": 32 << 20}
KINDS = {"map": {"kit", "world"}, "bundle": {"kit", "world", "clip"}, "render": {"kit", "world", "clip"}}


def die(msg: str) -> None:
    print(f"job: {msg}")
    sys.exit(1)


def job_file() -> Path:
    return Path(os.environ.get("RUNNER_TEMP") or tempfile.gettempdir()) / "trove-job.json"


def age_decrypt(blob: bytes, fatal: bool = True) -> bytes | None:
    identity = os.environ.get("CAM_RUNNER_AGE_IDENTITY", "").strip()
    if not identity:
        die("CAM_RUNNER_AGE_IDENTITY secret is not set")
    with tempfile.TemporaryDirectory() as tmp:
        idf = os.path.join(tmp, "id")
        fd = os.open(idf, os.O_WRONLY | os.O_CREAT, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(identity + "\n")
        r = subprocess.run(["age", "-d", "-i", idf], input=blob, capture_output=True)
    if r.returncode != 0:
        if not fatal:
            return None
        die("cannot decrypt (wrong recipient or corrupted)")
    return r.stdout


def check_payload(data: object, kind: str) -> dict:
    """Validates a decrypted payload. -> the job dict. Pure (raises ValueError)."""
    if not isinstance(data, dict) or data.get("v") != 1:
        raise ValueError("unknown payload version")
    if data.get("kind") != kind:
        raise ValueError("payload is for another workflow")
    base = str(data.get("base", ""))
    if not re.fullmatch(r"https://[A-Za-z0-9.-]{1,253}(:[0-9]{1,5})?", base):
        raise ValueError("bad base address")
    token = str(data.get("token", ""))
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,64}", token):
        raise ValueError("bad token")
    inputs = data.get("inputs")
    if not isinstance(inputs, dict) or not KINDS[kind] <= set(inputs):
        raise ValueError("inputs missing")
    clean = {}
    for name, meta in inputs.items():
        if name not in KINDS[kind] or not isinstance(meta, dict):
            raise ValueError("unknown input")
        sha = str(meta.get("sha256", ""))
        size = meta.get("bytes")
        if not re.fullmatch(r"[0-9a-f]{64}", sha) or not isinstance(size, int) or not 0 < size <= MAX_INPUT[name]:
            raise ValueError("bad input record")
        clean[name] = {"sha256": sha, "bytes": size}
    return {"kind": kind, "base": base, "token": token, "inputs": clean}


def cmd_open(kind: str, inputs_only: bool = False) -> None:
    if kind not in KINDS:
        die("unknown kind")
    try:
        blob = base64.b64decode(os.environ.get("PAYLOAD", "").strip(), validate=True)
    except Exception:
        die("payload is not base64")
    if len(blob) > 8192:
        die("payload too large")
    try:
        data = json.loads(age_decrypt(blob).decode("utf-8"))
    except SystemExit:
        raise
    except Exception:
        die("payload is not JSON")
    for v in (data.get("base"), data.get("token")) if isinstance(data, dict) else ():
        if isinstance(v, str) and v:
            print(f"::add-mask::{v}")
            host = re.sub(r"^https://", "", v)
            if host != v:
                print(f"::add-mask::{host}")
    try:
        job = check_payload(data, kind)
    except ValueError as e:
        die(f"payload rejected ({e})")
    if inputs_only:
        job = {"kind": job["kind"], "inputs": job["inputs"]}
    f = job_file()
    fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        json.dump(job, out)
    with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as env:
        env.write(f"KIT_SHA={job['inputs']['kit']['sha256']}\n")
    print("payload ok")


def download(job: dict, name: str) -> bytes:
    req = urllib.request.Request(f"{job['base']}/runner/v1/input/{name}",
                                 headers={"Authorization": f"Bearer {job['token']}", "User-Agent": "trove-cam-runner"})
    limit = MAX_INPUT[name] + (1 << 20)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=120) as r:  # noqa: S310 (https only, checked in check_payload)
                data = r.read(limit + 1)
            break
        except urllib.error.HTTPError as e:
            if e.code not in (408, 429, 500, 502, 503, 504) or attempt == 2:
                die(f"{name}: HTTP {e.code}")
            print(f"{name}: transient HTTP {e.code}, retry {attempt + 1}/2", flush=True)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if attempt == 2:
                die(f"{name}: download failed after 3 tries ({type(e).__name__})")
            print(f"{name}: transport retry {attempt + 1}/2 ({type(e).__name__})", flush=True)
        time.sleep(2 ** attempt)
    if len(data) > limit:
        die(f"{name}: too large")
    return data


def staged_file(name: str) -> Path:
    return Path("work") / f".prefetch-{name}.age"


def checked_input(job: dict, name: str, cache: str | None = None, staged: Path | None = None) -> tuple[bytes, bytes]:
    meta = job["inputs"][name]
    blob = plain = used = None
    for label, source in (("prefetched", staged), ("from cache", Path(cache) if cache else None)):
        if not source or not source.is_file():
            continue
        blob = source.read_bytes()
        plain = age_decrypt(blob, fatal=False)
        if plain is not None and hashlib.sha256(plain).hexdigest() == meta["sha256"] and len(plain) == meta["bytes"]:
            used = label
            print(f"{name}: {label}", flush=True)
            break
        blob = plain = None  # stale or damaged copy: try the next source, else download it
    if blob is None:
        blob = download(job, name)
        plain = age_decrypt(blob)
        if hashlib.sha256(plain).hexdigest() != meta["sha256"] or len(plain) != meta["bytes"]:
            die(f"{name}: checksum mismatch")
        print(f"{name}: fetched ({len(plain) // 1024} KB)", flush=True)
    if cache and used != "from cache":
        Path(cache).parent.mkdir(parents=True, exist_ok=True)
        Path(cache).write_bytes(blob)
    return blob, plain


def cmd_fetch(name: str, dest: str, cache: str | None) -> None:
    if not INPUT_NAME.fullmatch(name):
        die("bad input name")
    job = json.loads(job_file().read_text(encoding="utf-8"))
    if name not in job["inputs"]:
        die(f"{name}: not in this job")
    if name == "kit":
        # The workflows call fetch kit, world, clip in sequence. Fetch them together here so a slow
        # connection to the bot costs one wait instead of three; stage only ciphertext in work/.
        # Inputs that prefetch already staged are left for their own fetch call.
        names = ["kit"] + [n for n in ("world", "clip") if n in job["inputs"] and not staged_file(n).is_file()]
        with ThreadPoolExecutor(max_workers=len(names)) as pool:
            fetched = list(pool.map(lambda n: checked_input(job, n, cache if n == "kit" else None,
                                                            staged_file(n) if n == "kit" else None), names))
        Path("work").mkdir(parents=True, exist_ok=True)
        for n, (blob, plain) in zip(names, fetched):
            if n == "kit":
                Path(dest).parent.mkdir(parents=True, exist_ok=True)
                Path(dest).write_bytes(plain)
                staged_file(n).unlink(missing_ok=True)
            else:
                staged_file(n).write_bytes(blob)
        return
    staged = staged_file(name)
    _, plain = checked_input(job, name, staged=staged)
    Path(dest).parent.mkdir(parents=True, exist_ok=True)
    Path(dest).write_bytes(plain)
    staged.unlink(missing_ok=True)


def cmd_stage(out: str, cache: str | None) -> None:
    """All inputs concurrently (as fetch kit does), each checked; writes only their ciphertext to <out>/<name>.age."""
    job = json.loads(job_file().read_text(encoding="utf-8"))
    names = [n for n in ("kit", "world", "clip") if n in job["inputs"]]
    with ThreadPoolExecutor(max_workers=len(names)) as pool:
        fetched = list(pool.map(lambda n: checked_input(job, n, cache if n == "kit" else None), names))
    Path(out).mkdir(parents=True, exist_ok=True)
    for n, (blob, _plain) in zip(names, fetched):
        part = Path(out) / f".{n}.age.part"
        part.write_bytes(blob)
        os.replace(part, Path(out) / f"{n}.age")
    print(f"staged {len(names)} inputs (ciphertext only)", flush=True)


def cmd_unstage(src: str, name: str, dest: str) -> None:
    """A staged ciphertext -> its checked plaintext. No download: a bad or missing file fails the job."""
    if not INPUT_NAME.fullmatch(name):
        die("bad input name")
    job = json.loads(job_file().read_text(encoding="utf-8"))
    meta = job["inputs"].get(name)
    f = Path(src) / f"{name}.age"
    if meta is None:
        die(f"{name}: not in this job")
    if not f.is_file():
        die(f"{name}: not staged")
    plain = age_decrypt(f.read_bytes(), fatal=False)
    if plain is None or hashlib.sha256(plain).hexdigest() != meta["sha256"] or len(plain) != meta["bytes"]:
        die(f"{name}: staged copy does not match the payload")
    Path(dest).parent.mkdir(parents=True, exist_ok=True)
    Path(dest).write_bytes(plain)
    print(f"{name}: ok", flush=True)


def cmd_prefetch(cache: str | None) -> None:
    """Downloads ciphertext only (no key in this process), concurrently. Never fails the job: fetch covers any gap."""
    job = json.loads(job_file().read_text(encoding="utf-8"))
    names = [n for n in ("kit", "world", "clip") if n in job["inputs"]
             and not (n == "kit" and cache and Path(cache).is_file()) and not staged_file(n).is_file()]
    Path("work").mkdir(parents=True, exist_ok=True)

    def one(n: str) -> str:
        try:
            blob = download(job, n)
        except SystemExit:
            return f"{n}: not prefetched (fetch will retry)"
        except Exception as e:  # noqa: BLE001 (any transport fault: fetch downloads it again)
            return f"{n}: not prefetched ({type(e).__name__}, fetch will retry)"
        part = staged_file(n).with_suffix(".part")
        part.write_bytes(blob)
        os.replace(part, staged_file(n))  # complete or absent, never half a file
        return f"{n}: prefetched"

    t0 = time.time()
    if names:
        with ThreadPoolExecutor(max_workers=len(names)) as pool:
            for line in pool.map(one, names):
                print(line, flush=True)
    print(f"prefetch: {len(names)} downloads in {time.time() - t0:.0f} s", flush=True)


def main(argv: list[str]) -> None:
    if len(argv) >= 2 and argv[0] == "open":
        return cmd_open(argv[1], "--inputs-only" in argv[2:])
    if len(argv) >= 2 and argv[0] == "stage":
        return cmd_stage(argv[1], argv[argv.index("--cache") + 1] if "--cache" in argv else None)
    if len(argv) == 4 and argv[0] == "unstage":
        return cmd_unstage(argv[1], argv[2], argv[3])
    if argv[:1] == ["prefetch"]:
        return cmd_prefetch(argv[argv.index("--cache") + 1] if "--cache" in argv else None)
    if len(argv) >= 3 and argv[0] == "fetch":
        cache = argv[argv.index("--cache") + 1] if "--cache" in argv else None
        return cmd_fetch(argv[1], argv[2], cache)
    die("usage: runner_job.py open <kind> [--inputs-only] | prefetch [--cache <file>] | fetch <name> <dest> [--cache <file>]"
        " | stage <dir> [--cache <file>] | unstage <dir> <name> <dest>")


if __name__ == "__main__":
    main(sys.argv[1:])
