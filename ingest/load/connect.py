"""Connect to Elasticsearch, and save run results with the environment they ran in

Connection settings come from ES_URL, ES_API_KEY, ES_USER, ES_PASSWORD and ES_CA_CERTS,
or from elastic-start-local's .env file.
"""

from __future__ import annotations

import json
import os
import platform
import subprocess
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path

from elasticsearch import Elasticsearch

from ingest.common import get

# Seconds. The client's own default is 10, but a refresh after a large load or a wait
# for replicas takes minutes, and giving up early would stop a campaign
REQUEST_TIMEOUT = 3600

RESULTS_DIR = Path(os.getenv("HONS_RESULTS_DIR", "data/results"))


def read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            name, value = line.split("=", 1)
            values[name.strip()] = value.strip().strip("\"'")
    # elastic-start-local's .env refers to other entries as ${NAME}
    for name, value in values.items():
        for other, other_value in values.items():
            value = value.replace(f"${{{other}}}", other_value)
        values[name] = value
    return values


def settings_from(env_file: Path | None = None) -> dict[str, str | None]:
    """Environment variables win over the env file. An API key wins over a user and
    password. With neither, the client connects without authentication."""
    file = read_env_file(env_file) if env_file else {}
    return {
        "url": os.getenv("ES_URL")
        or file.get("ES_LOCAL_URL")
        or "http://localhost:9200",
        "api_key": os.getenv("ES_API_KEY") or file.get("ES_LOCAL_API_KEY") or None,
        "user": os.getenv("ES_USER") or ("elastic" if env_file else None),
        "password": os.getenv("ES_PASSWORD") or file.get("ES_LOCAL_PASSWORD") or None,
        "ca_certs": os.getenv("ES_CA_CERTS") or file.get("ES_CA_CERTS") or None,
    }


def client(
    env_file: Path | None = None,
    request_timeout: float = REQUEST_TIMEOUT,
    connections: int = 10,
) -> Elasticsearch:
    """`connections` is how many requests can be open at once and reused after"""
    settings = settings_from(env_file)
    options = {"request_timeout": request_timeout, "connections_per_node": connections}
    if settings["ca_certs"]:
        options["ca_certs"] = settings["ca_certs"]
    if settings["api_key"]:
        options["api_key"] = settings["api_key"]
    elif settings["user"] and settings["password"]:
        options["basic_auth"] = (settings["user"], settings["password"])
    return Elasticsearch(settings["url"], **options)


def code_version() -> str | None:
    """The commit the code is at, with -dirty if tracked files were changed since"""
    describe = ["git", "describe", "--tags", "--always", "--long", "--dirty"]
    run = subprocess.run(
        describe, cwd=Path(__file__).parent, capture_output=True, text=True
    )
    return run.stdout.strip() or None


def environment(es) -> dict:
    info = es.info()["version"]
    return {
        "recorded_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "host": platform.node(),
        "code": code_version(),
        "python": platform.python_version(),
        "elasticsearch_client": version("elasticsearch"),
        "elasticsearch_server": info["number"],
        "elasticsearch_build": info.get("build_hash"),
        "cluster": cluster(es),
    }


def cluster(es) -> dict:
    """The cluster's shape as Elasticsearch reports it: node count and, per node, the
    processors, the heap and the container memory limit (None when unlimited)"""
    info = es.nodes.info(
        metric="os", filter_path="nodes.*.name,nodes.*.os.allocated_processors"
    )["nodes"]
    stats = es.nodes.stats(
        metric="jvm,os",
        filter_path="nodes.*.jvm.mem.heap_max_in_bytes,"
        "nodes.*.os.cgroup.memory.limit_in_bytes",
    )["nodes"]
    nodes = {}
    for node_id, node in sorted(info.items(), key=lambda kv: kv[1]["name"]):
        node_stats = stats.get(node_id)
        heap = get(node_stats, "jvm.mem.heap_max_in_bytes")
        limit = get(node_stats, "os.cgroup.memory.limit_in_bytes")
        nodes[node["name"]] = {
            "processors": get(node, "os.allocated_processors"),
            "heap_max_mb": None if heap is None else round(heap / 2**20),
            "memory_limit_mb": _limit_mb(limit),
        }
    return {"node_count": len(nodes), "nodes": nodes}


def _limit_mb(limit) -> int | None:
    """cgroups report no limit as "max" or as a huge number"""
    if limit is None or not str(limit).isdigit() or int(limit) >= 2**60:
        return None
    return round(int(limit) / 2**20)


def save_result(name: str, es, data: dict) -> Path:
    """Write <RESULTS_DIR>/<name>-<time>.json and return its path"""
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    path = RESULTS_DIR / f"{name}-{datetime.now(UTC):%Y%m%d-%H%M%S}.json"
    path.write_text(json.dumps({"environment": environment(es), **data}, indent=2))
    return path
