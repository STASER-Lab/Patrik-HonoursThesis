"""Run a command and record each Elasticsearch node's resource use while it runs"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from ingest.common import get
from ingest.load import connect

FILTER_PATH = [
    "nodes.*.name",
    "nodes.*.timestamp",
    "nodes.*.os.cpu.percent",
    "nodes.*.process.cpu.percent",
    "nodes.*.jvm.mem.heap_used_in_bytes",
    "nodes.*.jvm.mem.heap_max_in_bytes",
    "nodes.*.jvm.gc.collectors",
    "nodes.*.fs.io_stats.total",
]

# Cumulative since the node started: only differences between samples mean anything
COUNTERS = (
    "gc_young_ms",
    "gc_old_ms",
    "io_read_ops",
    "io_write_ops",
    "io_read_kb",
    "io_write_kb",
)


PROC_STAT = Path("/proc/stat")


def flatten(node: dict) -> dict:
    gc = get(node, "jvm.gc.collectors") or {}
    io = get(node, "fs.io_stats.total") or {}
    heap = get(node, "jvm.mem.heap_used_in_bytes")
    heap_max = get(node, "jvm.mem.heap_max_in_bytes")
    return {
        "timestamp_ms": node.get("timestamp"),
        "cpu_os_pct": get(node, "os.cpu.percent"),
        "cpu_es_pct": get(node, "process.cpu.percent"),
        "heap_used_pct": None if not heap_max else round(100 * heap / heap_max, 1),
        "gc_young_ms": get(gc, "young.collection_time_in_millis"),
        "gc_old_ms": get(gc, "old.collection_time_in_millis"),
        "io_read_ops": io.get("read_operations"),
        "io_write_ops": io.get("write_operations"),
        "io_read_kb": io.get("read_kilobytes"),
        "io_write_kb": io.get("write_kilobytes"),
    }


def read_proc_stat() -> dict[str, tuple[int, int]] | None:
    """(busy, total) CPU time since boot, for all cores ("cpu") and each one ("cpu0").
    None where the system has no /proc/stat."""
    if not PROC_STAT.exists():
        return None
    out = {}
    for line in PROC_STAT.read_text().splitlines():
        name, *fields = line.split()
        if name.startswith("cpu"):
            times = [int(x) for x in fields[:8]]
            idle, iowait = times[3:5]
            out[name] = (sum(times) - idle - iowait, sum(times))
    return out


def cpu_pct(prev: dict | None, cur: dict | None) -> dict | None:
    """Busy share of CPU time between two readings: all cores, and the busiest core.
    One saturated core can bottleneck the client while the total still looks low."""
    if not prev or not cur:
        return None

    def pct(name):
        busy, total = (c - p for c, p in zip(cur[name], prev[name], strict=True))
        return round(100 * busy / total, 1) if total > 0 else None

    cores = [pct(n) for n in cur if n != "cpu" and n in prev]
    cores = [c for c in cores if c is not None]
    return {"cpu_pct": pct("cpu"), "busiest_core_pct": max(cores, default=None)}


def summarise_tooling(rows: list[dict]) -> dict | None:
    rows = [r for r in rows if r and r.get("cpu_pct") is not None]
    if not rows:
        return None
    total = [r["cpu_pct"] for r in rows]
    cores = [r["busiest_core_pct"] for r in rows if r["busiest_core_pct"] is not None]
    return {
        "samples": len(rows),
        "cpu_pct_mean": round(sum(total) / len(total), 1),
        "cpu_pct_max": max(total),
        "busiest_core_pct_max": max(cores, default=None),
    }


def sample(es) -> dict:
    stats = es.nodes.stats(
        metric="os,process,jvm,fs", filter_path=",".join(FILTER_PATH)
    )
    return {n["name"]: flatten(n) for n in stats.get("nodes", {}).values()}


def summarise(samples: list[dict]) -> dict:
    """Per node, the mean and highest gauges and how much each counter grew"""
    per_node: dict[str, list[dict]] = {}
    for s in samples:
        for name, raw in s.get("nodes", {}).items():
            per_node.setdefault(name, []).append(raw)
    out = {}
    for name, rows in per_node.items():
        node = {"samples": len(rows)}
        for k in ("cpu_os_pct", "cpu_es_pct"):
            values = [r[k] for r in rows if r.get(k) is not None]
            node[f"{k}_mean"] = round(sum(values) / len(values), 1) if values else None
            node[f"{k}_max"] = max(values, default=None)
        heap = [r["heap_used_pct"] for r in rows if r.get("heap_used_pct") is not None]
        node["heap_used_pct_max"] = max(heap, default=None)
        first, last = rows[0], rows[-1]
        for k in COUNTERS:
            start, end = first.get(k), last.get(k)
            # A counter that fell was reset by a restart, so its growth is unknown
            known = start is not None and end is not None and end >= start
            node[f"{k}_total"] = end - start if known else None
        out[name] = node
    return out


def run(
    command: list[str], label: str, es, interval: float = 5.0
) -> tuple[int, Path, Path]:
    connect.RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = f"{datetime.now(UTC):%Y%m%d-%H%M%S}"
    samples_path = connect.RESULTS_DIR / f"monitor-{label}-{stamp}.ndjson"
    samples, tooling, errors = [], [], 0
    cpu_prev = None  # the first sample has no interval yet
    start = time.monotonic()
    proc = subprocess.Popen(command)

    with open(samples_path, "w") as out:
        out.write(
            json.dumps(
                {
                    "label": label,
                    "command": command,
                    "interval_s": interval,
                    "environment": connect.environment(es),
                }
            )
            + "\n"
        )

        def record() -> None:
            nonlocal errors, cpu_prev
            row = {"t_s": round(time.monotonic() - start, 1)}
            cpu_now = read_proc_stat()
            row["tooling"] = cpu_pct(cpu_prev, cpu_now)
            cpu_prev = cpu_now
            tooling.append(row["tooling"])
            try:
                nodes = sample(es)
            except Exception as e:  # a failed sample must not stop the run
                errors += 1
                row["error"] = f"{type(e).__name__}: {e}"
            else:
                row["nodes"] = nodes
                samples.append(row)
            out.write(json.dumps(row) + "\n")
            out.flush()

        try:
            record()
            while True:
                try:
                    code = proc.wait(timeout=interval)
                    break
                except subprocess.TimeoutExpired:
                    record()
        except KeyboardInterrupt:
            code = proc.wait()
        record()

    summary_path = connect.save_result(
        f"monitor-{label}",
        es,
        {
            "label": label,
            "command": command,
            "exit_code": code,
            "duration_s": round(time.monotonic() - start, 1),
            "interval_s": interval,
            "sample_errors": errors,
            "samples_file": samples_path.name,
            "nodes": summarise(samples),
            "tooling": summarise_tooling(tooling),
        },
    )
    return code, samples_path, summary_path


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--label", required=True, help="names the result files")
    p.add_argument(
        "--interval", type=float, default=5.0, help="seconds between samples"
    )
    p.add_argument("--env-file", type=Path)
    p.add_argument(
        "command", nargs=argparse.REMAINDER, help="-- then the command to run"
    )
    args = p.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        p.error("give the command to run after --")
    if any("esrally" in a for a in command):
        p.error("run Rally through benchmark/rally/race.sh, not esrally directly")
    if args.interval <= 0:
        p.error("--interval must be positive")
    # A short timeout: a sample that hangs is recorded as an error and sampling goes on
    es = connect.client(args.env_file, request_timeout=10)
    code, samples_path, summary_path = run(command, args.label, es, args.interval)
    print(f"Command exited {code}. Saved {samples_path} and {summary_path}")
    return code


if __name__ == "__main__":
    sys.exit(main())
