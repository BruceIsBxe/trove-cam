#!/usr/bin/env python3
"""render.yml's split jobs hand each other age ciphertext through artifacts of the SAME workflow run (fetch -> inputs for
the shards and the join; each shard -> its frames for the join). The jobs run side by side, so a job waits here for the
artifact it needs instead of `needs:` (the shards install their tools while the inputs download; the join while they render).

  run_artifacts.py wait <dir> --producer <job name>=<artifact name> [--producer ...] [--timeout <s>]
      waits until every named artifact exists, downloads each into <dir>/<artifact name>/ (unzipped) as soon as it is
      there, and fails at once when its producer job has finished without it (failed, cancelled or skipped).

Env: GITHUB_TOKEN (permissions: actions: read), GITHUB_REPOSITORY, GITHUB_RUN_ID, GITHUB_API_URL.
PRIVACY: prints artifact and job names, sizes and seconds only; what it moves is age ciphertext.
API use: one artifact listing per poll (every 3 s, every 6 s after 2 min) and one job listing every 4th poll.
"""
from __future__ import annotations

import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

NAME = re.compile(r"[A-Za-z0-9._-]{1,100}")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):  # the signed storage URL is fetched without the token
        return None


def api(path: str, raw: bool = False):
    url = f"{os.environ.get('GITHUB_API_URL', 'https://api.github.com')}/repos/{os.environ['GITHUB_REPOSITORY']}{path}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
                                               "Accept": "application/vnd.github+json", "User-Agent": "trove-cam-runner",
                                               "X-GitHub-Api-Version": "2022-11-28"})
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=60) as r:
            data = r.read()
    except urllib.error.HTTPError as e:
        if raw and e.code in (301, 302, 303, 307, 308) and e.headers.get("Location", "").startswith("https://"):
            with urllib.request.urlopen(urllib.request.Request(e.headers["Location"], headers={"User-Agent": "trove-cam-runner"}),
                                        timeout=300) as r:  # noqa: S310 (GitHub's signed https URL)
                return r.read()
        raise
    return data if raw else json.loads(data)


def safe_extract(blob: bytes, dest: Path) -> int:
    dest.mkdir(parents=True, exist_ok=True)
    n = 0
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        for info in z.infolist():
            name = info.filename
            if info.is_dir():
                continue
            if name.startswith(("/", "\\")) or ".." in Path(name).parts or ":" in name:
                raise SystemExit("artifacts: unsafe path in an artifact")
            target = dest / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as src, open(target, "wb") as out:
                while chunk := src.read(1 << 20):
                    out.write(chunk)
            n += 1
    return n


def wait(dest: Path, want: dict[str, str], timeout: float) -> None:
    run = os.environ["GITHUB_RUN_ID"]
    t0 = time.time()
    left = dict(want)  # artifact -> producer job
    polls = 0
    while left:
        if time.time() - t0 > timeout:
            raise SystemExit(f"artifacts: still missing after {timeout:.0f} s: {', '.join(sorted(left))}")
        try:
            have = {a["name"]: a for a in api(f"/actions/runs/{run}/artifacts?per_page=100").get("artifacts", [])
                    if not a.get("expired")}
        except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError) as e:
            print(f"artifacts: listing failed ({type(e).__name__}), again", flush=True)
            have = {}
        for name in sorted(left):
            a = have.get(name)
            if not a:
                continue
            t1 = time.time()
            for attempt in range(3):
                try:
                    blob = api(f"/actions/artifacts/{a['id']}/zip", raw=True)
                    break
                except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                    if attempt == 2:
                        raise SystemExit(f"artifacts: {name}: download failed ({type(e).__name__})")
                    time.sleep(2)
            n = safe_extract(blob, dest / name)
            print(f"artifacts: {name} ({len(blob) >> 20} MB, {n} files) after {t1 - t0:.0f} s, download {time.time() - t1:.1f} s", flush=True)
            del left[name]
        if not left:
            break
        polls += 1
        if polls % 4 == 0:
            try:
                jobs = {j["name"]: j for j in api(f"/actions/runs/{run}/jobs?per_page=100&filter=latest").get("jobs", [])}
            except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError):
                jobs = {}
            done = [n for n, job in left.items() if jobs.get(job, {}).get("status") == "completed"]
            if done:
                time.sleep(3)  # an upload that finished just now: one more listing
                have = {a["name"] for a in api(f"/actions/runs/{run}/artifacts?per_page=100").get("artifacts", [])}
                for n in done:
                    if n not in have:
                        raise SystemExit(f"artifacts: job '{left[n]}' ended ({jobs[left[n]].get('conclusion')}) without {n}")
        time.sleep(3 if time.time() - t0 < 120 else 6)


def main(argv: list[str]) -> None:
    if len(argv) < 2 or argv[0] != "wait":
        raise SystemExit(__doc__)
    dest = Path(argv[1])
    want, timeout = {}, 900.0
    i = 2
    while i < len(argv):
        if argv[i] == "--producer" and i + 1 < len(argv):
            job, _, name = argv[i + 1].rpartition("=")
            if not job or not NAME.fullmatch(name):
                raise SystemExit("artifacts: --producer <job name>=<artifact name>")
            want[name] = job
            i += 2
        elif argv[i] == "--timeout" and i + 1 < len(argv):
            timeout = float(argv[i + 1])
            i += 2
        else:
            raise SystemExit(__doc__)
    if not want:
        raise SystemExit(__doc__)
    wait(dest, want, timeout)


if __name__ == "__main__":
    main(sys.argv[1:])
