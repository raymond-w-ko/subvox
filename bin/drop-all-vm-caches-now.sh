#!/usr/bin/env bash
# Flush dirty pages, then drop the page cache, dentries, and inodes (Linux only).
set -euo pipefail

if [[ ! -e /proc/sys/vm/drop_caches ]]; then
  echo "error: /proc/sys/vm/drop_caches not found (Linux only)" >&2
  exit 1
fi

sudo sh -c 'sync; echo 3 > /proc/sys/vm/drop_caches'
