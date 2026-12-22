#!/usr/bin/env python3
"""Compare one infino ClickBench run with published results on the same machine.

    report.py --run <dir with log and result.csv> \
              --baseline ClickHouse=<results json> [--baseline <label>=<results json> ...] \
              [--previous <published infino results json>] \
              --md report.md --json report.json

Writes a Markdown report for people (headline first, details below) and a JSON
report for agents, both from one data model so they never disagree.

Times: cold = try 1 (fresh server, page cache dropped), hot = the faster of
tries 2 and 3. Every ratio is infino / other with ClickBench's 10 ms smoothing,
(0.01 + infino) / (0.01 + other): below x1 infino is faster, above x1 slower.
An aggregate ratio is the geometric mean over the queries both sides answered.
"Behind" is infino's hot time minus the best hot time of the baselines (with one
baseline, the target), the seconds a fix to that query could win back.

Optional context from the environment: RUN_URL, INFINO_REPO, INFINO_BRANCH,
MACHINE, ARTIFACT_HINT.
"""

import argparse
import csv
import json
import math
import os
import re
import sys
from collections import OrderedDict

SMOOTH = 0.01
NOTABLE = 1.10  # a ratio this far from x1 counts as a real move against the previous run
TOP = 10
HERE = os.path.dirname(os.path.abspath(__file__))


# --- inputs ----------------------------------------------------------------------------------


def load_run(run_dir):
    tries = {}
    with open(os.path.join(run_dir, "result.csv")) as f:
        for num, attempt, secs in csv.reader(f):
            q = int(num) - 1
            tries.setdefault(q, [None, None, None])[int(attempt) - 1] = (
                None if secs in ("null", "") else float(secs)
            )
    log = open(os.path.join(run_dir, "log"), errors="replace").read()

    def field(name, conv=float):
        m = re.search(rf"^{name}: *(\S+)", log, re.M)
        if not m or m.group(1) == "null":
            return None
        try:
            return conv(m.group(1))
        except ValueError:
            return None

    commit = None
    m = re.search(r'^infino source: "git\+(\S+?)\?branch=(\S+?)#([0-9a-f]+)"', log, re.M)
    if m:
        commit = {"url": m.group(1), "branch": m.group(2), "sha": m.group(3)}
    n = max(tries) + 1 if tries else 0
    return {
        "label": "infino",
        "date": None,
        "result": [tries.get(i, [None, None, None]) for i in range(n)],
        "load_time": field("Load time"),
        "data_size": field("Data size", int),
        "total_time": field("Total time"),
        "commit": commit,
    }


def load_published(label, path):
    r = json.load(open(path))
    return {
        "label": label,
        "system": r.get("system"),
        "date": r.get("date"),
        "machine": r.get("machine"),
        "result": r["result"],
        "load_time": r.get("load_time"),
        "data_size": r.get("data_size"),
        "path": path,
    }


# --- measures --------------------------------------------------------------------------------


def cold(s, q):
    r = s["result"][q] if q < len(s["result"]) else []
    return r[0] if r else None


def hot(s, q):
    r = s["result"][q] if q < len(s["result"]) else []
    vs = [v for v in r[1:] if v is not None]
    return min(vs) if vs else None


def ratio(x, y):
    return None if x is None or y is None else (SMOOTH + x) / (SMOOTH + y)


def geomean(xs):
    xs = [x for x in xs if x is not None]
    return math.exp(sum(map(math.log, xs)) / len(xs)) if xs else None


def total(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) if xs else None


# --- formatting ------------------------------------------------------------------------------


def fx(r):
    return "–" if r is None else f"×{r:.2f}"


def fs(v, digits=3):
    return "–" if v is None else f"{v:.{digits}f}"


def gb(b):
    return "–" if b is None else f"{b / 1e9:.1f} GB"


def mark(r):
    """A ratio with a cue for the eye: bold when infino is 2x or more behind."""
    if r is None:
        return "–"
    s = fx(r)
    return f"**{s}**" if r >= 2 else s


def short_sql(sql, n=110):
    sql = re.sub(r"\s+", " ", sql).strip()
    return sql if len(sql) <= n else sql[: n - 1] + "…"


def md_escape(s):
    return s.replace("|", "\\|")


# --- the model -------------------------------------------------------------------------------


def build(run, baselines, previous, queries, cats):
    nq = len(queries)
    cat_of = {c["id"]: c for c in cats["queries"]}
    names = [b["label"] for b in baselines]

    def best_other(q, f):
        vs = [f(b, q) for b in baselines if f(b, q) is not None]
        return min(vs) if vs else None

    rows = []
    for q in range(nq):
        c = cat_of.get(q, {"category": "uncategorized", "tags": []})
        row = OrderedDict(
            id=q,
            category=c["category"],
            tags=c["tags"],
            sql=queries[q],
            infino={"tries": run["result"][q] if q < len(run["result"]) else [None] * 3,
                    "cold": cold(run, q), "hot": hot(run, q)},
        )
        for b in baselines:
            row[b["label"]] = {"cold": cold(b, q), "hot": hot(b, q),
                               "cold_ratio": ratio(cold(run, q), cold(b, q)),
                               "hot_ratio": ratio(hot(run, q), hot(b, q))}
        bh, bc = best_other(q, hot), best_other(q, cold)
        row["best_hot"] = bh
        row["best_cold"] = bc
        row["hot_ratio_vs_best"] = ratio(hot(run, q), bh)
        row["cold_ratio_vs_best"] = ratio(cold(run, q), bc)
        row["hot_behind_s"] = None if hot(run, q) is None or bh is None else hot(run, q) - bh
        row["cold_behind_s"] = None if cold(run, q) is None or bc is None else cold(run, q) - bc
        row["cold_penalty_s"] = (None if cold(run, q) is None or hot(run, q) is None
                                 else cold(run, q) - hot(run, q))
        if previous:
            row["previous"] = {"cold": cold(previous, q), "hot": hot(previous, q),
                               "hot_ratio": ratio(hot(run, q), hot(previous, q)),
                               "cold_ratio": ratio(cold(run, q), cold(previous, q))}
        row["failed"] = hot(run, q) is None
        rows.append(row)

    def summary_of(s, is_run=False):
        out = OrderedDict(label=s["label"], date=s.get("date"),
                          answered=sum(1 for q in range(nq) if hot(s, q) is not None),
                          load_time_s=s.get("load_time"), data_size_bytes=s.get("data_size"),
                          cold_sum_s=total(cold(s, q) for q in range(nq)),
                          hot_sum_s=total(hot(s, q) for q in range(nq)))
        for b in baselines:
            out[f"cold_vs_{b['label']}"] = geomean(ratio(cold(s, q), cold(b, q)) for q in range(nq))
            out[f"hot_vs_{b['label']}"] = geomean(ratio(hot(s, q), hot(b, q)) for q in range(nq))
        return out

    systems = [summary_of(run, True)] + [summary_of(b) for b in baselines]
    if previous:
        systems.append(summary_of(previous))

    # ClickBench-style relative score over infino and the baselines only: each query's time over
    # the best of the set, geometric mean. 1.00 would mean fastest on every query.
    pool = [run] + baselines
    score = {}
    for s in pool:
        for kind, f in (("cold", cold), ("hot", hot)):
            rs = []
            for q in range(nq):
                vs = [f(p, q) for p in pool if f(p, q) is not None]
                if f(s, q) is not None and vs:
                    rs.append(ratio(f(s, q), min(vs)))
            score.setdefault(s["label"], {})[kind] = geomean(rs)

    categories = []
    for cat, desc in cats["categories"].items():
        qs = [r for r in rows if r["category"] == cat]
        if not qs:
            continue
        entry = OrderedDict(category=cat, description=desc, queries=[r["id"] for r in qs])
        entry["infino_hot_sum_s"] = total(r["infino"]["hot"] for r in qs)
        entry["infino_cold_sum_s"] = total(r["infino"]["cold"] for r in qs)
        for b in names:
            entry[f"{b}_hot_sum_s"] = total(r[b]["hot"] for r in qs)
            entry[f"hot_vs_{b}"] = geomean(r[b]["hot_ratio"] for r in qs)
            entry[f"cold_vs_{b}"] = geomean(r[b]["cold_ratio"] for r in qs)
        entry["hot_behind_s"] = total(max(0.0, r["hot_behind_s"]) for r in qs
                                      if r["hot_behind_s"] is not None)
        if previous:
            entry["hot_vs_previous"] = geomean(r["previous"]["hot_ratio"] for r in qs)
        worst = max((r for r in qs if r["hot_ratio_vs_best"] is not None),
                    key=lambda r: r["hot_ratio_vs_best"], default=None)
        entry["worst_query"] = worst["id"] if worst else None
        entry["worst_hot_ratio_vs_best"] = worst["hot_ratio_vs_best"] if worst else None
        categories.append(entry)
    categories.sort(key=lambda e: -(e["hot_behind_s"] or 0))

    tags = []
    for tag, desc in cats["tags"].items():
        qs = [r for r in rows if tag in r["tags"]]
        if qs:
            tags.append(OrderedDict(tag=tag, description=desc, queries=[r["id"] for r in qs],
                                    hot_vs_best=geomean(r["hot_ratio_vs_best"] for r in qs),
                                    hot_behind_s=total(max(0.0, r["hot_behind_s"]) for r in qs
                                                       if r["hot_behind_s"] is not None)))

    answered = [r for r in rows if r["hot_behind_s"] is not None]
    improve = OrderedDict(
        by_hot_seconds_behind=[r["id"] for r in sorted(answered, key=lambda r: -r["hot_behind_s"])
                               if r["hot_behind_s"] > 0][:TOP],
        by_hot_ratio_vs_best=[r["id"] for r in sorted(answered, key=lambda r: -r["hot_ratio_vs_best"])
                              if r["hot_ratio_vs_best"] > 1][:TOP],
        by_cold_seconds_behind=[r["id"] for r in sorted(
            (r for r in rows if r["cold_behind_s"] is not None), key=lambda r: -r["cold_behind_s"])
            if r["cold_behind_s"] > 0][:TOP],
    )
    vs_previous = None
    if previous:
        moved = [r for r in rows if r["previous"]["hot_ratio"] is not None]
        vs_previous = OrderedDict(
            label=previous["label"], date=previous.get("date"),
            hot=geomean(r["previous"]["hot_ratio"] for r in rows),
            cold=geomean(r["previous"]["cold_ratio"] for r in rows),
            regressed=[r["id"] for r in sorted(moved, key=lambda r: -r["previous"]["hot_ratio"])
                       if r["previous"]["hot_ratio"] >= NOTABLE],
            improved=[r["id"] for r in sorted(moved, key=lambda r: r["previous"]["hot_ratio"])
                      if r["previous"]["hot_ratio"] <= 1 / NOTABLE],
        )

    return OrderedDict(
        run=OrderedDict(
            url=os.environ.get("RUN_URL"),
            machine=os.environ.get("MACHINE"),
            infino_repo=os.environ.get("INFINO_REPO"),
            infino_branch=os.environ.get("INFINO_BRANCH"),
            infino_commit=(run["commit"] or {}).get("sha"),
            total_time_s=run.get("total_time"),
            baselines=[OrderedDict(label=b["label"], system=b["system"], date=b["date"],
                                   machine=b["machine"], source=b["path"]) for b in baselines],
            previous=(OrderedDict(label=previous["label"], date=previous["date"],
                                  source=previous["path"]) if previous else None),
        ),
        how_to_read=OrderedDict(
            cold="try 1: server restarted and page cache dropped before it",
            hot="faster of tries 2 and 3 on the warm server",
            ratio="(0.01 + infino s) / (0.01 + other s); >1 means infino is slower",
            aggregate="geometric mean of per-query ratios over queries both answered",
            behind="infino time minus the best baseline time on that query, in seconds",
            query_ids="0-based line numbers of queries.sql, as on the ClickBench site",
        ),
        systems=systems,
        relative_score=score,
        failed=[r["id"] for r in rows if r["failed"]],
        categories=categories,
        tags=tags,
        where_to_improve=improve,
        vs_previous=vs_previous,
        queries=rows,
    )


# --- Markdown --------------------------------------------------------------------------------


def render(m):
    run, sysm = m["run"], m["systems"]
    inf = sysm[0]
    bl = [b["label"] for b in run["baselines"]]
    rows = {r["id"]: r for r in m["queries"]}
    target = bl[0] if len(bl) == 1 else "the fastest baseline"
    L = []
    head = " · ".join(f"{fx(inf['hot_vs_' + b])} {b} hot, {fx(inf['cold_vs_' + b])} cold" for b in bl)
    L.append(f"## ClickBench: infino {head}")
    L.append("")
    commit = run["infino_commit"]
    src = f"`{run['infino_repo'] or '?'}` @ `{run['infino_branch'] or '?'}`"
    if commit:
        src += f" ([`{commit[:10]}`](https://github.com/{run['infino_repo']}/commit/{commit}))"
    L.append(f"infino {src} on **{run['machine'] or '?'}**, compared with the latest published "
             + ", ".join(f"{b['label']} ({b['date']})" for b in run["baselines"])
             + " results for the same machine. Ratios are infino ÷ other with 10 ms smoothing: "
               "above ×1 infino is slower. Cold = try 1 after a restart and cache drop; "
               "hot = best of tries 2–3.")
    ans = m.get("answers")
    if ans:
        bad = [q for q in ans["queries"] if q["status"] not in ("match", "match-self", "accepted", "no-reference")]
        L.append("")
        L.append(f"**Answers: {ans['matching']}/{ans['checked']} match ClickHouse's.**"
                 + ("" if not bad else " Differ: " + "; ".join(
                     f"Q{q['query']} {q['status']} ({md_escape(q['detail'][:80])})" for q in bad) + "."))
    if m["failed"]:
        L.append("")
        L.append(f"**{len(m['failed'])} queries failed** (no time): "
                 + ", ".join(f"Q{q}" for q in m["failed"]))
    L.append("")

    # Summary.
    L.append("### Summary")
    L.append("")
    hdr = ["System", "Date", "Answered", "Load", "Data size", "Cold sum", "Hot sum"]
    hdr += [f"Cold vs {b}" for b in bl] + [f"Hot vs {b}" for b in bl]
    L.append("| " + " | ".join(hdr) + " |")
    L.append("|" + "---|" * len(hdr))
    for s in sysm:
        name = f"**{s['label']}**" if s is inf else s["label"]
        cells = [name, s["date"] or "this run", f"{s['answered']}/{len(rows)}",
                 "–" if s["load_time_s"] is None else f"{s['load_time_s']:.0f} s",
                 gb(s["data_size_bytes"]), fs(s["cold_sum_s"], 1) + " s", fs(s["hot_sum_s"], 2) + " s"]
        cells += [fx(s[f"cold_vs_{b}"]) for b in bl] + [fx(s[f"hot_vs_{b}"]) for b in bl]
        L.append("| " + " | ".join(cells) + " |")
    L.append("")
    sc = m["relative_score"]
    L.append("Relative score over " + ", ".join(sc) + " (each query over the fastest of these, "
             "geometric mean; 1.00 = fastest everywhere): "
             + "; ".join(f"{k} cold {v['cold']:.2f} / hot {v['hot']:.2f}" for k, v in sc.items()) + ".")
    if m["vs_previous"]:
        p = m["vs_previous"]
        L.append("")
        L.append(f"Against the published infino release ({p['date']}): {fx(p['cold'])} cold, "
                 f"{fx(p['hot'])} hot. Hot ≥{NOTABLE:.2f}× slower: "
                 + (", ".join(f"Q{q} {fx(rows[q]['previous']['hot_ratio'])}" for q in p["regressed"])
                    or "none")
                 + f". Hot ≥{NOTABLE:.2f}× faster: "
                 + (", ".join(f"Q{q} {fx(rows[q]['previous']['hot_ratio'])}" for q in p["improved"])
                    or "none") + ".")
    L.append("")

    # Where to improve.
    L.append("### Where to improve")
    L.append("")
    L.append(f"Hot seconds behind {target}, largest first: what a fix could win back.")
    L.append("")
    best = bl[0] if len(bl) == 1 else "best"
    L.append(f"| Query | Category | infino hot | {best} hot | Behind | Hot ratio | SQL |")
    L.append("|---|---|---|---|---|---|---|")
    for q in m["where_to_improve"]["by_hot_seconds_behind"]:
        r = rows[q]
        L.append(f"| Q{q} | {r['category']} | {fs(r['infino']['hot'])} | {fs(r['best_hot'])} | "
                 f"{fs(r['hot_behind_s'])} s | {mark(r['hot_ratio_vs_best'])} | "
                 f"`{md_escape(short_sql(r['sql']))}` |")
    L.append("")
    L.append(f"Largest hot ratios against {target} (small queries with a big multiple "
             "often point at a missing shortcut, such as stopping early or skipping a scan): "
             + ", ".join(f"Q{q} {fx(rows[q]['hot_ratio_vs_best'])}"
                         for q in m["where_to_improve"]["by_hot_ratio_vs_best"]) + ".")
    L.append("")
    L.append("Largest cold seconds behind: "
             + ", ".join(f"Q{q} +{rows[q]['cold_behind_s']:.2f} s"
                         for q in m["where_to_improve"]["by_cold_seconds_behind"]) + ".")
    L.append("")

    # Categories.
    L.append("### By category")
    L.append("")
    hdr = ["Category", "Queries", "infino hot sum"] + [f"{b} hot sum" for b in bl] \
        + [f"Hot vs {b}" for b in bl] + [f"Cold vs {b}" for b in bl] + ["Hot behind", "Worst"]
    if m["vs_previous"]:
        hdr.insert(-2, "Hot vs release")
    L.append("| " + " | ".join(hdr) + " |")
    L.append("|" + "---|" * len(hdr))
    for c in m["categories"]:
        cells = [f"{c['category']}", " ".join(f"Q{q}" for q in c["queries"]),
                 fs(c["infino_hot_sum_s"], 2) + " s"]
        cells += [fs(c[f"{b}_hot_sum_s"], 2) + " s" for b in bl]
        cells += [mark(c[f"hot_vs_{b}"]) for b in bl] + [fx(c[f"cold_vs_{b}"]) for b in bl]
        if m["vs_previous"]:
            cells.append(fx(c["hot_vs_previous"]))
        cells += [fs(c["hot_behind_s"], 2) + " s",
                  "–" if c["worst_query"] is None
                  else f"Q{c['worst_query']} {fx(c['worst_hot_ratio_vs_best'])}"]
        L.append("| " + " | ".join(cells) + " |")
    L.append("")
    L.append("Category meanings: " + "; ".join(f"**{c['category']}**: {c['description']}"
                                              for c in m["categories"]) + ".")
    L.append("")
    L.append(f"Cross-cutting traits (hot vs {target}): "
             + "; ".join(f"**{t['tag']}** ({' '.join('Q' + str(q) for q in t['queries'])}) "
                         f"{fx(t['hot_vs_best'])}, {fs(t['hot_behind_s'], 2)} s behind"
                         for t in m["tags"]) + ".")
    L.append("")

    # Every query.
    L.append("<details><summary>Every query</summary>")
    L.append("")
    hdr = ["Q", "Category", "infino cold", "infino hot"]
    for b in bl:
        hdr += [f"{b} cold", f"{b} hot"]
    hdr += [f"Hot vs {b}" for b in bl] + ["Cold penalty"]
    if m["vs_previous"]:
        hdr.append("Hot vs release")
    hdr.append("SQL")
    L.append("| " + " | ".join(hdr) + " |")
    L.append("|" + "---|" * len(hdr))
    for r in m["queries"]:
        cells = [f"Q{r['id']}", r["category"], fs(r["infino"]["cold"]), fs(r["infino"]["hot"])]
        for b in bl:
            cells += [fs(r[b]["cold"]), fs(r[b]["hot"])]
        cells += [mark(r[b]["hot_ratio"]) for b in bl]
        cells.append(fs(r["cold_penalty_s"]))
        if m["vs_previous"]:
            cells.append(fx(r["previous"]["hot_ratio"]))
        cells.append(f"`{md_escape(short_sql(r['sql'], 90))}`")
        L.append("| " + " | ".join(cells) + " |")
    L.append("")
    L.append("</details>")
    L.append("")
    hint = os.environ.get("ARTIFACT_HINT")
    L.append("Per-query tries, full SQL, categories and every ratio are in `report.json`"
             + (f" ({hint})" if hint else "") + "; the run's `log` and `result.csv` are in the "
             "`results` artifact.")
    return "\n".join(L) + "\n"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--run", required=True)
    ap.add_argument("--baseline", action="append", default=[], metavar="LABEL=PATH")
    ap.add_argument("--previous")
    ap.add_argument("--answers", help="answers.json from answers.py")
    ap.add_argument("--queries", default=os.path.join(HERE, "..", "queries.sql"))
    ap.add_argument("--categories", default=os.path.join(HERE, "query-categories.json"))
    ap.add_argument("--md")
    ap.add_argument("--json")
    a = ap.parse_args()
    if not a.baseline:
        ap.error("at least one --baseline")
    queries = [l for l in open(a.queries).read().splitlines() if l.strip()]
    cats = json.load(open(a.categories))
    run = load_run(a.run)
    baselines = [load_published(*b.split("=", 1)) for b in a.baseline]
    previous = load_published("infino release", a.previous) if a.previous else None
    model = build(run, baselines, previous, queries, cats)
    if a.answers:
        model["answers"] = json.load(open(a.answers))
    md = render(model)
    if a.json:
        with open(a.json, "w") as f:
            json.dump(model, f, indent=1)
    if a.md:
        with open(a.md, "w") as f:
            f.write(md)
    if not a.md and not a.json:
        sys.stdout.write(md)


if __name__ == "__main__":
    main()
