from types import SimpleNamespace

from benchmark import measure_storage


def test_storage_counts_only_live_segments_of_primary_shards():
    def segment(size, search=True):
        return {"size_in_bytes": size, "num_docs": 5, "search": search}

    def shard(size):
        # Merged away, but its files are not deleted yet
        old = segment(7e6, search=False)
        primary = {"routing": {"primary": True}, "segments": {"a": segment(size)}}
        primary["segments"]["old"] = old
        replica = {"routing": {"primary": False}, "segments": {"a": segment(size)}}
        return [replica, primary]

    segments = {"indices": {"x": {"shards": {"10": shard(10e6), "2": shard(2e6)}}}}
    disk = {"indices": {"x": {"primaries": {"store": {"size_in_bytes": 26e6}}}}}
    es = SimpleNamespace(
        indices=SimpleNamespace(stats=lambda **kw: disk, segments=lambda **kw: segments)
    )
    assert measure_storage.store_stats(es, ["x"])["x"] == {
        "store_mb": 12,
        "disk_mb": 26,
        "segments": 2,
        "lucene_docs": 10,
        "primary_shards_mb": [2, 10],
    }
