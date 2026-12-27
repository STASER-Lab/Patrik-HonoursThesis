import importlib.util
import json
from pathlib import Path

import pytest

from benchmark import repositories
from benchmark.rally import params
from ingest.load.mappings import LAYOUTS


def _rows(repos, status="pass", layouts=LAYOUTS):
    asked = [(q, r) for q in repositories.QUERIES for r in repos.values()]
    asked += [(q, r) for q, (_, r) in repositories.WHOLE_TIER.items()]
    return [
        {"query": q, "layout": s, "repo_id": r, "status": status}
        for q, r in asked
        for s in layouts
    ]


def _status(rows):
    return {(x["query"], x["layout"], x["repo_id"]): x["status"] for x in rows}


def test_rally_uses_newest_complete_check(tmp_path):
    repos = {"small": 1, "largest": 2}
    full = tmp_path / "check-dev-20260101-000000.json"
    full.write_text(json.dumps({"results": _rows(repos)}))
    partial = tmp_path / "check-dev-20260102-000000.json"
    partial.write_text(json.dumps({"results": _rows(repos)[:3]}))
    assert params.latest_check("dev", [1, 2], LAYOUTS, tmp_path)[0] == full


def test_rally_check_covers_only_the_timed_layouts(tmp_path):
    repos = {"small": 1}
    without_s3 = ("s1", "s2", "s4")
    all_four = tmp_path / "check-dev-20260101-000000.json"
    all_four.write_text(json.dumps({"results": _rows(repos)}))
    subset = tmp_path / "check-dev-20260102-000000.json"
    subset.write_text(json.dumps({"results": _rows(repos, layouts=without_s3)}))
    assert params.latest_check("dev", [1], without_s3, tmp_path)[0] == subset
    assert params.latest_check("dev", [1], LAYOUTS, tmp_path)[0] == all_four


def test_rally_interleaves_layouts_and_skips_limit():
    status = _status(_rows({"small": 1}))
    status[("q1", "s4", 1)] = "limit"
    combos = params.combinations({"small": 1}, status, LAYOUTS, repetition=1)
    assert [c["layout"] for c in combos[:4]] == ["s2", "s3", "s5", "s1"]
    assert ("q1", "s4") not in {(c["query"], c["layout"]) for c in combos}
    assert len(combos) == (8 + 1) * 5 - 1


def test_rally_refuses_unverified_answers():
    status = _status(_rows({"small": 1}))
    status[("q3", "s2", 1)] = "fail"
    with pytest.raises(SystemExit):
        params.combinations({"small": 1}, status, LAYOUTS, repetition=0)


def test_rally_times_only_the_selected_layouts():
    status = _status(_rows({"small": 1}))
    status[("q3", "s3", 1)] = "fail"
    without_s3 = ("s1", "s2", "s4")
    combos = params.combinations({"small": 1}, status, without_s3, repetition=1)
    assert {c["layout"] for c in combos} == set(without_s3)
    assert [c["layout"] for c in combos[:3]] == ["s2", "s4", "s1"]
    assert len(combos) == (8 + 1) * 3


def test_rally_mix_holds_only_pairs_every_timed_layout_passed():
    repos = {"small": 1, "largest": 2}
    status = _status(_rows(repos))
    status[("q1", "s4", 2)] = "limit"
    mix, left_out = params.common_mix([1, 2], status, LAYOUTS)
    assert len(mix) == 8 * 2 - 1
    assert {"query": "q1", "repo_id": 2} not in mix
    assert left_out == [("q1", 2)]
    # Without S4 in the comparison, its limit no longer matters
    without_s4 = ("s1", "s2", "s3")
    mix, left_out = params.common_mix([1, 2], status, without_s4)
    assert len(mix) == 8 * 2 and not left_out


def test_only_slow_queries_are_timed_less_often_and_the_mix_leaves_q9_out(
    tmp_path, monkeypatch
):
    repos = {"small": 1, "large": 2, "largest": 3}
    picks = {"repos": repos, "sample": [1]}
    monkeypatch.setattr(params, "saved_repos", lambda tier: picks)
    monkeypatch.setattr(params, "RESULTS_DIR", tmp_path)
    check = {"results": _rows(repos)}
    (tmp_path / "check-t-20260101-000000.json").write_text(json.dumps(check))

    def runs(*options):
        out = tmp_path / "p.json"
        params.main(["--tier", "t", "--out", str(out), *options])
        written = json.loads(out.read_text())
        assert {m["query"] for m in written["mix"]} == set(repositories.QUERIES)
        return {c["repo"]: (c["warmup"], c["iterations"]) for c in written["combos"]}

    full = (20, 200)
    slow = {"largest": (20, 50), "all": (5, 20)}
    assert runs() == {"small": full, "large": full} | slow
    assert set(runs("--warmup", "2", "--iterations", "5").values()) == {(2, 5)}


def _layout_mix():
    path = Path(__file__).parents[1] / "benchmark/rally/track/track.py"
    spec = importlib.util.spec_from_file_location("rally_track", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.LayoutMix


def test_rally_mix_is_identical_across_layouts_per_client():
    LayoutMix = _layout_mix()
    mix = [{"query": f"q{i}", "repo_id": i} for i in range(1, 8)]

    def picks(layout, client):
        source = LayoutMix(
            None, {"mix": mix, "seed": 0, "layout": layout, "tier": "dev"}
        )
        part = source.partition(client, 8)
        return [part.params()["query"] for _ in range(20)]

    assert picks("s1", 3) == picks("s4", 3)
    assert picks("s1", 3) != picks("s1", 4)
