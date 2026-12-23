#!/usr/bin/env python3
"""Check one system's ClickBench answers against a reference system's.

    answers.py --got <dir of q<N>.csv> --want <dir of q<N>.csv> \
               [--queries ../queries.sql] [--known known.json] [--json out.json]

Both directories hold one headerless CSV per query, as answers-pass.sh writes
them (N is 0-based). A query matches when its rows match:

- in order when its SQL has ORDER BY, as a multiset otherwise;
- cell by cell: numbers within --rel (default 1e-9) relative or 1e-9 absolute,
  everything else as text; a `YYYY-MM-DD HH:MM:SS` cell equals the integer
  number of seconds since the epoch it names (UTC), since one engine may keep
  a timestamp column as integer seconds;
- if known.json gives the query a "sort" list (0-based column indexes of the
  ORDER BY keys): rows tied on those columns may come in any order, and the
  first and last runs of ties (cut by an OFFSET or a LIMIT) may hold different
  rows, as long as both systems have as many;
- if known.json gives the query a "drop_got" list, those columns of the
  checked system's rows are dropped first (a column the reference lacks).

known.json can also mark a query "accept" with a "reason": its difference is
reviewed and expected, and it counts as matching (use it only where any answer
is valid). Where the reference system is wrong or uses other semantics, mark the
query "self" instead: it is compared with --self (infino main's own reviewed
answers) rather than with the reference, so a regression still shows. An entry
may set its own "rel". Every entry carries a "reason". Prints one line per query
and a summary; exits 1 if any query does not match.
"""

import argparse
import csv
import datetime as dt
import json
import math
import os
import re
import sys

TS = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$")


def read(path):
    with open(path, newline="") as f:
        return [row for row in csv.reader(f)]


def as_number(s):
    if TS.match(s):
        return dt.datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc).timestamp()
    try:
        return float(s)
    except ValueError:
        return None


def cell_eq(a, b, rel):
    if a == b:
        return True
    x, y = as_number(a), as_number(b)
    if x is None or y is None:
        return False
    if math.isnan(x) and math.isnan(y):
        return True
    return abs(x - y) <= max(1e-9, rel * max(abs(x), abs(y)))


def row_eq(r, s, rel):
    return len(r) == len(s) and all(cell_eq(a, b, rel) for a, b in zip(r, s))


def multiset_eq(got, want, rel):
    """Rows match as a multiset. Exact text first, then a tolerant pairing."""
    if len(got) != len(want):
        return False
    if sorted(map(tuple, got)) == sorted(map(tuple, want)):
        return True
    left = list(want)
    for r in got:
        for i, s in enumerate(left):
            if row_eq(r, s, rel):
                del left[i]
                break
        else:
            return False
    return True


def runs(rows, sort_cols, rel):
    """Consecutive rows with equal sort keys, as (key, rows) pairs."""
    out = []
    for r in rows:
        k = [r[i] for i in sort_cols]
        if out and all(cell_eq(a, b, rel) for a, b in zip(k, out[-1][0])):
            out[-1][1].append(r)
        else:
            out.append((k, [r]))
    return out


def compare_runs(got, want, sort_cols, rel):
    """Rows tied on the sort key may come in any order; the first and last run of
    ties may hold different rows (the window cut them), as long as they hold as many."""
    g, w = runs(got, sort_cols, rel), runs(want, sort_cols, rel)
    if len(g) != len(w):
        return f"{len(g)} runs of equal sort keys, want {len(w)}"
    for i, ((gk, gr), (wk, wr)) in enumerate(zip(g, w)):
        if not row_eq(gk, wk, rel) or len(gr) != len(wr):
            return f"run {i}: key {gk} x{len(gr)}, want {wk} x{len(wr)}"
        if 0 < i < len(w) - 1 and not multiset_eq(gr, wr, rel):
            return f"run {i} (key {wk}): rows differ"
    return None


def compare(got, want, ordered, sort_cols, rel, drop=()):
    if drop:
        got = [[c for i, c in enumerate(r) if i not in drop] for r in got]
    if len(got) != len(want):
        return f"{len(got)} rows, want {len(want)}"
    if not ordered:
        return None if multiset_eq(got, want, rel) else "rows differ (unordered)"
    if sort_cols and want:
        return compare_runs(got, want, sort_cols, rel)
    for i, (r, s) in enumerate(zip(got, want)):
        if not row_eq(r, s, rel):
            return f"row {i}: {r[:6]} want {s[:6]}"
    return None


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--got", required=True)
    ap.add_argument("--want", required=True)
    ap.add_argument("--queries", default=os.path.join(here, "..", "queries.sql"))
    ap.add_argument("--known", default=os.path.join(here, "answers", "known.json"))
    ap.add_argument("--self", default=os.path.join(here, "answers", "infino"))
    ap.add_argument("--rel", type=float, default=1e-9)
    ap.add_argument("--json")
    a = ap.parse_args()

    queries = [l for l in open(a.queries).read().splitlines() if l.strip()]
    known = json.load(open(a.known)) if os.path.exists(a.known) else {}
    out = []
    for n, sql in enumerate(queries):
        k = known.get(f"q{n}", {})
        ref = a.self if k.get("self") else a.want
        g, w = os.path.join(a.got, f"q{n}.csv"), os.path.join(ref, f"q{n}.csv")
        if not os.path.exists(w):
            status, detail = "no-reference", ""
        elif not os.path.exists(g):
            err = os.path.join(a.got, f"q{n}.err")
            status = "failed"
            detail = open(err).read().strip().splitlines()[0][:200] if os.path.exists(err) else "no answer"
        else:
            ordered = re.search(r"\border\s+by\b", sql, re.I) is not None
            diff = compare(read(g), read(w), ordered, k.get("sort"), k.get("rel", a.rel), set(k.get("drop_got", [])))
            status, detail = ("match", "") if diff is None else ("differs", diff)
            if status == "match" and k.get("self"):
                status = "match-self"
        if status == "differs" and k.get("accept"):
            status, detail = "accepted", k.get("reason", "")
        out.append({"query": n, "status": status, "detail": detail})
        print(f"Q{n:<2} {status:12} {detail}")

    ok = sum(1 for r in out if r["status"] in ("match", "match-self", "accepted"))
    checked = sum(1 for r in out if r["status"] != "no-reference")
    summary = {"matching": ok, "checked": checked, "total": len(out), "queries": out}
    print(f"answers: {ok}/{checked} match" + (f" ({len(out) - checked} without a reference)" if checked < len(out) else ""))
    if a.json:
        json.dump(summary, open(a.json, "w"), indent=1)
    sys.exit(0 if ok == checked else 1)


if __name__ == "__main__":
    main()
