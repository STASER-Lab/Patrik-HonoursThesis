import json
import sys
from types import SimpleNamespace

from benchmark import monitor


def node_stats(name, ts_ms, gc_young_ms, read_kb, cpu=50, heap=500_000_000):
    return {
        "name": name,
        "timestamp": ts_ms,
        "os": {"cpu": {"percent": cpu}},
        "process": {"cpu": {"percent": cpu - 10}},
        "jvm": {
            "mem": {"heap_used_in_bytes": heap, "heap_max_in_bytes": 1_000_000_000},
            "gc": {
                "collectors": {
                    "young": {"collection_time_in_millis": gc_young_ms},
                    "old": {"collection_time_in_millis": 0},
                }
            },
        },
        "fs": {
            "io_stats": {
                "total": {
                    "read_operations": read_kb // 4,
                    "write_operations": 0,
                    "read_kilobytes": read_kb,
                    "write_kilobytes": 0,
                }
            }
        },
    }


def test_monitor_flatten_keeps_fields_and_tolerates_missing():
    f = monitor.flatten(node_stats("n1", 1000, 200, 4000, heap=250_000_000))
    assert f["heap_used_pct"] == 25.0
    assert f["gc_young_ms"] == 200 and f["io_read_kb"] == 4000
    assert f["cpu_os_pct"] == 50 and f["cpu_es_pct"] == 40
    bare = monitor.flatten({"name": "mac", "timestamp": 1})  # e.g. no Linux io_stats
    assert bare["io_read_kb"] is None and bare["heap_used_pct"] is None


def test_monitor_summary_per_node():
    rows = [
        {
            "nodes": {
                "n1": monitor.flatten(node_stats("n1", 0, 100, 1000, cpu=20)),
                "n2": monitor.flatten(node_stats("n2", 0, 0, 0, cpu=90)),
            }
        },
        {
            "nodes": {
                "n1": monitor.flatten(
                    node_stats("n1", 5000, 400, 3000, cpu=60, heap=800_000_000)
                )
            }
        },
    ]
    s = monitor.summarise(rows)
    assert s["n1"]["samples"] == 2 and s["n2"]["samples"] == 1
    assert s["n1"]["cpu_os_pct_mean"] == 40.0 and s["n1"]["cpu_os_pct_max"] == 60
    assert s["n1"]["heap_used_pct_max"] == 80.0
    assert s["n1"]["gc_young_ms_total"] == 300 and s["n1"]["io_read_kb_total"] == 2000
    assert s["n2"]["gc_young_ms_total"] == 0


def proc_stat(*cores):
    """/proc/stat text. Each core is (busy, idle). The "cpu" line sums them."""

    def line(name, busy, idle):
        # user nice system idle iowait irq softirq steal guest guest_nice
        return f"{name} {busy} 0 0 {idle} 0 0 0 0 99 99"

    lines = [line("cpu", sum(b for b, _ in cores), sum(i for _, i in cores))]
    lines += [line(f"cpu{n}", b, i) for n, (b, i) in enumerate(cores)]
    return "\n".join(lines + ["intr 123 4 5", "ctxt 678"]) + "\n"


def test_tooling_cpu_total_and_busiest_core(tmp_path, monkeypatch):
    f = tmp_path / "stat"
    monkeypatch.setattr(monitor, "PROC_STAT", f)
    f.write_text(proc_stat((100, 900), (500, 500)))
    before = monitor.read_proc_stat()
    assert before["cpu0"] == (100, 1000)
    f.write_text(proc_stat((110, 990), (600, 500)))
    pct = monitor.cpu_pct(before, monitor.read_proc_stat())
    assert pct == {"cpu_pct": 55.0, "busiest_core_pct": 100.0}
    f.unlink()
    assert monitor.read_proc_stat() is None  # e.g. macOS
    assert monitor.cpu_pct(None, before) is None


def test_tooling_summary():
    rows = [
        None,
        {"cpu_pct": 20.0, "busiest_core_pct": 40.0},
        {"cpu_pct": 60.0, "busiest_core_pct": 100.0},
    ]
    assert monitor.summarise_tooling(rows) == {
        "samples": 2,
        "cpu_pct_mean": 40.0,
        "cpu_pct_max": 60.0,
        "busiest_core_pct_max": 100.0,
    }
    assert monitor.summarise_tooling([None, None]) is None


class FakeMonitorES:
    def __init__(self, fail_first=False):
        self.calls, self.fail_first = 0, fail_first
        self.nodes = SimpleNamespace(stats=self._stats, info=lambda **kw: {"nodes": {}})

    def _stats(self, metric, filter_path):
        if metric == "jvm,os":  # connect.cluster, for the environment
            return {"nodes": {}}
        self.calls += 1
        if self.fail_first and self.calls == 1:
            raise ConnectionError("node restarting")
        t = self.calls * 1000
        return {
            "nodes": {"id1": node_stats("n1", t, 10 * self.calls, 100 * self.calls)}
        }

    def info(self):
        return {"version": {"number": "9.5.4", "build_hash": "abc"}}


def test_monitor_run_samples_until_the_command_ends(tmp_path, monkeypatch):
    exit_code = 3
    monkeypatch.setattr(monitor.connect, "RESULTS_DIR", tmp_path)
    stat = tmp_path / "stat"
    stat.write_text(proc_stat((0, 0)))
    monkeypatch.setattr(monitor, "PROC_STAT", stat)
    es = FakeMonitorES(fail_first=True)
    cmd = [
        sys.executable,
        "-c",
        f"import time, sys; time.sleep(0.5); sys.exit({exit_code})",
    ]
    code, samples_path, summary_path = monitor.run(cmd, "t", es, interval=0.1)
    assert code == exit_code
    lines = [json.loads(x) for x in samples_path.read_text().splitlines()]
    assert lines[0]["command"] == cmd and "environment" in lines[0]
    assert "error" in lines[1]
    good = [x for x in lines[1:] if "nodes" in x]
    assert len(good) >= 3
    summary = json.loads(summary_path.read_text())
    assert summary["exit_code"] == exit_code and summary["sample_errors"] == 1
    assert summary["nodes"]["n1"]["samples"] == len(good)
    assert summary["samples_file"] == samples_path.name
    assert lines[1]["tooling"] is None
    assert "tooling" in lines[2]
    assert summary["tooling"] is None
