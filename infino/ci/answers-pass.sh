#!/bin/bash
# Run every query of one system once more, after its benchmark, and keep each
# full result as CSV (no header), for checking answers with answers.py.
#
#   answers-pass.sh <system dir> <out dir>
#
# Writes <out>/q<N>.csv per query (N 0-based, as in the report), or
# <out>/q<N>.err when the query failed. The benchmark's driver stops the
# server when it is done, so this starts it, runs the queries warm, and stops it.
# Supported systems: infino, clickhouse.
set -uo pipefail

dir=$(cd "$1" && pwd)
out=$(mkdir -p "$2" && cd "$2" && pwd)
system=$(basename "$dir")
cd "$dir"

case "$system" in
    infino)     run() { ./bench/target/release/clickbench-infino answer; } ;;
    clickhouse) run() { clickhouse-client --format=CSV; } ;;
    *) echo "answers-pass: no answer command for $system" >&2; exit 2 ;;
esac

./start >/dev/null 2>&1 || true
for _ in $(seq 1 300); do ./check >/dev/null 2>&1 && break; sleep 1; done

n=0
while IFS= read -r query || [ -n "$query" ]; do
    [ -z "$query" ] && continue
    if ! printf '%s\n' "$query" | run > "$out/q$n.csv" 2> "$out/q$n.err"; then
        rm -f "$out/q$n.csv"
    else
        rm -f "$out/q$n.err"
    fi
    n=$((n + 1))
done < queries.sql

./stop >/dev/null 2>&1 || true
echo "answers-pass: $system, $n queries, $(ls "$out"/*.csv 2>/dev/null | wc -l) answered"
