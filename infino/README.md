# infino

[Infino](https://github.com/infino-ai/infino) is a fast retrieval engine that
runs SQL, full-text (BM25), and vector search over a single copy of your data
on object storage. Data lives as spec-compliant Parquet on S3, Azure, GCS, or
local disk, with snapshot-isolated reads and atomic commits, so anything that
reads Parquet can read it too. ClickBench exercises only the SQL path.

infino stores each table as a superfile: a valid Parquet file with its search
indexes embedded alongside the columns, so the same bytes answer SQL, keyword,
and vector queries. For ClickBench it ingests the hits data into a superfile
table, then runs as a **persistent server**, the same way the harness measures
other daemon engines: `./start` opens the table once and holds it warm behind a
unix socket, and each `./query` is a thin client. The shared driver restarts the
server before each query's cold try (`BENCH_RESTARTABLE=yes`), so try 1 is cold
and tries 2/3 hit the warm server.

`./load` decodes the parquet on every core and bulk-loads it with the crate's
`hydrate`, which writes superfiles of about 1.8M rows each straight from the
decoded batches. There is no compaction pass after the load.

The whole harness is one small Rust binary (`bench/`) that depends only on the
`infino` engine. No Python, no per-query tuning, one schema for all 43
queries, so `tuned=no`.

## Build

```sh
./install        # installs rustup if absent, then cargo build --release
```

The release build is portable (no `-C target-cpu`). On this branch the engine is
built from git: `INFINO_REPO` (a GitHub `owner/name`, default `infino-ai/infino`)
at `INFINO_BRANCH` (default `main`), so any branch of any fork can be measured.
`install` moves `Cargo.lock` to the branch's latest commit before building and
logs the commit it built, so each run measures the current code.
LTO is sized to the machine by `install`: fat LTO + `codegen-units = 1` at
>= 12 GiB RAM (its single-pass link peaks ~7.6 GB), thin LTO below so the small
VMs still build. Reads use strong consistency, so a query issued right after
load sees every ingested row.

## Run (automated ClickBench flow)

```sh
./benchmark.sh   # download -> load -> start server -> per-query 3-try sweep
```

## Compare a branch in CI

The `infino ClickBench` workflow (`.github/workflows/infino-clickbench.yml`) runs
`run-on-ec2.sh` for any fork and branch of the engine, then compares the timings
with the newest ClickHouse results upstream publishes for the same
machine, and with the published infino release:

```sh
gh workflow run infino-clickbench.yml --repo infino-ai/ClickBench \
    -f infino_repo=<owner>/infino -f infino_branch=<branch> -f machine=c6a.4xlarge
```

The run's summary page carries the report: a headline, a summary per system,
the queries with the most seconds to win back, results per query category
(`ci/query-categories.json`) and every query. The `report` artifact holds
`report.md` and `report.json` (per-query tries, SQL, categories and ratios, for
tools and agents); the `results` artifact holds the raw `log` and `result.csv`.
After the timed run, the VM runs every query once more and keeps its full
result (`ci/answers-pass.sh`). The report checks infino's answers against
ClickHouse's, kept in `ci/answers/clickhouse/`, with `ci/answers.py`.
Reviewed differences go in `ci/answers/known.json`, each with its reason:
rows tied on the sort key, `LIMIT` without `ORDER BY`, and three queries where
ClickHouse's answer differs for a reason that is not a bug in infino. On those
three, infino is checked against its own reviewed answers in
`ci/answers/infino/`:
- Q3: ClickHouse's `AVG` of an Int64 column overflows;
- Q27: `length()` counts bytes in ClickHouse and characters in infino;
- Q28: regex `.` matches a newline in ClickHouse.

`-f system=clickhouse` runs upstream's `clickhouse/` setup on the same kind
of VM instead. Its answers become that reference, and the run's summary shows
how ClickHouse answers each query: marks and rows read, query-condition-cache
hits, and how much slower the query gets with each optimization turned off
(`ci/clickhouse-diagnose.sh`, `ci/clickhouse-findings.py`).

`ci/report.py` renders the same report from any run directory locally.

## Run on a fresh EC2 VM, results to your own S3

```sh
RESULTS_S3=s3://<bucket>/clickbench INSTANCE_PROFILE=<profile> \
    INFINO_REPO=<owner>/infino INFINO_BRANCH=<branch> ./run-on-ec2.sh
```

Same machine setup as the repository's `run-benchmark.sh` (default
c6a.4xlarge, 500 GB gp2), but the log and `result.csv` go to your S3 prefix
instead of the public results sink. See the header of `run-on-ec2.sh` for the
options.

## Run manually (e.g. a 10M subset)

```sh
# Fetch N partitions instead of the full single file:
seq 0 10 | xargs -P11 -I{} wget -q --continue \
  https://datasets.clickhouse.com/hits_compatible/athena_partitioned/hits_{}.parquet

INFINO_SRC="hits_*.parquet" INFINO_MAX_ROWS=10000000 ./load   # ingest once
./start                                                       # launch the server
printf '%s\n' "SELECT COUNT(*) FROM hits" | ./query           # result table + seconds
./stop                                                        # shut the server down
```

## Server protocol

`serve` opens the table once and answers one query per connection on
`INFINO_SOCK` (default `./infino.sock`). Timing wraps `query_sql` only, so the
socket round-trip is never counted. `./query` sends stdin to the server and
prints the query result as a text table to stdout (a bounded preview: up to
1000 rows and `CLICKBENCH_OUTPUT_LIMIT` bytes, so a huge result cannot blow up)
and the elapsed seconds to stderr (the ClickBench query-script contract). The
result on stdout is also what the online playground shows the user. `./check`
pings the server so the driver can detect it coming up and going down.

## Environment

| var | default | meaning |
|---|---|---|
| `INFINO_URI` | `./data` | backend: local path, `az://…`, `s3://…` |
| `INFINO_SRC` | `hits.parquet` | glob for source parquet |
| `INFINO_MAX_ROWS` | all | cap total ingested rows (e.g. `10000000`); row groups decode in parallel, so these are not the first N rows of the source |
| `INFINO_SOCK` | `./infino.sock` | unix socket the server listens on |
| `INFINO_CACHE_DIR` | `./cache` | disk cache so warm tries reuse cached column chunks |
| `INFINO_CACHE_BUDGET` | 24 GiB (`config.sh`) | disk-cache budget in bytes, above the ~10 GB dataset so it stays resident |
| `INFINO_STORAGE_*` | — | passed as `storage_options` (e.g. `INFINO_STORAGE_AZURE_STORAGE_ACCOUNT_NAME`) |

## Type handling

infino queries its own table rather than an external parquet view, so the two
adjustments the `datafusion` variant does inline at query time are done here at
ingest (`bench/src/main.rs`):

- `EventDate` (integer day count) → `DATE`, so date-range predicates work
  without per-query casts.
- Text columns (Parquet `BYTE_ARRAY`/binary) → UTF-8, so `LIKE`,
  `REGEXP_REPLACE`, and `length` operate on strings.

`EventTime` keeps its native integer type; the queries wrap it in
`to_timestamp_seconds(...)`, so `queries.sql` is identical to the `datafusion`
variant's. Every table carries an auto-generated `_id` column, so query 24
(`SELECT *`) returns it as an extra trailing column.
