from pathlib import Path
from types import SimpleNamespace

import pytest

from benchmark import campaign


def _steps(**kw):
    args = dict(tier="t", folder=Path("f"), layouts=("s1", "s2", "s3"), repetitions=2)
    return [
        " ".join(c[c.index("-m") + 1 :] if "-m" in c else c)
        for c in campaign.plan(**{**args, **kw})
    ]


def _module(step):
    """The step's own module, also when it runs under the monitor"""
    return step.split(" -m ")[-1].split()[0]


def test_every_repetition_resets_first_and_replays_last():
    """Rally must only read untouched 2024 indexes, and a replay changes them"""
    steps = _steps()
    first = next(i for i, s in enumerate(steps) if "--replicas" in s)
    modules = [_module(s) if "race.sh" not in s else "rally" for s in steps[first:]]
    check = modules.index("benchmark.check_answers")
    assert check == 3, "Answers are checked on the clones that are timed"
    del modules[check]
    one = ["benchmark.replay.reset"] * 3 + ["benchmark.rally.params"]
    one += ["rally"] * 4
    replays = ["benchmark.replay.run"] * 3
    warm_up = ["benchmark.replay.run", "benchmark.replay.reset"]
    assert modules == one + warm_up + replays + one + replays


def test_the_warm_up_replay_is_undone_and_not_recorded():
    steps = _steps()
    [i] = [i for i, s in enumerate(steps) if "--warm-up" in s]
    assert steps[i + 1] == "benchmark.replay.reset --layout s1 --tier t --replicas 0"
    assert "--label replay-s1-r0" in steps[i + 2]
    assert "benchmark.monitor" not in steps[i]


def test_input_files_are_on_the_local_disk_before_anything_is_timed():
    steps = _steps(loads=1, shards=4, scratch=Path("/scratch"))
    copies = [s for s in steps if s.startswith("rsync")]
    assert steps[: len(copies)] == copies and len(copies) == 2 * 3
    assert copies[0].endswith(" data/t/bulk/s1/ /scratch/t/bulk/s1/")
    timed = [s for s in steps if "index_bulk" in s or "replay.run" in s]
    assert timed and all("--data /scratch" in s for s in timed)


def test_without_replay_the_indexes_are_reset_only_once():
    steps = _steps(replay=False)
    assert not [s for s in steps if "benchmark.replay.run" in s]
    assert len([s for s in steps if "--replicas" in s]) == 3
    assert len([s for s in steps if "race.sh" in s]) == 2 * 4


def test_each_layouts_throughput_runs_and_is_monitored_alone():
    races = [s for s in _steps() if "--challenge=throughput" in s]
    for r, order in enumerate((("s1", "s2", "s3"), ("s2", "s3", "s1"))):
        for s, race in zip(order, races[3 * r :], strict=False):
            assert f"--label rally-throughput-{s}-r{r} " in race
            assert race.endswith(f"--include-tasks=mix-{s}")


def test_layouts_rotate_between_repetitions():
    order = [
        s.split("--layout ")[1].split()[0] for s in _steps() if "--label replay-" in s
    ]
    assert order == ["s1", "s2", "s3", "s2", "s3", "s1"]


def test_every_measurement_uses_the_campaigns_replica_count():
    steps = _steps(loads=1, shards=4, replicas=1)
    makes_indexes = [
        s
        for s in steps
        if _module(s) in ("ingest.load.index_bulk", "benchmark.replay.reset")
        and "--prepare" not in s
    ]
    assert all("--replicas 1" in s for s in makes_indexes)
    # Without loads, only this reset gives repetition 0 the right replica count
    before_rally = steps[: next(i for i, s in enumerate(steps) if "race.sh" in s)]
    for layout in ("s1", "s2", "s3"):
        reset = f"benchmark.replay.reset --layout {layout} --tier t --replicas 1"
        assert reset in before_rally


def test_indexes_are_merged_after_the_loads_and_before_they_are_copied():
    steps = _steps(loads=1, shards=4)
    assert all(_module(s) == "ingest.load.index_bulk" for s in steps[:3])
    assert all("--shards 4" in s and "--recreate" in s for s in steps[:3])
    assert all("--clients 16" in s for s in steps[:3])
    assert _module(steps[3]) == "benchmark.measure_storage"
    assert all("--prepare" in s for s in steps[4:7])
    # Existing base- copies: the indexes may be replayed ones, so they are not measured
    assert not [s for s in _steps(prepare=False) if "measure_storage" in s]


def test_a_campaign_on_some_layouts_never_asks_for_the_others(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)
    ran = []
    monkeypatch.setattr(
        campaign.subprocess,
        "run",
        lambda cmd, env: ran.append(" ".join(cmd)) or SimpleNamespace(returncode=0),
    )
    argv = ["--tier", "t", "--name", "x", "--layouts", "s1,s4", "--repetitions", "1"]
    assert campaign.main([*argv, "--loads", "1", "--shards", "4"]) == 0
    assert any(c.endswith("measure_storage --tier t --layouts s1,s4") for c in ran)
    assert not [c for c in ran if "s2" in c or "s3" in c or "--layout all" in c]
    assert "benchmark.analyse data/results/t-x --tier t --layouts s1,s4" in (
        capsys.readouterr().out
    )


def test_loads_are_monitored_and_replace_older_base_copies():
    steps = _steps(loads=2, shards=4)
    loads = [s for s in steps if "ingest.load.index_bulk" in s]
    labels = [s.split("--label ")[1].split()[0] for s in loads]
    assert labels == [f"load-{s}" for s in ("s1-l0", "s2-l0", "s3-l0")] + [
        f"load-{s}" for s in ("s2-l1", "s3-l1", "s1-l1")
    ]
    assert all("--recreate" in s for s in steps if "--prepare" in s)
    # Without loads, existing copies may be the ones to keep
    assert not [s for s in _steps() if "--prepare" in s and "--recreate" in s]


class Runner:
    """Stands in for subprocess.run: every step leaves one file, and `fail_at` stops
    at the first command holding that text"""

    def __init__(self, folder, fail_at=None):
        self.folder, self.fail_at, self.ran = folder, fail_at, []

    def __call__(self, cmd, env):
        self.ran.append(" ".join(cmd))
        failed = self.fail_at is not None and self.fail_at in self.ran[-1]
        name = f"{'failed' if failed else 'ok'}-{len(list(self.folder.iterdir()))}"
        (self.folder / name).write_text("")
        return SimpleNamespace(returncode=int(failed))


@pytest.fixture
def stopped(tmp_path, monkeypatch):
    """Runs a campaign until `fail_at`, then resumes it. Returns both runs' commands"""
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / "data/results/t-x"
    argv = ["--tier", "t", "--name", "x", "--layouts", "s1,s2", "--repetitions", "1"]

    def run(fail_at, extra=()):
        first, second = Runner(folder, fail_at), Runner(folder)
        monkeypatch.setattr(campaign.subprocess, "run", first)
        with pytest.raises(SystemExit, match="failed"):
            campaign.main(argv)
        monkeypatch.setattr(campaign.subprocess, "run", second)
        assert campaign.main([*argv, "--resume", *extra]) == 0
        return first.ran, second.ran, folder

    return run


def test_resume_repeats_only_the_step_that_failed(stopped):
    first, second, folder = stopped("--label rally-throughput-s1-r0")
    assert second[0] == first[-1]
    whole = [" ".join(c) for c in campaign.plan("t", folder, ("s1", "s2"), 1)]
    paths = [c.replace(f"{folder}", "data/results/t-x") for c in whole]
    assert first[:-1] + second == paths
    # A failed step's results must not be counted next to its repeat's
    assert not list(folder.glob("failed-*"))
    assert len(list((folder / "incomplete").glob("failed-*"))) == 1


def test_resume_resets_the_indexes_a_stopped_replay_changed(stopped):
    first, second, _ = stopped("--label replay-s2-r0")
    assert "benchmark.replay.reset --layout s2" in second[0]
    assert second[1] == first[-1]


def test_resume_refuses_other_options(stopped):
    with pytest.raises(SystemExit, match="another plan"):
        stopped("--label rally-throughput-s1-r0", extra=["--replicas", "1"])


def test_loads_refuse_to_keep_older_base_copies(capsys):
    argv = ["--tier", "t", "--name", "x", "--loads", "1", "--shards", "4"]
    with pytest.raises(SystemExit):
        campaign.main([*argv, "--skip-prepare", "--dry-run"])
    assert "--skip-prepare" in capsys.readouterr().err


def test_loads_need_an_explicit_shard_count():
    with pytest.raises(SystemExit):
        campaign.main(["--tier", "t", "--name", "x", "--loads", "1", "--dry-run"])
