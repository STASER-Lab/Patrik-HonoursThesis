import json

import pytest

from benchmark import analyse


def race(rows):
    """rows: (task, p50, p90, p99) for latency, or ("mix-sN", ops/s)"""
    ops = []
    for r in rows:
        if r[0].startswith("mix-"):
            ops.append({"task": r[0], "throughput": {"median": r[1]}})
        else:
            lat = {"50_0": r[1], "90_0": r[2], "99_0": r[3]}
            ops.append({"task": r[0], "latency": lat, "error_rate": 0.0})
    return {"results": {"op_metrics": ops}}


def test_split_task_keeps_hyphens_in_the_repository_label():
    assert analyse.split_task("q1-very-large-s4") == ("q1", "very-large", "s4")


def test_stats_median_and_spread():
    s = analyse.stats([10.0, 12.0, 11.0])
    assert (s["median"], s["min"], s["max"], s["n"]) == (11.0, 10.0, 12.0, 3)
    assert s["cv"] == pytest.approx(0.091, abs=1e-3)
    assert analyse.stats([5.0])["cv"] is None


def test_latency_scores_only_pairs_every_layout_answered():
    races = {
        0: race(
            [
                ("q1-small-s1", 1, 10, 20),
                ("q1-small-s4", 1, 30, 40),
                ("q1-big-s1", 1, 50, 60),  # s4 hit the row limit on q1-big
                ("q2-small-s1", 1, 20, 30),
                ("q2-small-s4", 1, 20, 30),
            ]
        ),
        1: race(
            [
                ("q1-small-s1", 1, 14, 20),
                ("q1-small-s4", 1, 30, 40),
                ("q1-big-s1", 1, 50, 60),
                ("q2-small-s1", 1, 20, 30),
                ("q2-small-s4", 1, 22, 30),
            ]
        ),
    }
    lat = analyse.latency_summary(analyse.latency_rows(races), ["s1", "s4"])
    assert lat["left_out"] == ["q1-big-s1"]
    assert lat["pairs_compared"] == 2
    assert lat["per_pair_ms"]["q1-small"]["s1"]["p90"] == 12
    # s4 is 30 / 12 as slow on q1 and 21 / 20 on q2
    assert lat["score_p90"]["s1"] == 1
    assert lat["score_p90"]["s4"] == pytest.approx((2.5 * 1.05) ** 0.5)


def test_too_few_iterations_for_p90_gives_no_score_instead_of_a_crash(tmp_path):
    results = race([(f"q1-small-{s}", 5, None, None) for s in ("s1", "s2")])
    for m in results["results"]["op_metrics"]:
        m["latency"] = {"50_0": 5, "100_0": 9}  # what Rally writes for 5 iterations
    _write(tmp_path, "rally-latency-r0.json", results)
    summary, _ = analyse.summarise(analyse.collect(tmp_path, "t"), ["s1", "s2"])
    assert summary["latency"]["per_pair_ms"]["q1-small"]["s1"]["p50"] == 5
    assert summary["latency"]["score_p90"] == {"s1": None, "s2": None}
    assert summary["ratio_to_best"]["read"] == {}
    assert "too few iterations" in analyse.markdown(summary, "t")


def test_loads_compare_by_time_not_by_document_count():
    def load(layout, docs):
        index = {"seconds": 10 if layout == "s3" else 20}
        totals = {"total_docs": docs, "total_source_mb": 100}
        return {"layout": layout, "indexes": [index], **totals}

    s = analyse.load_summary([load("s1", 1000), load("s3", 400)])
    assert (s["s1"]["seconds"]["median"], s["s3"]["seconds"]["median"]) == (20, 10)
    assert s["s1"]["docs_per_s"]["median"] > s["s3"]["docs_per_s"]["median"]


def test_shard_balance_uses_the_largest_index():
    def index(shards):
        return {"merged": {"store_mb": sum(shards), "primary_shards_mb": shards}}

    assert analyse.shard_balance({"a": index([1, 9]), "b": index([10, 30, 20])}) == 1.5
    assert analyse.shard_balance({"a": index([40])}) == 1
    # Results from before shard sizes were recorded
    assert analyse.shard_balance({"a": {"merged": {"store_mb": 5}}}) is None


def test_capability_counts_requests_and_never_hides_a_limit_or_a_failure():
    def cell(*rows):
        rows = [{"query": "q2", "layout": "s4", **r} for r in rows]
        return analyse._requests(analyse.capability({"results": rows})["q2"]["s4"])

    two, five = ({"status": "pass", "requests": n} for n in (2, 5))
    limit, fail = {"status": "limit"}, {"status": "fail"}
    assert cell(two, two) == "2"
    assert cell(two, five, limit) == "2–5 (limit: 1 of 3)"
    assert cell(limit) == "– (limit: 1 of 1)"
    assert cell(two, limit, fail) == "FAIL (1 of 3)"


def test_resource_use_is_reported_for_the_layout_that_ran():
    def run(cpu):
        return {"busiest_node_cpu_es_pct_mean": cpu, "disk_read_mb": 1} | {
            "disk_write_mb": 2
        }

    monitor = {f"rally-throughput-s1-r{r}": run(c) for r, c in enumerate((10, 30, 20))}
    monitor |= {"rally-throughput-s2-r0": run(90), "rally-latency-r0": run(99)}
    per = analyse.resource_summary(monitor, ["s1", "s2", "s3"])["rally-throughput"]
    cpu = {s: v["busiest_node_cpu_es_pct_mean"] for s, v in per.items()}
    assert cpu == {"s1": 20, "s2": 90, "s3": None}


def test_runs_that_waited_for_their_input_are_named():
    def part(read):
        return {"seconds": 100, "read_seconds": read}

    loads = [
        {"layout": "s1", "indexes": [part(5), part(80)]},
        {"layout": "s2", "indexes": [part(5), part(5)]},
        {"layout": "s3", "indexes": [{"seconds": 100}]},  # older results
    ]
    replays = {("s1", 0): part(30), ("s2", 1): part(10)}
    assert analyse.slow_reads(loads, replays) == ["load s1 (42%)", "replay s1 r0 (30%)"]


def test_storage_divides_every_layout_by_the_same_raw_size():
    layouts = {
        s: {"total_store_mb_merged": mb, "indexes": {}}
        for s, mb in (("s1", 70), ("s2", 80))
    }
    s = analyse.storage_summary({"raw_mb": 1000, "layouts": layouts})
    assert (s["s1"]["ratio_to_raw"], s["s2"]["ratio_to_raw"]) == (0.07, 0.08)


def _write(folder, name, data):
    (folder / name).write_text(json.dumps(data))


def test_collect_refuses_two_results_for_one_run(tmp_path):
    replay = {"events_per_s": 1, "write_amplification": {}}
    _write(tmp_path, "replay-s1-t-r0-20260101-000000.json", replay)
    _write(tmp_path, "replay-s1-t-r0-20260101-000100.json", replay)
    with pytest.raises(SystemExit, match="More than one replay"):
        analyse.collect(tmp_path, "t")


def test_collect_ignores_monitors_of_failed_commands(tmp_path):
    ok = {"label": "replay-s1-r0", "exit_code": 0, "nodes": {}}
    _write(tmp_path, "monitor-replay-s1-r0-1.json", ok)
    _write(tmp_path, "monitor-replay-s1-r0-2.json", {**ok, "exit_code": 1})
    c = analyse.collect(tmp_path, "t")
    assert list(c["monitors"]) == ["replay-s1-r0"]
    assert c["monitors_failed_ignored"] == 1
