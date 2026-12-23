"""Run one tier's measurement protocol: loads, answer check, Rally and update
replay over several repetitions, then storage.

Every result goes to one folder of its own, data/results/<tier>-<name>/, through
HONS_RESULTS_DIR, so `benchmark.analyse` reads exactly this campaign. The first
failing step stops the campaign and prints its command. --resume continues it, on the
same cluster only: results from before and after a change would be mixed. Within each
repetition the layouts are rotated, as in Rally's params, so no layout always goes
first.

Every layout is reset once before the first repetition, so all repetitions measure
the same kind of index (a clone) with the campaign's replica count.
Order of one repetition: Rally latency, Rally throughput (both on the untouched 2024
indexes), then per layout: reset, replay, reset (so the next step starts from 2024).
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
from ingest.load.mappings import LAYOUTS

PY = [sys.executable, "-m"]
PROGRESS = "campaign.json"


def _monitored(label: str, command: list[str]) -> list[str]:
    return [*PY, "benchmark.monitor", "--label", label, "--", *command]


def plan(
    tier: str,
    folder: Path,
    layouts: tuple[str, ...],
    repetitions: int,
    loads: int = 0,
    prepare: bool = True,
    batch_events: int = 1000,
    params_args: list[str] = (),
    shards: int | None = None,
    replicas: int = 0,
    load_clients: int = 8,
) -> list[list[str]]:
    def reset(layout: str) -> list[str]:
        cmd = [*PY, "benchmark.replay.reset", "--layout", layout, "--tier", tier]
        return [*cmd, "--replicas", str(replicas)]

    steps: list[list[str]] = []
    for n in range(loads):
        for s in rotated(layouts, n):
            load = [*PY, "ingest.load.index_bulk", "--layout", s, "--tier", tier]
            load += ["--shards", str(shards), "--replicas", str(replicas)]
            load += ["--clients", str(load_clients)]
            steps.append(_monitored(f"load-{s}-l{n}", [*load, "--recreate"]))
    steps.append(
        [*PY, "benchmark.check_answers", "--tier", tier, "--layouts", ",".join(layouts)]
    )
    if prepare:
        for s in layouts:
            steps.append(
                [
                    *PY,
                    "benchmark.replay.reset",
                    "--layout",
                    s,
                    "--tier",
                    tier,
                    "--prepare",
                    # The loads replaced the indexes, so older base- copies are stale
                    *(["--recreate"] if loads else []),
                ]
            )
    steps += [reset(s) for s in layouts]
    for r in range(repetitions):
        params = folder / f"rally-params-r{r}.json"
        steps.append(
            [*PY, "benchmark.rally.params", "--tier", tier, "--repetition", str(r)]
            + ["--layouts", ",".join(layouts), "--out", str(params), *params_args]
        )
        for challenge in ("latency", "throughput"):
            report = folder / f"rally-{challenge}-r{r}.md"
            race = ["bash", "benchmark/rally/race.sh", str(params), str(report)]
            steps.append(
                _monitored(
                    f"rally-{challenge}-r{r}", race + [f"--challenge={challenge}"]
                )
            )
        for s in rotated(layouts, r):
            run = [*PY, "benchmark.replay.run", "--layout", s, "--tier", tier]
            run += ["--batch-events", str(batch_events), "--repetition", str(r)]
            steps += [reset(s), _monitored(f"replay-{s}-r{r}", run), reset(s)]
    storage = [*PY, "benchmark.measure_storage", "--tier", tier]
    steps.append([*storage, "--layouts", ",".join(layouts)])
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
    for p in [p for p in folder.iterdir() if p.is_file() and p.name not in known]:
        (folder / "incomplete").mkdir(exist_ok=True)
        p.replace(folder / "incomplete" / p.name)
    # A replay that stopped midway has changed its indexes: go back to the reset before
    return done - 1 if "benchmark.replay.run" in steps[done] else done


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--tier", required=True)
    p.add_argument("--name", required=True, help="campaign name, e.g. c1")
    p.add_argument("--repetitions", type=int, default=5)
    p.add_argument("--layouts", default=",".join(LAYOUTS))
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
        default=8,
        help="batches each load sends at the same time, equal for every layout",
    )
    p.add_argument(
        "--skip-prepare", action="store_true", help="base- copies already exist"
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
        tuple(args.layouts.split(",")),
        args.repetitions,
        loads=args.loads,
        prepare=not args.skip_prepare,
        batch_events=args.batch_events,
        params_args=shlex.split(args.params_args),
        shards=args.shards,
        replicas=args.replicas,
        load_clients=args.load_clients,
    )
    print(f"Campaign folder {folder}, {len(steps)} steps")
    if args.dry_run:
        for i, cmd in enumerate(steps, 1):
            print(f"{i:>3}  {shlex.join(cmd)}")
        return 0
    commands = [shlex.join(cmd).replace(sys.executable, "python") for cmd in steps]
    if args.resume:
        skip = _resume(folder, steps, commands)
        print(f"Resuming at step {skip + 1}")
    else:
        if folder.exists() and any(folder.iterdir()):
            sys.exit(f"{folder} already holds results: pick a new --name or --resume")
        folder.mkdir(parents=True, exist_ok=True)
        skip = 0
        _save_progress(folder, commands, 0)
    env = {**os.environ, "HONS_RESULTS_DIR": str(folder)}
    for i, cmd in enumerate(steps[skip:], skip + 1):
        print(f"\n=== step {i}/{len(steps)}: {shlex.join(cmd)}", flush=True)
        if subprocess.run(cmd, env=env).returncode != 0:
            sys.exit(f"Step {i} failed: {shlex.join(cmd)}")
        _save_progress(folder, commands, i)
    print(
        f"\nDone. Next: python -m benchmark.analyse {folder} --tier {args.tier} "
        f"--layouts {args.layouts}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
