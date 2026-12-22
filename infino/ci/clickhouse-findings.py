#!/usr/bin/env python3
"""Summarize clickhouse-diagnose.sh output as a Markdown table, one row per query.

    clickhouse-findings.py <diagnose dir> [--md out.md]

Per query it shows: ClickHouse's best hot time; the marks and rows it read
against the table's total; its query-condition-cache hits; and how many times
slower the query gets with each setting turned off (×1.00 = no effect). The
last column lists the setting whose removal costs most, when it costs ×1.5 or
more: a first guess at the mechanism, to confirm in q<N>.explain.
"""

import argparse
import csv
import os

VARIANTS = ["use_query_condition_cache", "optimize_use_implicit_projections",
            "query_plan_optimize_lazy_materialization"]
SHORT = {"use_query_condition_cache": "condition cache",
         "optimize_use_implicit_projections": "implicit projections",
         "query_plan_optimize_lazy_materialization": "lazy materialization"}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dir")
    ap.add_argument("--md")
    a = ap.parse_args()

    runs = {}
    with open(os.path.join(a.dir, "runs.tsv"), newline="") as f:
        for r in csv.DictReader(f, delimiter="\t"):
            runs.setdefault(int(r["query"]), {})[r["variant"]] = r
    version = open(os.path.join(a.dir, "version.txt")).read().strip()
    total_marks = max((float(v["default"]["SelectedMarks"] or 0) for v in runs.values() if "default" in v), default=0)

    def f(x):
        try:
            return float(x)
        except (TypeError, ValueError):
            return None

    L = [f"ClickHouse {version}. Hot = best of three warm runs. Marks are 8,192-row granules; "
         f"the largest count any query selected is {total_marks:,.0f}.", "",
         "| Q | hot s | marks read | rows read | cond. cache hits | "
         + " | ".join(f"× without {SHORT[v]}" for v in VARIANTS) + " | likely mechanism |",
         "|" + "---|" * (6 + len(VARIANTS))]
    for q in sorted(runs):
        d = runs[q].get("default", {})
        hot = f(d.get("best_hot_s"))
        cells = [f"Q{q}", "–" if hot is None else f"{hot:.4f}",
                 f"{f(d.get('SelectedMarks')) or 0:,.0f}", f"{f(d.get('SelectedRows')) or 0:,.0f}",
                 f"{f(d.get('QueryConditionCacheHits')) or 0:,.0f}"]
        worst, worst_x = None, 1.0
        for v in VARIANTS:
            r = runs[q].get(v, {})
            t = f(r.get("best_hot_s"))
            if r.get("error"):
                cells.append("error")
            elif t is None or hot is None:
                cells.append("–")
            else:
                x = (0.001 + t) / (0.001 + hot)
                cells.append(f"×{x:.2f}")
                if x > worst_x:
                    worst, worst_x = v, x
        cells.append(SHORT[worst] if worst and worst_x >= 1.5 else "")
        L.append("| " + " | ".join(cells) + " |")
    md = "\n".join(L) + "\n"
    if a.md:
        open(a.md, "w").write(md)
    print(md)


if __name__ == "__main__":
    main()
