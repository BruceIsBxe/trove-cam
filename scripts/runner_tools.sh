#!/usr/bin/env bash
# Installs the clip render job's tools (render.yml) from Ubuntu's archive and PyPI, through a tool cache.
#
#   runner_tools.sh age      the age binary only (render.yml needs it first, to open the payload)
#   runner_tools.sh render   ffmpeg, Mesa EGL/GL, Xvfb + xauth, and the pinned Python packages (pip and apt in parallel)
#
# $TOOL_CACHE (default ~/tool-cache, an actions/cache keyed on the runner image version + this file) holds only public
# packages: the .deb files apt downloaded for each set on that exact image, and the Python wheels. A warm run installs
# exactly those files (dpkg -i / pip --no-index) with no apt-get update and no download; when anything there is missing
# or does not install, it falls back to the plain apt-get / pip install and refreshes that part of the cache.
# The packages and pins are the same as before the cache (2026-12-02); change them here and the cache key changes too.
# PRIVACY: nothing from a job ever goes into this cache. This script prints package counts and stage words only.
set -euo pipefail

CACHE="${TOOL_CACHE:-$HOME/tool-cache}"
TMPD="${RUNNER_TEMP:-/tmp}"
APT_AGE=(age)
APT_RENDER=(ffmpeg libegl1 libgl1 libegl-mesa0 libgl1-mesa-dri libglx-mesa0 xvfb xauth)
PIP_RENDER=(numpy==2.1.3 pillow==11.0.0 imageio-ffmpeg==0.5.1 moderngl==5.13.0 glcontext==3.1.0)
APT_OPTS=(-o Acquire::Retries=3 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30)
export DEBIAN_FRONTEND=noninteractive

installed() {  # every named package is fully installed
  local p
  for p in "$@"; do
    [ "$(dpkg-query -W -f='${db:Status-Abbrev}' "$p" 2>/dev/null)" = "ii " ] || return 1
  done
}

apt_update() {  # once per job
  [ -e "$TMPD/trove-apt-updated" ] && return 0
  local i
  for i in 1 2; do
    if sudo apt-get "${APT_OPTS[@]}" update -q > /dev/null; then
      touch "$TMPD/trove-apt-updated"
      return 0
    fi
    echo "apt-get update: try $i failed"
  done
  return 1
}

apt_set() {  # apt_set <set> <packages...>
  local set="$1"; shift
  local dir="$CACHE/apt/$set" arch="/var/cache/apt/trove-$set" n
  if [ -f "$dir/complete" ]; then
    n=$(find "$dir" -maxdepth 1 -name '*.deb' | wc -l)
    if { [ "$n" -eq 0 ] || sudo DEBIAN_FRONTEND=noninteractive dpkg -i "$dir"/*.deb > "$TMPD/trove-dpkg-$set.log" 2>&1; } && installed "$@"; then
      echo "$set: $n packages from the tool cache"
      return 0
    fi
    echo "$set: the cached packages did not install, using apt"
    rm -rf "$dir"
  fi
  apt_update
  # A fresh archive directory, so it ends up with every .deb this install needed (and only those).
  sudo rm -rf "$arch"
  sudo mkdir -p "$arch/partial"
  sudo chown _apt:root "$arch/partial" 2>/dev/null || true
  sudo DEBIAN_FRONTEND=noninteractive apt-get "${APT_OPTS[@]}" -o Dir::Cache::archives="$arch" -o APT::Keep-Downloaded-Packages=true \
    install -y -q --no-install-recommends "$@" > /dev/null
  installed "$@"
  mkdir -p "$dir"
  find "$arch" -maxdepth 1 -name '*.deb' -exec cp -t "$dir" {} +
  sudo rm -rf "$arch"
  touch "$dir/complete"
  echo "$set: $(find "$dir" -maxdepth 1 -name '*.deb' | wc -l) packages from apt"
}

pip_set() {  # pip_set <pins...>
  local dir="$CACHE/wheels"
  local pip=(python3 -m pip -q --disable-pip-version-check)
  if [ -d "$dir" ] && "${pip[@]}" install --no-index --find-links "$dir" "$@" > /dev/null 2>&1; then
    echo "python: packages from the tool cache"
    return 0
  fi
  rm -rf "$dir"
  # Wheels for the pins and their dependencies (built once if PyPI has none), then installed from them offline.
  "${pip[@]}" wheel -w "$dir" "$@"
  "${pip[@]}" install --no-index --find-links "$dir" "$@"
  echo "python: packages from PyPI"
}

case "${1:-}" in
  age)
    apt_set age "${APT_AGE[@]}"
    ;;
  render)
    # man-db's index rebuild only slows dpkg down on a throwaway runner
    sudo rm -f /var/lib/man-db/auto-update
    pip_set "${PIP_RENDER[@]}" > "$TMPD/trove-pip.log" 2>&1 &
    pip_pid=$!
    apt_set render "${APT_RENDER[@]}"
    if ! wait "$pip_pid"; then
      tail -n 5 "$TMPD/trove-pip.log"
      echo "python packages failed"
      exit 1
    fi
    cat "$TMPD/trove-pip.log"
    ;;
  *)
    echo "usage: runner_tools.sh age|render"
    exit 2
    ;;
esac
