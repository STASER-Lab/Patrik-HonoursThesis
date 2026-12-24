import gzip
import http.client
import io
import json
import urllib.error
from datetime import datetime

from ingest.extract import download_hours as dl
from ingest.transform.build_records import run as build_records

from .test_transform import pr_opened

H = datetime(2024, 1, 10, 5)


def serve(monkeypatch, response):
    def fetch(url):
        if isinstance(response, Exception):
            raise response
        return io.BytesIO(response)

    monkeypatch.setattr(dl, "fetch", fetch)


def test_hour_range_is_end_exclusive():
    hours = list(dl.hour_range(datetime(2024, 1, 10), datetime(2024, 1, 11)))
    assert len(hours) == 24
    assert hours[0].hour == 0 and hours[-1].hour == 23


def test_truncated_download_is_not_kept(tmp_path, monkeypatch):
    good = gzip.compress(b'{"id":"1"}\n' * 1000)
    serve(monkeypatch, good[: len(good) // 2])
    assert dl.download_hour(H, tmp_path).status == "failed"
    assert not list(tmp_path.iterdir())
    serve(monkeypatch, good)
    assert dl.download_hour(H, tmp_path).status == "ok"


def test_transfer_cut_off_midway_is_a_failed_hour(tmp_path, monkeypatch):
    class Cut(io.BytesIO):
        def read(self, *args):
            raise http.client.IncompleteRead(b"partial")

    monkeypatch.setattr(dl, "fetch", lambda url: Cut())
    result = dl.download_hour(H, tmp_path)
    assert result.status == "failed" and "IncompleteRead" in result.detail
    assert not list(tmp_path.iterdir())


def test_404_is_recorded_as_missing(tmp_path, monkeypatch):
    serve(monkeypatch, urllib.error.HTTPError("u", 404, "Not Found", {}, None))
    assert dl.download_hour(H, tmp_path).status == "missing"


def test_a_filtered_download_gives_the_same_records(tmp_path, monkeypatch):
    """Only lines the transform would skip are dropped, and the rest are unchanged"""

    def event(eid, repo_id, body="x"):
        e = pr_opened(eid=eid)
        e["payload"]["pull_request"]["body"] = body
        return {**e, "repo": {"id": repo_id, "name": f"o/{repo_id}"}}

    push = {"id": "9", "type": "PushEvent", "repo": {"id": 1, "name": "o/1"}}
    decoy = {**push, "payload": {"text": event(8, 1)}}  # another type's marker inside
    lines = [event(1, 1), event(2, 2, "é"), event(3, 3), push, decoy]
    lines += [{**event(4, 1), "repo": None}]
    raw = [json.dumps(e, separators=(",", ":"), ensure_ascii=False) for e in lines]
    raw += ['{"type":"IssuesEvent", not json']
    serve(monkeypatch, gzip.compress(("\n".join(raw) + "\n").encode()))

    out = {}
    for name, repos in (("all", None), ("some", {1, 2})):
        (tmp_path / name).mkdir()
        assert dl.download_hour(H, tmp_path / name, repos).status == "ok"
        assert [p.suffix for p in (tmp_path / name).iterdir()] == [".gz"]
        files = list((tmp_path / name).iterdir())
        s = build_records(files, {1, 2}, tmp_path / f"{name}-records")
        records = (tmp_path / f"{name}-records").glob("*.ndjson")
        out[name] = {p.name: p.read_text() for p in records}
        kept = gzip.decompress(files[0].read_bytes()).decode().splitlines()
        assert (s["events_accepted"], s["events_unparseable"]) == (2, 1)
    assert out["some"] == out["all"]
    assert kept == [raw[0], raw[1], raw[5], raw[6]]
