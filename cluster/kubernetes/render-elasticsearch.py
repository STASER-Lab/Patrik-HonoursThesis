"""Fill in elasticsearch.yaml's node count, memory limit and heap, and print it.

Usage: python3 render-elasticsearch.py --nodes 4 --memory 2Gi --heap 1g
Standard library only, so it runs with any Python 3 on the machine that applies it.
"""

import argparse
import re
import sys
from pathlib import Path
from string import Template

TEMPLATE = Path(__file__).with_name("elasticsearch.yaml")
# Above about 31 GB the JVM loses compressed object pointers
MAX_HEAP_MB = 31 * 1024
# Off-heap memory (direct buffers, metaspace, threads) needs room in the limit
MIN_OFF_HEAP_MB = 1024


def megabytes(value: str, units: dict[str, int]) -> int:
    m = re.fullmatch(r"([1-9]\d*)(" + "|".join(units) + ")", value)
    if not m:
        raise ValueError(f"{value!r}: expected a whole number and one of {list(units)}")
    return int(m.group(1)) * units[m.group(2)]


def render(nodes: int, memory: str, heap: str, template: str) -> str:
    if nodes < 1:
        raise ValueError("--nodes must be at least 1")
    memory_mb = megabytes(memory, {"Gi": 1024, "Mi": 1})
    heap_mb = megabytes(heap, {"g": 1024, "m": 1})
    if heap_mb > MAX_HEAP_MB:
        raise ValueError(f"--heap {heap} is above 31g")
    if memory_mb - heap_mb < MIN_OFF_HEAP_MB:
        raise ValueError(f"--heap {heap} leaves less than 1Gi of --memory {memory}")
    return Template(template).substitute(nodes=nodes, memory=memory, heap=heap)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--nodes", type=int, required=True)
    p.add_argument("--memory", required=True, help="pod memory limit, e.g. 48Gi")
    p.add_argument("--heap", required=True, help="JVM heap, e.g. 16g")
    args = p.parse_args(argv)
    try:
        text = render(args.nodes, args.memory, args.heap, TEMPLATE.read_text())
    except ValueError as e:
        p.error(str(e))
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
