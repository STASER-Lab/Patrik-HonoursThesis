"""Run one tier's measurement protocol: loads, storage, then Rally and update replay
over several repetitions.

Every result goes to one folder of its own, data/results/<tier>-<name>/, through
HONS_RESULTS_DIR, so `benchmark.analyse` reads exactly this campaign. The first
failing step stops the campaign and prints its command. --resume continues it, on the
same cluster only: results from before and after a change would be mixed.

Within each repetition the layouts are rotated, so no layout always goes first. The
replays come last, because they change the indexes. A campaign leaves replayed indexes
behind: the base- copies hold the 2024 state.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

from benchmark.rally.params import rotated
from ingest.cli import add_layouts
from ingest.paths import DATA, tier_dir

PY = [sys.executable, "-m"]
PROGRESS = "campaign.json"


def _on_layout(module: str, layout: str, tier: str, *options: str) -> list[str]:
    return [*PY, module, "--layout", layout, "--tier", tier, *options]


def _on_tier(module: str, tier: str, *options: str) -> list[str]:
    return [*PY, module, "--tier", tier, *options]


def _monitored(label: str, command: list[str]) -> list[str]:
    return [*PY, "benchmark.monitor", "--label", label, "--", *command]


def _reset(layout: str, tier: str, replicas: int) -> list[str]:
    return _on_layout(
        "benchmark.replay.reset", layout, tier, "--replicas", str(replicas)
    )


def _race(folder: Path, name: str, repetition: int, *options: str) -> list[str]:
    label = f"rally-{name}-r{repetition}"
    params, report = _params(folder, repetition), folder / f"{label}.md"
    race = ["bash", "benchmark/rally/race.sh", str(params), str(report)]
    return _monitored(label, [*race, *options])


def _params(folder: Path, repetition: int) -> Path:
    return folder / f"rally-params-r{repetition}.json"


def _copy_to_scratch(kind: str, layout: str, tier: str, scratch: Path) -> list[str]:
    source = tier_dir(tier, kind) / layout
    copy = tier_dir(tier, kind, scratch) / layout
    return ["rsync", "-a", "--delete", "--mkpath", f"{source}/", f"{copy}/"]


def plan(
    tier: str,
    folder: Path,
    layouts: tuple[str, ...],
    repetitions: int,
    loads: int = 0,
    prepare: bool = True,
    batch_events: int = 1000,
    params_args: list[str] | None = None,
    shards: int | None = None,
    replicas: int = 0,
    load_clients: int = 16,
    replay: bool = True,
    scratch: Path | None = None,
) -> list[list[str]]:
    """Every command of the campaign, in order"""
    names = ",".join(layouts)
    data = ["--data", str(scratch or DATA)]
    steps: list[list[str]] = []

    # Before anything is timed or monitored
    if scratch and loads:
        steps += [_copy_to_scratch("bulk", s, tier, scratch) for s in layouts]
    if scratch and replay:
        steps += [_copy_to_scratch("replay", s, tier, scratch) for s in layouts]

    load_options = ["--shards", str(shards), "--replicas", str(replicas)]
    load_options += ["--clients", str(load_clients), *data, "--recreate"]
    for n in range(loads):
        for s in rotated(layouts, n):
            load = _on_layout("ingest.load.index_bulk", s, tier, *load_options)
            steps.append(_monitored(f"load-{s}-l{n}", load))

    if prepare:
        # Merges every index to one segment per shard, before the base- copies are made.
        # Otherwise the segments a load happens to leave would change query times
        steps.append(_on_tier("benchmark.measure_storage", tier, "--layouts", names))
        # The loads replaced the indexes, so older base- copies are stale
        options = ["--prepare", "--recreate"] if loads else ["--prepare"]
        for s in layouts:
            steps.append(_on_layout("benchmark.replay.reset", s, tier, *options))

    for r in range(repetitions):
        if r == 0 or replay:  # reads leave the indexes as they were
            steps += [_reset(s, tier, replicas) for s in layouts]
        if r == 0:
            steps.append(_on_tier("benchmark.check_answers", tier, "--layouts", names))
        rally_options = ["--repetition", str(r), "--layouts", names]
        rally_options += ["--out", str(_params(folder, r)), *(params_args or ())]
        steps.append(_on_tier("benchmark.rally.params", tier, *rally_options))
        steps.append(_race(folder, "latency", r, "--challenge=latency"))
        # One race per layout, so that the monitor's numbers belong to one layout
        for s in rotated(layouts, r):
            only = ["--challenge=throughput", f"--include-tasks=mix-{s}"]
            steps.append(_race(folder, f"throughput-{s}", r, *only))
        if not replay:
            continue
        replay_options = ["--batch-events", str(batch_events), "--repetition", str(r)]
        for i, s in enumerate(rotated(layouts, r)):
            run = _on_layout("benchmark.replay.run", s, tier, *replay_options, *data)
            if r == 0 and i == 0:
                # A cluster's first replay is slower, so one goes unrecorded
                steps += [[*run, "--warm-up"], _reset(s, tier, replicas)]
            steps.append(_monitored(f"replay-{s}-r{r}", run))
    return steps


def _save_progress(folder: Path, plan: list[str], done: int) -> None:
    """The plan, how many steps are done, and the files they left in the folder"""
    files = sorted(p.name for p in folder.iterdir() if p.is_file())
    progress = {"done": done, "files": files, "plan": plan}
    partial = folder / f"{PROGRESS}.part"
    partial.write_text(json.dumps(progress, indent=2))
    partial.replace(folder / PROGRESS)


def _resume(folder: Path, steps: list[list[str]], plan: list[str]) -> int:
    """How many steps to skip. Moves the files of the step that did not finish to
    incomplete/, where the analysis does not read them."""
    if not (folder / PROGRESS).exists():
        sys.exit(f"{folder} has no {PROGRESS}: nothing to resume")
    progress = json.loads((folder / PROGRESS).read_text())
    if progress["plan"] != plan:
        sys.exit("These options give another plan: resume with the original ones")
    done = progress["done"]
    if done == len(steps):
        sys.exit("This campaign is already complete")
    known = {*progress["files"], PROGRESS}
    incomplete = folder / "incomplete"
    for path in list(folder.iterdir()):
        if path.is_file() and path.name not in known:
            incomplete.mkdir(exist_ok=True)
            path.replace(incomplete / path.name)
    return done


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--tier", required=True)
    p.add_argument("--name", required=True, help="campaign name, e.g. c1")
    p.add_argument("--repetitions", type=int, default=5)
    add_layouts(p)
    p.add_argument("--loads", type=int, default=0, help="timed loads before the runs")
    p.add_argument(
        "--shards",
        type=int,
        help="primaries per index for --loads (at least one per data node)",
    )
    p.add_argument("--replicas", type=int, default=0)
    p.add_argument(
        "--load-clients",
        type=int,
        default=16,
        help="batches each load sends at the same time, equal for every layout",
    )
    p.add_argument(
        "--skip-prepare",
        action="store_true",
        help="base- copies already exist: no storage measurement either",
    )
    p.add_argument(
        "--no-replay",
        action="store_true",
        help="time loads and queries only, for the RQ3 configurations",
    )
    p.add_argument(
        "--scratch",
        type=Path,
        help="fast local disk: the files loads and replays send are copied there first",
    )
    p.add_argument("--batch-events", type=int, default=1000)
    p.add_argument(
        "--params-args",
        default="",
        help='extra benchmark.rally.params options, e.g. "--iterations 5"',
    )
    p.add_argument(
        "--resume",
        action="store_true",
        help="continue a stopped campaign: same options, same cluster",
    )
    p.add_argument("--dry-run", action="store_true", help="print the plan only")
    args = p.parse_args(argv)
    if args.loads and not args.shards:
        p.error("--loads needs --shards (shard placement skews layouts otherwise)")
    if args.loads and args.skip_prepare:
        p.error("--loads needs new base- copies: leave out --skip-prepare")

    folder = Path("data/results") / f"{args.tier}-{args.name}"
    steps = plan(
        args.tier,
        folder,
        args.layouts,
        args.repetitions,
        loads=args.loads,
        prepare=not args.skip_prepare,
        batch_events=args.batch_events,
        params_args=shlex.split(args.params_args),
        shards=args.shards,
        replicas=args.replicas,
        load_clients=args.load_clients,
        replay=not args.no_replay,
        scratch=args.scratch,
    )
    print(f"Campaign folder {folder}, {len(steps)} steps")
    if args.dry_run:
        for i, cmd in enumerate(steps, 1):
            print(f"{i:>3}  {shlex.join(cmd)}")
        return 0
    commands = [shlex.join(cmd).replace(sys.executable, "python") for cmd in steps]
    env = {**os.environ, "HONS_RESULTS_DIR": str(folder)}
    if args.resume:
        skip = _resume(folder, steps, commands)
        print(f"Resuming at step {skip + 1}")
        if "benchmark.replay.run" in (step := steps[skip]):
            # The replay that stopped midway has changed its indexes
            layout = step[step.index("--layout") + 1]
            again = _reset(layout, args.tier, args.replicas)
            if subprocess.run(again, env=env).returncode != 0:
                sys.exit(f"Reset failed: {shlex.join(again)}")
    else:
        if folder.exists() and any(folder.iterdir()):
            sys.exit(f"{folder} already holds results: pick a new --name or --resume")
        folder.mkdir(parents=True, exist_ok=True)
        skip = 0
        _save_progress(folder, commands, 0)
    for i, cmd in enumerate(steps[skip:], skip + 1):
        print(f"\n=== step {i}/{len(steps)}: {shlex.join(cmd)}", flush=True)
        if subprocess.run(cmd, env=env).returncode != 0:
            sys.exit(f"Step {i} failed: {shlex.join(cmd)}")
        _save_progress(folder, commands, i)
    print(
        f"\nDone. Next: python -m benchmark.analyse {folder} --tier {args.tier} "
        f"--layouts {','.join(args.layouts)}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
