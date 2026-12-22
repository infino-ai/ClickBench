#!/bin/bash
# How ClickHouse answers each ClickBench query: run after clickhouse/benchmark.sh
# on the same machine, with the data loaded.
#
#   clickhouse-diagnose.sh <ClickBench checkout> <out dir>
#
# For each query N (0-based) writes <out>/q<N>.explain (EXPLAIN indexes = 1,
# actions = 1) and one line per variant to <out>/runs.tsv:
#
#   query  variant  best_hot_s  SelectedParts  SelectedMarks  SelectedRows
#   QueryConditionCacheHits  ReadCompressedBytes  OSReadBytes  error
#
# Variants: "default", then one per setting turned off. Each variant runs the
# query four times on the warm server; the first warms it, best_hot_s is the
# fastest of the other three, and the counters are those of the fastest run.
# A setting the server does not know shows up in the error column.
# clickhouse-findings.py turns the files into a table.
set -uo pipefail

ch=$(cd "$1/clickhouse" && pwd)
out=$(mkdir -p "$2" && cd "$2" && pwd)
cd "$ch"

./start >/dev/null 2>&1 || true
for _ in $(seq 1 300); do ./check >/dev/null 2>&1 && break; sleep 1; done

clickhouse-client --query "SELECT version()" > "$out/version.txt"
clickhouse-client --query "SELECT name, value, changed FROM system.settings WHERE name IN \
    ('use_query_condition_cache', 'optimize_use_implicit_projections', \
     'query_plan_optimize_lazy_materialization', 'use_skip_indexes_for_top_k', \
     'use_top_k_dynamic_filtering', 'optimize_aggregation_in_order') FORMAT TSV" > "$out/settings.tsv"

variants=(default use_query_condition_cache optimize_use_implicit_projections
          query_plan_optimize_lazy_materialization)
printf 'query\tvariant\tbest_hot_s\tSelectedParts\tSelectedMarks\tSelectedRows\tQueryConditionCacheHits\tReadCompressedBytes\tOSReadBytes\terror\n' > "$out/runs.tsv"

n=0
while IFS= read -r query || [ -n "$query" ]; do
    [ -z "$query" ] && continue
    q=${query%;}
    clickhouse-client --query "EXPLAIN indexes = 1, actions = 1 $q" > "$out/q$n.explain" 2>&1
    for v in "${variants[@]}"; do
        opt=()
        [ "$v" != default ] && opt=("--$v=0")
        err=""
        for t in 0 1 2 3; do
            if ! e=$(clickhouse-client "${opt[@]}" --query_id "d-q$n-$v-$t" --query "$q" --format=Null 2>&1); then
                err=$(printf '%s' "$e" | head -1 | tr '\t\n' '  ')
                break
            fi
        done
        if [ -n "$err" ]; then
            printf '%s\t%s\t\t\t\t\t\t\t\t%s\n' "$n" "$v" "$err" >> "$out/runs.tsv"
            continue
        fi
        clickhouse-client --query "SYSTEM FLUSH LOGS"
        clickhouse-client --query "
            SELECT $n, '$v', dateDiff('microsecond', query_start_time_microseconds, event_time_microseconds) / 1e6,
                   ProfileEvents['SelectedParts'], ProfileEvents['SelectedMarks'],
                   ProfileEvents['SelectedRows'], ProfileEvents['QueryConditionCacheHits'],
                   ProfileEvents['ReadCompressedBytes'], ProfileEvents['OSReadBytes'], ''
            FROM system.query_log
            WHERE type = 'QueryFinish' AND query_id IN ('d-q$n-$v-1', 'd-q$n-$v-2', 'd-q$n-$v-3')
            ORDER BY 3 LIMIT 1 FORMAT TSV" >> "$out/runs.tsv"
    done
    n=$((n + 1))
done < queries.sql

./stop >/dev/null 2>&1 || true
echo "clickhouse-diagnose: $n queries"
