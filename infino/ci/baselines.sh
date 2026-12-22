#!/bin/bash
# Fetch the latest published ClickBench results for one machine from upstream.
#
#   baselines.sh <machine> <out dir> <system>...
#
# For each system (a directory of ClickHouse/ClickBench, e.g. clickhouse, duckdb, infino) copies
# the newest <system>/results/<date>/<machine>.json on upstream main to <out dir>/<system>.json and
# prints "<system> <path>". A system with no result for the machine is reported and skipped.
set -euo pipefail

machine=${1:?machine}
out=${2:?out dir}
shift 2
[ $# -gt 0 ] || { echo "usage: baselines.sh <machine> <out dir> <system>..." >&2; exit 2; }

upstream=${UPSTREAM_REPO:-https://github.com/ClickHouse/ClickBench.git}
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
git clone -q --depth 1 --filter=blob:none --sparse "$upstream" "$tmp/cb"
git -C "$tmp/cb" sparse-checkout set --no-cone $(printf '/%s/results/\n' "$@")

mkdir -p "$out"
for system in "$@"; do
    latest=$(cd "$tmp/cb" && ls -d "$system"/results/*/"$machine".json 2>/dev/null | sort | tail -1 || true)
    if [ -z "$latest" ]; then
        echo "::warning::no published ${system} result for ${machine}" >&2
        continue
    fi
    cp "$tmp/cb/$latest" "$out/$system.json"
    echo "$system $latest"
done
