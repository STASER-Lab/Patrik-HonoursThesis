"""Summarise one campaign folder into the thesis tables.

Reads the results one campaign wrote into its own folder (see campaign.py) and writes
summary-<tier>.json, summary-<tier>.md and per-run CSVs next to them. A folder must
hold at most one result per step, layout and repetition: duplicates stop the run
rather than being guessed between. Monitor files of failed commands are ignored.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import statistics
import sys
from collections import defaultdict
from pathlib import Path

from ingest.load.mappings import LAYOUTS

PERCENTILES = {"p50": "50_0", "p90": "90_0", "p99": "99_0"}
READ_PCT = "p90"
RESOURCES = {
    "busiest_node_cpu_es_pct_mean": "busiest node's CPU, % (mean)",
    "disk_read_mb": "disk read, MB (all nodes)",
    "disk_write_mb": "disk written, MB (all nodes)",
}
TOOLING_LIMIT = 80  # busiest tooling core above this: the client may be the limit


def stats(values: list[float]) -> dict:
    """Median and spread over repetitions. cv = sample stdev / mean."""
    v = [x for x in values if x is not None]
    if not v:
        return {"median": None, "min": None, "max": None, "cv": None, "n": 0}
    mean = statistics.fmean(v)
    cv = statistics.stdev(v) / mean if len(v) > 1 and mean else None
    return {
        "median": statistics.median(v),
        "min": min(v),
        "max": max(v),
        "cv": round(cv, 3) if cv is not None else None,
        "n": len(v),
    }


def _read(path: Path) -> dict:
    return json.loads(path.read_text())


def _rep(path: Path) -> int:
    return int(re.search(r"-r(\d+)", path.name).group(1))


def _one_per_key(found: dict, kind: str) -> dict:
    dupes = {k: v for k, v in found.items() if len(v) > 1}
    if dupes:
        lines = "\n".join(f"  {k}: {[p.name for p in v]}" for k, v in dupes.items())
        sys.exit(f"More than one {kind} result per key:\n{lines}")
    return {k: v[0] for k, v in found.items()}


def latest(folder: Path, pattern: str) -> Path | None:
    files = sorted(folder.glob(pattern))
    return files[-1] if files else None


# Capability (RQ1)


def capability(check: dict) -> dict[str, dict[str, dict]]:
    """Per query and layout: the repositories checked, how many failed or hit the ES|QL
    row limit, and the fewest and most requests an exact answer took"""
    rows = defaultdict(list)
    for r in check["results"]:
        rows[r["query"], r["layout"]].append(r)
    out: dict[str, dict[str, dict]] = defaultdict(dict)
    for (q, s), found in rows.items():
        requests = [r["requests"] for r in found if r["status"] == "pass"]
        out[q][s] = {
            "checked": len(found),
            "failed": sum(r["status"] == "fail" for r in found),
            "limit": sum(r["status"] == "limit" for r in found),
            "requests": [min(requests), max(requests)] if requests else None,
        }
    return dict(out)


# Query latency and throughput (Rally race.json)


def split_task(task: str) -> tuple[str, str, str]:
    """`<query>-<repo>-<layout>`: queries and layouts hold no hyphen"""
    query, rest = task.split("-", 1)
    repo, layout = rest.rsplit("-", 1)
    return query, repo, layout


def latency_rows(races: dict[int, dict]) -> list[dict]:
    rows = []
    for rep, race in sorted(races.items()):
        for m in race["results"]["op_metrics"]:
            query, repo, layout = split_task(m["task"])
            row = {"repetition": rep, "query": query, "repo": repo, "layout": layout}
            for name, key in PERCENTILES.items():
                row[name] = m["latency"].get(key)
            row["error_rate"] = m.get("error_rate")
            rows.append(row)
    return rows


def latency_summary(rows: list[dict], layouts: list[str]) -> dict:
    """Median over repetitions per (query, repo, layout), and one score per layout.

    The score is the geometric mean, over the pairs of query and repository, of the
    layout's READ_PCT divided by the fastest layout's. 1 means fastest on every pair,
    and 2 means twice as slow as the fastest on average. Every pair counts equally,
    whether it takes 10 ms or 10 s. Only pairs every layout answered are used, so no
    layout is scored on easier pairs (those left out for the ES|QL row limit are
    listed)."""
    by_task = defaultdict(lambda: defaultdict(list))
    for r in rows:
        for p in PERCENTILES:
            by_task[r["query"], r["repo"], r["layout"]][p].append(r[p])
    task = {k: {p: stats(v) for p, v in d.items()} for k, d in by_task.items()}

    pairs = {(q, repo) for q, repo, _ in task}
    common = sorted(
        (q, repo) for q, repo in pairs if all((q, repo, s) in task for s in layouts)
    )
    left_out = sorted(
        f"{q}-{repo}-{s}"
        for q, repo in pairs
        for s in layouts
        if (q, repo) not in common and (q, repo, s) in task
    )
    per_pair = {
        f"{q}-{repo}": {
            s: {p: task[q, repo, s][p]["median"] for p in PERCENTILES} for s in layouts
        }
        for q, repo in common
    }
    score = dict.fromkeys(layouts)
    times = [{s: v[READ_PCT] for s, v in pair.items()} for pair in per_pair.values()]
    # Rally reports p90 only from 10 iterations: without it there is no score
    if times and all(None not in t.values() for t in times):
        score = {
            s: statistics.geometric_mean(t[s] / min(t.values()) for t in times)
            for s in layouts
        }
    spread = {
        s: max((task[q, repo, s][READ_PCT]["cv"] or 0) for q, repo in common)
        if common
        else None
        for s in layouts
    }
    return {
        "per_pair_ms": per_pair,
        f"score_{READ_PCT}": score,
        f"max_cv_{READ_PCT}": spread,
        "pairs_compared": len(common),
        "left_out": left_out,
    }


def throughput_summary(races: list[dict]) -> dict[str, dict]:
    per = defaultdict(list)
    for race in races:
        for m in race["results"]["op_metrics"]:
            if m["task"].startswith("mix-"):
                per[m["task"][4:]].append(m["throughput"]["median"])
    return {s: stats(v) for s, v in sorted(per.items())}


# Load, storage, replay


def load_summary(loads: list[dict]) -> dict[str, dict]:
    """Every layout loads the same records, but not the same documents or bytes: S3 has
    fewer, larger documents. So only `seconds` compares layouts directly."""
    per = defaultdict(
        lambda: {"seconds": [], "docs_per_s": [], "mb_per_s": [], "source_mb": None}
    )
    for d in loads:
        seconds = sum(i["seconds"] for i in d["indexes"])
        p = per[d["layout"]]
        p["seconds"].append(seconds)
        p["docs_per_s"].append(d["total_docs"] / seconds)
        p["mb_per_s"].append(d["total_source_mb"] / seconds)
        p["source_mb"] = d["total_source_mb"]
    return {
        s: {
            "seconds": stats(p["seconds"]),
            "docs_per_s": stats(p["docs_per_s"]),
            "mb_per_s": stats(p["mb_per_s"]),
            "source_mb": p["source_mb"],
        }
        for s, p in sorted(per.items())
    }


def shard_balance(indexes: dict[str, dict]) -> float | None:
    """Largest ÷ median primary shard of the layout's largest index, once merged"""
    merged = [i["merged"] for i in indexes.values() if "merged" in i]
    if not merged:
        return None
    shards = max(merged, key=lambda m: m["store_mb"]).get("primary_shards_mb")
    middle = statistics.median(shards) if shards else 0
    return round(max(shards) / middle, 3) if middle else None


def storage_summary(storage: dict) -> dict[str, dict]:
    """Every layout is divided by the same raw size. Its own bulk size would hide the
    fields S2 copies, because they are in both numbers."""
    raw = storage.get("raw_mb")
    out = {}
    for s, v in storage["layouts"].items():
        mb = v.get("total_store_mb_merged")
        out[s] = {
            "merged_mb": mb,
            "ratio_to_raw": round(mb / raw, 4) if mb and raw else None,
            "shard_balance": shard_balance(v["indexes"]),
        }
    return out


def replay_summary(runs: dict[tuple[str, int], dict]) -> dict[str, dict]:
    per = defaultdict(list)
    amp = {}
    for (s, _), r in sorted(runs.items()):
        per[s].append(r["events_per_s"])
        amp[s] = r["write_amplification"]
    return {
        s: {"events_per_s": stats(v), "write_amplification": amp[s]}
        for s, v in per.items()
    }


# Monitor


def resource_summary(monitor: dict[str, dict], layouts: list[str]) -> dict:
    """Per activity and layout, the median over runs. Labels are
    `<activity>-<layout>-<run>`. The latency race times every layout in one run, so its
    numbers belong to none of them."""
    out = {}
    for activity in ("load", "rally-throughput", "replay"):
        for s in layouts:
            runs = [m for k, m in monitor.items() if k.startswith(f"{activity}-{s}-")]
            out.setdefault(activity, {})[s] = {
                k: stats([m[k] for m in runs])["median"] for k in RESOURCES
            }
    return out


def monitor_summary(monitors: dict[str, dict]) -> dict[str, dict]:
    out = {}
    for label, m in sorted(monitors.items()):
        nodes = m["nodes"].values()
        busiest = max((n["cpu_es_pct_mean"] or 0 for n in nodes), default=None)
        tooling = (m.get("tooling") or {}).get("busiest_core_pct_max")
        out[label] = {
            "busiest_node_cpu_es_pct_mean": busiest,
            "heap_used_pct_max": max(
                (n["heap_used_pct_max"] or 0 for n in nodes), default=None
            ),
            "disk_read_mb": sum(n["io_read_kb_total"] or 0 for n in nodes) / 1e3,
            "disk_write_mb": sum(n["io_write_kb_total"] or 0 for n in nodes) / 1e3,
            "gc_old_ms_total": sum(n["gc_old_ms_total"] or 0 for n in nodes),
            "tooling_busiest_core_pct_max": tooling,
            "client_may_limit": tooling is not None and tooling > TOOLING_LIMIT,
        }
    return out


# Finalists


def _best(scores: dict[str, float], lower_is_better: bool) -> list[str]:
    known = {s: v for s, v in scores.items() if v is not None}
    return sorted(known, key=known.get, reverse=not lower_is_better)


def _gap(scores: dict[str, float], ranked: list[str], lower_is_better: bool) -> float:
    a, b = scores[ranked[0]], scores[ranked[1]]
    return (b - a) / a if lower_is_better else (a - b) / a


def finalists(read: dict[str, float], update: dict[str, float]) -> dict:
    """Best read layout (lowest score) and best update layout (highest events/s).
    If one layout wins both, the runner-up on the closer measure (smaller relative
    gap to the winner) joins it."""
    r, u = _best(read, True), _best(update, False)
    if not r or not u:
        return {
            "read": r[0] if r else None,
            "update": u[0] if u else None,
            "finalists": [],
            "note": "incomplete: needs latency and replay results",
        }
    if r[0] != u[0]:
        return {"read": r[0], "update": u[0], "finalists": [r[0], u[0]]}
    gaps = {
        "read": _gap(read, r, True) if len(r) > 1 else None,
        "update": _gap(update, u, False) if len(u) > 1 else None,
    }
    known = {k: g for k, g in gaps.items() if g is not None}
    if not known:
        return {"read": r[0], "update": u[0], "finalists": [r[0]], "gaps": gaps}
    closer = min(known, key=known.get)
    runner_up = (r if closer == "read" else u)[1]
    return {
        "read": r[0],
        "update": u[0],
        "finalists": [r[0], runner_up],
        "runner_up_from": closer,
        "gaps": {k: round(g, 3) if g is not None else None for k, g in gaps.items()},
    }


def ratio_to_best(scores: dict[str, float], lower_is_better: bool) -> dict:
    """For the 10 GB -> 100 GB "closing the gap" judgement: each layout's distance
    from the best, compared by hand across tiers"""
    known = {s: v for s, v in scores.items() if v}
    if not known:
        return {}
    best = min(known.values()) if lower_is_better else max(known.values())
    return {
        s: round(v / best if lower_is_better else best / v, 3) for s, v in known.items()
    }


# Reading a campaign folder


def collect(folder: Path, tier: str) -> dict:
    replays = defaultdict(list)
    for p in folder.glob(f"replay-*-{tier}-r*-*.json"):
        replays[p.name.split("-")[1], _rep(p)].append(p)
    races = {
        "latency": {_rep(p): _read(p) for p in folder.glob("rally-latency-r*.json")},
        "throughput": [
            _read(p) for p in sorted(folder.glob("rally-throughput-*.json"))
        ],
    }
    monitors, failed = defaultdict(list), 0
    for p in folder.glob("monitor-*.json"):
        m = _read(p)
        if m.get("exit_code") != 0:
            failed += 1
            continue
        monitors[m["label"]].append(p)
    check, storage = (
        latest(folder, f"check-{tier}-*.json"),
        latest(folder, f"storage-{tier}-*.json"),
    )
    return {
        "replay": {k: _read(p) for k, p in _one_per_key(replays, "replay").items()},
        "races": races,
        "monitors": {k: _read(p) for k, p in _one_per_key(monitors, "monitor").items()},
        "monitors_failed_ignored": failed,
        "loads": [_read(p) for p in sorted(folder.glob(f"load-*-{tier}-*.json"))],
        "check": _read(check) if check else None,
        "storage": _read(storage) if storage else None,
    }


def summarise(c: dict, layouts: list[str]) -> tuple[dict, list[dict]]:
    lat = latency_rows(c["races"]["latency"])
    out: dict = {"layouts": layouts}
    out["capability"] = capability(c["check"]) if c["check"] else None
    out["load"] = load_summary(c["loads"])
    out["storage"] = storage_summary(c["storage"]) if c["storage"] else None
    out["latency"] = latency_summary(lat, layouts) if lat else None
    out["throughput"] = throughput_summary(c["races"]["throughput"])
    out["replay"] = replay_summary(c["replay"])
    out["monitor"] = monitor_summary(c["monitors"])
    out["resources"] = resource_summary(out["monitor"], layouts)
    out["monitors_failed_ignored"] = c["monitors_failed_ignored"]
    read = (out["latency"] or {}).get(f"score_{READ_PCT}", {})
    update = {s: v["events_per_s"]["median"] for s, v in out["replay"].items()}
    out["finalists"] = finalists(read, update)
    out["ratio_to_best"] = {
        "read": ratio_to_best(read, True),
        "update": ratio_to_best(update, False),
    }
    return out, lat


# Writing


def _f(v, digits=1):
    return "–" if v is None else f"{v:,.{digits}f}"


def _requests(c: dict | None) -> str:
    """One cell of the RQ1 table"""
    if c is None:
        return "–"
    if c["failed"]:
        return f"FAIL ({c['failed']} of {c['checked']})"
    low, high = c["requests"] or ("–", "–")
    text = f"{low}" if low == high else f"{low}–{high}"
    return text + (f" (limit: {c['limit']} of {c['checked']})" if c["limit"] else "")


def markdown(s: dict, tier: str) -> str:
    L, out = s["layouts"], [f"# Results — tier {tier}", ""]
    head = "| | " + " | ".join(x.upper() for x in L) + " |"
    rule = "|---" * (len(L) + 1) + "|"

    def row(name, vals):
        out.append(f"| {name} | " + " | ".join(vals) + " |")

    if s["capability"]:
        out += ["## Requests per exact answer (RQ1)", "", head, rule]
        for q, per in sorted(s["capability"].items()):
            row(q, [_requests(per.get(x)) for x in L])
        out += ["", "limit: repositories where the layout hit the ES|QL row limit.", ""]
    out += ["## Cost (RQ2)", "", head, rule]
    ld = s["load"]
    for k, name, digits in (
        ("seconds", "Load time s (median)", 1),
        ("mb_per_s", "Load MB/s (median)", 1),
        ("docs_per_s", "Load docs/s (median)", 0),
    ):
        row(name, [_f(ld.get(x, {}).get(k, {}).get("median"), digits) for x in L])
    if s["storage"]:
        row(
            "Storage merged MB",
            [_f(s["storage"].get(x, {}).get("merged_mb")) for x in L],
        )
        row(
            "Storage ÷ raw events",
            [_f(s["storage"].get(x, {}).get("ratio_to_raw"), 3) for x in L],
        )
        row(
            "Largest ÷ median shard (largest index)",
            [_f(s["storage"].get(x, {}).get("shard_balance"), 2) for x in L],
        )
    if s["latency"]:
        sc = s["latency"][f"score_{READ_PCT}"]
        name = f"Query {READ_PCT} ÷ fastest layout (geometric mean)"
        row(name, [_f(sc.get(x), 2) for x in L])
    tp = s["throughput"]
    row(
        "Query throughput ops/s (median)",
        [_f(tp.get(x, {}).get("median"), 1) for x in L],
    )
    rp = s["replay"]
    row(
        "Update events/s (median)",
        [_f(rp.get(x, {}).get("events_per_s", {}).get("median"), 0) for x in L],
    )
    row(
        "Update spread (CV)",
        [_f(rp.get(x, {}).get("events_per_s", {}).get("cv"), 3) for x in L],
    )
    for k, name in (
        ("ops_per_event", "Bulk ops / event"),
        ("docs_per_event", "Lucene docs / event"),
        ("bytes_per_event", "Bytes / event"),
    ):
        digits = 0 if k == "bytes_per_event" else 2
        row(
            name,
            [
                _f(rp.get(x, {}).get("write_amplification", {}).get(k), digits)
                for x in L
            ],
        )
    out.append("")
    if s["latency"]:
        out += [f"## Query latency ({READ_PCT}, ms)", "", head, rule]
        for pair, per in s["latency"]["per_pair_ms"].items():
            row(pair, [_f(per[x][READ_PCT]) for x in L])
        lat = s["latency"]
        left = ", ".join(lat["left_out"]) or "none"
        out += [
            "",
            f"Pairs compared: {lat['pairs_compared']}. "
            f"Left out (not answered by every layout): {left}.",
            "",
        ]
        if lat["pairs_compared"] and None in lat[f"score_{READ_PCT}"].values():
            out += [f"No {READ_PCT}: too few iterations for Rally to report it.", ""]
    out += ["## Resource use (median over runs)", "", head, rule]
    for activity, per in s["resources"].items():
        for k, name in RESOURCES.items():
            label = f"{activity.removeprefix('rally-').capitalize()}: {name}"
            row(label, [_f(per[x][k], 1) for x in L])
    out.append("")
    f, ratio = s["finalists"], s["ratio_to_best"]
    out += [
        "## Finalists",
        "",
        f"- Best read: {f.get('read') or '–'}",
        f"- Best update: {f.get('update') or '–'}",
        f"- Finalists: {', '.join(f.get('finalists', [])) or '–'}",
    ]
    if "runner_up_from" in f:
        out.append(
            "- One layout won both; runner-up from the closer measure: "
            f"{f['runner_up_from']} (gaps {f['gaps']})"
        )
    out += [
        "- Ratio to best (for the 10 GB → 100 GB judgement): "
        f"read {ratio['read']}, update {ratio['update']}",
        "",
    ]
    flagged = ", ".join(k for k, v in s["monitor"].items() if v["client_may_limit"])
    out += [
        "## Runs",
        "",
        f"- Monitored runs: {len(s['monitor'])}; "
        f"failed commands ignored: {s['monitors_failed_ignored']}",
        f"- Client may be the limit (tooling core > {TOOLING_LIMIT} %): "
        f"{flagged or 'none'}",
        "",
    ]
    return "\n".join(out)


def write_csv(path: Path, rows: list[dict]) -> None:
    if not rows:
        return
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("folder", type=Path, help="one campaign's results folder")
    p.add_argument("--tier", required=True)
    p.add_argument("--layouts", default=",".join(LAYOUTS))
    args = p.parse_args(argv)
    layouts = args.layouts.split(",")

    c = collect(args.folder, args.tier)
    summary, lat = summarise(c, layouts)
    (args.folder / f"summary-{args.tier}.json").write_text(
        json.dumps(summary, indent=2)
    )
    md = markdown(summary, args.tier)
    (args.folder / f"summary-{args.tier}.md").write_text(md)
    write_csv(args.folder / f"latency-{args.tier}.csv", lat)
    write_csv(
        args.folder / f"replay-{args.tier}.csv",
        [
            {"layout": s, "repetition": r, "events_per_s": v["events_per_s"]}
            for (s, r), v in sorted(c["replay"].items())
        ],
    )
    print(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
