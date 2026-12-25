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
from collections.abc import Callable, Sequence
from pathlib import Path

from ingest.cli import add_layouts
from ingest.common import get

PERCENTILES = {"p50": "50_0", "p90": "90_0", "p99": "99_0"}
READ_PCT = "p90"
# Share of a load spent getting its input, while earlier batches are being sent. Above
# this, its speed may be the disk's and not Elasticsearch's
READ_LIMIT = 0.5
RESOURCES = {
    "busiest_node_cpu_es_pct_mean": "busiest node's CPU, % (mean)",
    "disk_read_mb": "disk read, MB (all nodes)",
    "disk_write_mb": "disk written, MB (all nodes)",
}
TOOLING_LIMIT = 80  # busiest tooling core above this: the client may be the limit


def stats(values: list[float]) -> dict:
    """Median and spread over repetitions. cv = sample stdev / mean."""
    known = [x for x in values if x is not None]
    if not known:
        return {"median": None, "min": None, "max": None, "cv": None, "n": 0}
    mean = statistics.fmean(known)
    cv = statistics.stdev(known) / mean if len(known) > 1 and mean else None
    return {
        "median": statistics.median(known),
        "min": min(known),
        "max": max(known),
        "cv": round(cv, 3) if cv is not None else None,
        "n": len(known),
    }


def _read(path: Path) -> dict:
    return json.loads(path.read_text())


def _repetition(path: Path) -> int:
    return int(re.search(r"-r(\d+)", path.name).group(1))


def _read_one_per_key(found: dict[object, list[Path]], kind: str) -> dict:
    if duplicates := {k: paths for k, paths in found.items() if len(paths) > 1}:
        lines = [f"  {k}: {[p.name for p in v]}" for k, v in duplicates.items()]
        sys.exit("\n".join([f"More than one {kind} result per key:", *lines]))
    return {k: _read(paths[0]) for k, paths in found.items()}


def _read_latest(folder: Path, pattern: str) -> dict | None:
    files = sorted(folder.glob(pattern))
    return _read(files[-1]) if files else None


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


def latency_summary(rows: list[dict], layouts: Sequence[str]) -> dict:
    """Median over repetitions per (query, repo, layout), and one score per layout.

    The score is the geometric mean, over the pairs of query and repository, of the
    layout's READ_PCT divided by the fastest layout's, so 1 is the best. Only pairs that
    every layout answered are used, so no layout is scored on easier pairs."""
    by_task = defaultdict(list)
    for r in rows:
        by_task[r["query"], r["repo"], r["layout"]].append(r)
    task = {
        k: {p: stats([r[p] for r in found]) for p in PERCENTILES}
        for k, found in by_task.items()
    }

    common, left_out = [], []
    for q, repo in sorted({(q, repo) for q, repo, _ in task}):
        answered = [s for s in layouts if (q, repo, s) in task]
        if len(answered) == len(layouts):
            common.append((q, repo))
        else:
            left_out += [f"{q}-{repo}-{s}" for s in answered]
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
        s: max((task[*pair, s][READ_PCT]["cv"] or 0 for pair in common), default=None)
        for s in layouts
    }
    return {
        "per_pair_ms": per_pair,
        f"score_{READ_PCT}": score,
        f"max_cv_{READ_PCT}": spread,
        "pairs_compared": len(common),
        "left_out": sorted(left_out),
    }


def throughput_summary(races: list[dict]) -> dict[str, dict]:
    """Per layout. A throughput race's tasks are named mix-<layout>."""
    speeds = defaultdict(list)
    for race in races:
        for m in race["results"]["op_metrics"]:
            if m["task"].startswith("mix-"):
                speeds[m["task"].removeprefix("mix-")].append(m["throughput"]["median"])
    return {s: stats(v) for s, v in sorted(speeds.items())}


# Load, storage, replay


def _load_seconds(load: dict) -> float:
    return sum(i["seconds"] for i in load["indexes"])


def load_summary(loads: list[dict]) -> dict[str, dict]:
    """Every layout loads the same records, but not the same documents or bytes: S3 has
    fewer, larger documents. So only `seconds` compares layouts directly."""
    by_layout = defaultdict(list)
    for load in loads:
        by_layout[load["layout"]].append(load)
    out = {}
    for layout, runs in sorted(by_layout.items()):
        seconds = [_load_seconds(load) for load in runs]
        docs = [load["total_docs"] for load in runs]
        mb = [load["total_source_mb"] for load in runs]
        out[layout] = {
            "seconds": stats(seconds),
            "docs_per_s": stats([d / s for d, s in zip(docs, seconds, strict=True)]),
            "mb_per_s": stats([m / s for m, s in zip(mb, seconds, strict=True)]),
            "source_mb": mb[-1],
        }
    return out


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
    for layout, measured in storage["layouts"].items():
        mb = measured.get("total_store_mb_merged")
        out[layout] = {
            "merged_mb": mb,
            "ratio_to_raw": round(mb / raw, 4) if mb and raw else None,
            "shard_balance": shard_balance(measured["indexes"]),
        }
    return out


def slow_reads(loads: list[dict]) -> list[str]:
    """The loads that spent more than READ_LIMIT of their time reading. Replay speeds
    already leave this time out."""
    out = []
    for load in loads:
        read = sum(i.get("read_seconds", 0) for i in load["indexes"])
        share = read / (_load_seconds(load) or 1)
        if share > READ_LIMIT:
            out.append(f"load {load['layout']} ({share:.0%})")
    return out


def replay_summary(runs: dict[tuple[str, int], dict]) -> dict[str, dict]:
    """Every repetition sends the same writes, so their amplification is the same"""
    speeds, amplification = defaultdict(list), {}
    for (layout, _), run in sorted(runs.items()):
        speeds[layout].append(run["events_per_s"])
        amplification[layout] = run["write_amplification"]
    return {
        s: {"events_per_s": stats(v), "write_amplification": amplification[s]}
        for s, v in speeds.items()
    }


# Monitor


def resource_summary(monitor: dict[str, dict], layouts: Sequence[str]) -> dict:
    """Per activity and layout, the median over runs. Labels are
    `<activity>-<layout>-<run>`. The latency race times every layout in one run, so its
    numbers belong to none of them."""
    out = {}
    for activity in ("load", "rally-throughput", "replay"):
        out[activity] = {}
        for s in layouts:
            runs = [m for k, m in monitor.items() if k.startswith(f"{activity}-{s}-")]
            out[activity][s] = {
                k: stats([m[k] for m in runs])["median"] for k in RESOURCES
            }
    return out


def _per_node(m: dict, name: str) -> list[float]:
    return [node[name] or 0 for node in m["nodes"].values()]


def monitor_summary(monitors: dict[str, dict]) -> dict[str, dict]:
    """Per monitored command, the busiest node's CPU and heap, and all nodes' totals"""
    out = {}
    for label, m in sorted(monitors.items()):
        tooling = get(m, "tooling.busiest_core_pct_max")
        out[label] = {
            "busiest_node_cpu_es_pct_mean": max(
                _per_node(m, "cpu_es_pct_mean"), default=None
            ),
            "heap_used_pct_max": max(_per_node(m, "heap_used_pct_max"), default=None),
            "disk_read_mb": sum(_per_node(m, "io_read_kb_total")) / 1e3,
            "disk_write_mb": sum(_per_node(m, "io_write_kb_total")) / 1e3,
            "gc_old_ms_total": sum(_per_node(m, "gc_old_ms_total")),
            "tooling_busiest_core_pct_max": tooling,
            # With one client, its own work is part of the layout's cost, not a limit
            "client_may_limit": tooling is not None
            and tooling > TOOLING_LIMIT
            and not label.startswith("rally-latency"),
        }
    return out


def ratio_to_best(scores: dict[str, float], lower_is_better: bool) -> dict:
    """Each layout's distance from the best (1 is the best). The finalists, and whether
    a layout closes the gap from 10 GB to 100 GB, are read from it by hand"""
    known = {s: v for s, v in scores.items() if v}
    if not known:
        return {}
    if lower_is_better:
        best = min(known.values())
        return {s: round(v / best, 3) for s, v in known.items()}
    best = max(known.values())
    return {s: round(best / v, 3) for s, v in known.items()}


# Reading a campaign folder


def collect(folder: Path, tier: str) -> dict:
    replays = defaultdict(list)
    for p in folder.glob(f"replay-*-{tier}-r*-*.json"):
        replays[p.name.split("-")[1], _repetition(p)].append(p)
    monitors, failed = defaultdict(list), 0
    for p in folder.glob("monitor-*.json"):
        monitor = _read(p)
        if monitor.get("exit_code") == 0:
            monitors[monitor["label"]].append(p)
        else:
            failed += 1

    def read_all(pattern: str) -> list[dict]:
        return [_read(p) for p in sorted(folder.glob(pattern))]

    return {
        "check": _read_latest(folder, f"check-{tier}-*.json"),
        "loads": read_all(f"load-*-{tier}-*.json"),
        "storage": _read_latest(folder, f"storage-{tier}-*.json"),
        "latency": {
            _repetition(p): _read(p) for p in folder.glob("rally-latency-r*.json")
        },
        "throughput": read_all("rally-throughput-*.json"),
        "replay": _read_one_per_key(replays, "replay"),
        "monitors": _read_one_per_key(monitors, "monitor"),
        "monitors_failed_ignored": failed,
    }


def summarise(campaign: dict, layouts: Sequence[str]) -> tuple[dict, list[dict]]:
    """The summary, and the latency of every query and repetition for the CSV"""
    check, storage = campaign["check"], campaign["storage"]
    latencies = latency_rows(campaign["latency"])
    latency = latency_summary(latencies, layouts) if latencies else None
    replay = replay_summary(campaign["replay"])
    monitor = monitor_summary(campaign["monitors"])
    read_scores = latency[f"score_{READ_PCT}"] if latency else {}
    update_speeds = {s: v["events_per_s"]["median"] for s, v in replay.items()}
    summary = {
        "layouts": list(layouts),
        "capability": capability(check) if check else None,
        "load": load_summary(campaign["loads"]),
        "storage": storage_summary(storage) if storage else None,
        "latency": latency,
        "throughput": throughput_summary(campaign["throughput"]),
        "replay": replay,
        "slow_reads": slow_reads(campaign["loads"]),
        "monitor": monitor,
        "resources": resource_summary(monitor, layouts),
        "monitors_failed_ignored": campaign["monitors_failed_ignored"],
        "ratio_to_best": {
            "read": ratio_to_best(read_scores, lower_is_better=True),
            "update": ratio_to_best(update_speeds, lower_is_better=False),
        },
    }
    return summary, latencies


# Writing


def _number(value: float | None, digits: int = 1) -> str:
    return "–" if value is None else f"{value:,.{digits}f}"


def _requests(c: dict | None) -> str:
    """One cell of the RQ1 table"""
    if c is None:
        return "–"
    if c["failed"]:
        return f"FAIL ({c['failed']} of {c['checked']})"
    low, high = c["requests"] or ("–", "–")
    text = f"{low}" if low == high else f"{low}–{high}"
    return text + (f" (limit: {c['limit']} of {c['checked']})" if c["limit"] else "")


def _table(
    title: str, layouts: Sequence[str], rows: dict[str, Callable[[str], str]]
) -> list[str]:
    """One section: a row per name, whose function gives the cell for a layout"""
    lines = [f"## {title}", ""]
    lines.append("| | " + " | ".join(s.upper() for s in layouts) + " |")
    lines.append("|---" * (len(layouts) + 1) + "|")
    for name, cell in rows.items():
        lines.append(f"| {name} | " + " | ".join(cell(s) for s in layouts) + " |")
    return [*lines, ""]


def _cells(values: dict, path: str = "", digits: int = 1) -> Callable[[str], str]:
    """Cells showing the number at `<layout>.<path>` in `values`"""

    def cell(layout: str) -> str:
        return _number(get(values, f"{layout}.{path}" if path else layout), digits)

    return cell


def _cost_rows(summary: dict) -> dict[str, Callable[[str], str]]:
    load, replay = summary["load"], summary["replay"]
    rows = {
        "Load time s (median)": _cells(load, "seconds.median"),
        "Load MB/s (median)": _cells(load, "mb_per_s.median"),
        "Load docs/s (median)": _cells(load, "docs_per_s.median", 0),
    }
    if storage := summary["storage"]:
        rows |= {
            "Storage merged MB": _cells(storage, "merged_mb"),
            "Storage ÷ raw events": _cells(storage, "ratio_to_raw", 3),
            "Largest ÷ median shard (largest index)": _cells(
                storage, "shard_balance", 2
            ),
        }
    if summary["latency"]:
        name = f"Query {READ_PCT} ÷ fastest layout (geometric mean)"
        rows[name] = _cells(summary["latency"][f"score_{READ_PCT}"], digits=2)
    amplification = "write_amplification"
    return rows | {
        "Query throughput ops/s (median)": _cells(summary["throughput"], "median"),
        "Update events/s (median)": _cells(replay, "events_per_s.median", 0),
        "Update spread (CV)": _cells(replay, "events_per_s.cv", 3),
        "Bulk ops / event": _cells(replay, f"{amplification}.ops_per_event", 2),
        "Lucene docs / event": _cells(replay, f"{amplification}.docs_per_event", 2),
        "Bytes / event": _cells(replay, f"{amplification}.bytes_per_event", 0),
    }


def markdown(summary: dict, tier: str) -> str:
    layouts = summary["layouts"]
    lines = [f"# Results — tier {tier}", ""]

    if capability := summary["capability"]:
        rows = {
            query: lambda s, found=found: _requests(found.get(s))
            for query, found in sorted(capability.items())
        }
        lines += _table("Requests per exact answer (RQ1)", layouts, rows)
        lines += ["limit: repositories where the layout hit the ES|QL row limit.", ""]

    lines += _table("Cost (RQ2)", layouts, _cost_rows(summary))

    if latency := summary["latency"]:
        rows = {
            pair: _cells(times, READ_PCT)
            for pair, times in latency["per_pair_ms"].items()
        }
        lines += _table(f"Query latency ({READ_PCT}, ms)", layouts, rows)
        left_out = ", ".join(latency["left_out"]) or "none"
        lines += [
            f"Pairs compared: {latency['pairs_compared']}. "
            f"Left out (not answered by every layout): {left_out}.",
            "",
        ]
        if latency["pairs_compared"] and None in latency[f"score_{READ_PCT}"].values():
            lines += [f"No {READ_PCT}: too few iterations for Rally to report it.", ""]

    rows = {
        f"{activity.removeprefix('rally-').capitalize()}: {name}": _cells(used, key)
        for activity, used in summary["resources"].items()
        for key, name in RESOURCES.items()
    }
    lines += _table("Resource use (median over runs)", layouts, rows)

    rows = {
        name.capitalize(): _cells(ratios, digits=2)
        for name, ratios in summary["ratio_to_best"].items()
    }
    lines += _table("Distance from the best layout (1 is the best)", layouts, rows)

    monitor = summary["monitor"]
    limited = ", ".join(k for k, v in monitor.items() if v["client_may_limit"])
    lines += [
        "## Runs",
        "",
        f"- Monitored runs: {len(monitor)}; "
        f"failed commands ignored: {summary['monitors_failed_ignored']}",
        f"- Input read too slowly (over {READ_LIMIT:.0%} of the time): "
        f"{', '.join(summary['slow_reads']) or 'none'}",
        f"- Client may be the limit (tooling core > {TOOLING_LIMIT} %): "
        f"{limited or 'none'}",
        "",
    ]
    return "\n".join(lines)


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
    add_layouts(p)
    args = p.parse_args(argv)

    campaign = collect(args.folder, args.tier)
    summary, latencies = summarise(campaign, args.layouts)
    (args.folder / f"summary-{args.tier}.json").write_text(
        json.dumps(summary, indent=2)
    )
    md = markdown(summary, args.tier)
    (args.folder / f"summary-{args.tier}.md").write_text(md)
    write_csv(args.folder / f"latency-{args.tier}.csv", latencies)
    write_csv(
        args.folder / f"replay-{args.tier}.csv",
        [
            {"layout": s, "repetition": r, "events_per_s": v["events_per_s"]}
            for (s, r), v in sorted(campaign["replay"].items())
        ],
    )
    print(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
