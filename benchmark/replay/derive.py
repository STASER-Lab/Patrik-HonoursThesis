"""Work out each layout's update-replay writes from 2024 records and later events.

The 2024 records are loaded into a Folder, and each later event, in time order, is
folded in with the same code as the batch build. The documents the event could
change are built before and after with the batch build's functions, and only those
that differ are written: one line per event, with the bulk operations every layout
needs for it. Replay then times only sending them.

To bound memory, events are spilled to `--buckets` files by repository and each
bucket is derived with only its own 2024 records. Every record except a person
belongs to one repository, so this is exact. People span repositories, so person
documents are derived in a separate pass over all events in time order, while the
buckets' writes are merged back into that order.
"""

from __future__ import annotations

import argparse
import gzip
import heapq
import json
import re
import shutil
import sys
import tempfile
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from pathlib import Path

from ingest.cli import add_buckets, check_buckets, read_repo_list, require_repo_list
from ingest.common import get
from ingest.load.build_bulk import (
    NESTED_LIMIT,
    bulk_target,
    copy_link_parents,
    copy_parent,
    nested_count,
    read_records,
    record_key,
    s3_issue,
    s3_pr,
    s5_document,
    s5_id,
    spill,
)
from ingest.load.mappings import (
    LAYOUTS,
    THREAD_ENTITIES,
    entity_mappings,
    index_name,
)
from ingest.paths import tier_dir
from ingest.transform.build_records import accepted
from ingest.transform.fold import ENTITIES, Folder, comment_key, key
from ingest.transform.links import links_for
from ingest.transform.screen import Screen
from ingest.transform.validate import Validator

MISSING = object()  # what `old` holds for a record that the event creates
_USERS = (
    "actor",
    "payload.issue.user",
    "payload.pull_request.user",
    "payload.comment.user",
    "payload.review.user",
)
_HOUR = re.compile(r"(\d{4}-\d{2}-\d{2})-(\d{1,2})\.json\.gz$")


def hour_order(files: Iterable[Path]) -> list[Path]:
    """GH Archive hour files in time order (a plain sort puts hour 10 before 2)"""

    def day_and_hour(path: Path) -> tuple[str, int]:
        m = _HOUR.search(path.name)
        if not m:
            raise ValueError(f"not a GH Archive hour file: {path.name}")
        return m.group(1), int(m.group(2))

    return sorted(files, key=day_and_hour)


def events_in_order(
    files: Iterable[Path], keep: set[int] | None, counts: Counter
) -> Iterator[dict]:
    """Accepted events, sorted by (created_at, id) within each hour, hours in order.
    An event filed in a later hour but older than the state is ignored by the
    Folder's version check, exactly as in the batch build."""
    screen, validate = Screen(), Validator()
    for path in hour_order(files):
        events = accepted([path], keep, screen, validate, counts)
        yield from sorted(events, key=lambda e: (e["created_at"], int(e["id"])))
    counts["duplicates"] = validate.rejected["duplicate event id"]
    counts["rejected"] = sum(validate.rejected.values())


class State:
    """Folder plus the indexes needed to find the documents an event can change"""

    def __init__(self, records: dict[str, Iterable[dict]]):
        self.folder = Folder()
        recs = self.folder.records
        for entity in ENTITIES:
            for r in records.get(entity, ()):
                recs[entity][record_key(entity, r)] = r
        self.comments = defaultdict(list)  # ("issue"|"pr", parent key) -> ids
        self.reviews = defaultdict(list)  # pr key -> ids
        self.links_of = defaultdict(set)  # pr key -> link keys
        self.links_to = defaultdict(set)  # target key -> link keys
        self.prs_of_repo = defaultdict(set)
        for cid, c in recs["comment"].items():
            self.comments[c["parent_type"], c["parent_key"]].append(cid)
        for rid, r in recs["review"].items():
            self.reviews[r["pr_key"]].append(rid)
        for lk, ln in recs["link"].items():
            self.links_of[ln["pr_key"]].add(lk)
            self.links_to[ln["issue_key"]].add(lk)
        for pk, pr in recs["pull_request"].items():
            self.prs_of_repo[pr["repo_id"]].add(pk)

    def children(self, kind: str, k) -> list:
        """The ids of one parent's comments, reviews or links, in a fixed order"""
        if kind == "links":
            return sorted(self.links_of.get(k, ()))
        table = {"comments": self.comments, "reviews": self.reviews}[kind]
        return list(table.get(k, ()))

    def repo_name(self, rid: int) -> str:
        return self.folder.records["repository"][rid].get("name", "").lower()


class View:
    """Records and child lists as they were before the event (`old` holds what the
    event changed) or as they are now"""

    def __init__(self, state: State, old: dict, old_lists: dict, before: bool):
        self.state, self.before = state, before
        self.old, self.old_lists = old, old_lists

    def rec(self, entity: str, k) -> dict | None:
        if self.before and (entity, k) in self.old:
            r = self.old[entity, k]
            return None if r is MISSING else r
        return self.state.folder.records[entity].get(k)

    def ids(self, kind: str, k) -> list:
        if self.before and (kind, k) in self.old_lists:
            return self.old_lists[kind, k]
        return self.state.children(kind, k)


def document(layout: str, entity: str, k, v: View) -> dict | None:
    """The document `layout` stores for one record, built as build_bulk builds it"""
    r = v.rec(entity, k)
    if r is None:
        return None
    if layout == "s5" and entity in THREAD_ENTITIES:
        return s5_document(entity, r)
    if layout == "s2":
        if entity == "comment":
            parent = "pull_request" if r["parent_type"] == "pr" else "issue"
            return copy_parent(r, v.rec(parent, r["parent_key"]))
        if entity == "review":
            return copy_parent(r, v.rec("pull_request", r["pr_key"]))
        if entity == "link":
            return copy_link_parents(
                r, v.rec("pull_request", r["pr_key"]), v.rec("issue", r["issue_key"])
            )
    if layout == "s3":
        if entity == "issue":
            kids = [v.rec("comment", c) for c in v.ids("comments", ("issue", k))]
            return s3_issue(r, kids)
        if entity == "pull_request":
            return s3_pr(
                r,
                [v.rec("comment", c) for c in v.ids("comments", ("pr", k))],
                [v.rec("review", x) for x in v.ids("reviews", k)],
                [v.rec("link", x) for x in v.ids("links", k)],
            )
    return r


def _s3_target(entity: str, k, v: View) -> tuple[str, object]:
    """S3 has no child indexes: a child's change is a change of its parent"""
    if entity in ("issue", "pull_request", "repository", "person"):
        return entity, k
    r = v.rec(entity, k)
    if entity == "comment":
        parent = "pull_request" if r["parent_type"] == "pr" else "issue"
        return parent, r["parent_key"]
    return "pull_request", r["pr_key"]  # review or link


def _persons(ev: dict) -> list[int]:
    """The people an event touches, once each, in a fixed order"""
    return list(
        dict.fromkeys(u for p in _USERS if (u := get(ev, f"{p}.id")) is not None)
    )


def _op(layout: str, tier: str, entity: str, k, new: dict | None, prev: dict | None):
    """The bulk operation that turns `prev` into `new`, or None if there is none.
    Returns (operation, Lucene docs, source bytes, 1 if over the nested limit)."""
    if new == prev:  # also when there was none and there still is none
        return None
    in_thread = layout == "s5" and entity in THREAD_ENTITIES
    doc_id = s5_id(entity, k) if in_thread else str(k)
    target = bulk_target(doc_id, prev if new is None else new)
    meta = {"_index": index_name(layout, tier, entity)} | target
    if new is None:
        return [{"delete": meta}], 1, 0, 0
    src = json.dumps(new, ensure_ascii=False)
    n = nested_count(new) if layout == "s3" else 0
    return [{"index": meta}, src], 1 + n, len(src.encode()), int(n > NESTED_LIMIT)


class Deriver:
    """Writes per event. With persons=False, person documents are left out, for a
    pass over one repository bucket (People derives them)."""

    def __init__(
        self, state: State, layouts: Iterable[str], tier: str, persons: bool = True
    ):
        self.state, self.layouts, self.tier = state, tuple(layouts), tier
        self.persons = persons

    def _parent_and_child(self, ev: dict, rid: int) -> tuple[tuple, tuple | None]:
        """(entity, key) of the event's issue or PR, and of its comment or review"""
        event_type, payload = ev["type"], ev["payload"]
        child = None
        if event_type == "IssuesEvent":
            parent = ("issue", key(rid, payload["issue"]["number"]))
        elif event_type == "IssueCommentEvent":
            is_pr = bool(payload["issue"].get("pull_request"))
            parent = (
                "pull_request" if is_pr else "issue",
                key(rid, payload["issue"]["number"]),
            )
            child = ("comment", comment_key("issue_comment", payload["comment"]["id"]))
        else:
            parent = ("pull_request", key(rid, payload["pull_request"]["number"]))
            if event_type == "PullRequestReviewEvent":
                child = ("review", payload["review"]["id"])
            elif event_type == "PullRequestReviewCommentEvent":
                child = (
                    "comment",
                    comment_key("review_comment", payload["comment"]["id"]),
                )
        return parent, child

    def apply(self, ev: dict) -> tuple[dict, dict, dict[str, list]]:
        """Fold one event. Returns the changed records, the changed child lists and,
        per layout, the candidate (entity, key) documents in write order."""
        s, recs = self.state, self.state.folder.records
        rid = ev["repo"]["id"]
        parent, child = self._parent_and_child(ev, rid)
        touched = [("repository", rid), *(("person", p) for p in _persons(ev)), parent]
        if child:
            touched.append(child)
        old = {}
        for entity, k in touched:
            r = recs[entity].get(k)
            old[entity, k] = MISSING if r is None else dict(r)
        entity, pkey = parent
        is_pr = entity == "pull_request"
        thread = ("pr" if is_pr else "issue", pkey)  # how a comment names its parent
        old_lists = {("comments", thread): s.children("comments", thread)}
        if is_pr:
            for kind in ("reviews", "links"):
                old_lists[kind, pkey] = s.children(kind, pkey)

        s.folder.add(ev)
        recs["repository"][rid]["events"] = old["repository", rid]["events"]

        if child and old[child] is MISSING:
            if child[0] == "comment":
                s.comments[thread].append(child[1])
            else:
                s.reviews[pkey].append(child[1])
        new_parent = old[parent] is MISSING
        if new_parent and is_pr:
            s.prs_of_repo[rid].add(pkey)

        relink = set()
        if is_pr and (new_parent or old[parent]["body"] != recs[entity][pkey]["body"]):
            relink.add(pkey)
        # Links are matched on the repository's name, so a rename can change them all
        if old["repository", rid]["name"].lower() != s.repo_name(rid):
            relink |= s.prs_of_repo[rid]
        changed_links = []
        for pk in sorted(relink):
            changed_links += self._relink(pk, old, old_lists)
        if new_parent:
            changed_links += self._retarget(pkey, old)

        changed = [t for t in touched if self.persons or t[0] != "person"]
        changed += [("link", lk) for lk in changed_links]
        plan = dict.fromkeys(self.layouts, changed)
        if "s2" in plan and not new_parent:
            plan["s2"] = changed + self._copies(thread)
        if "s3" in plan:
            before = View(s, old, old_lists, True)
            after = View(s, old, old_lists, False)
            plan["s3"] = [
                _s3_target(e, k, before if after.rec(e, k) is None else after)
                for e, k in changed
            ]
        unique = {layout: list(dict.fromkeys(docs)) for layout, docs in plan.items()}
        return old, old_lists, unique

    def _relink(self, pk: str, old: dict, old_lists: dict) -> list[str]:
        """Read the PR's body again. Returns the links that changed."""
        s, recs = self.state, self.state.folder.records
        pr = recs["pull_request"][pk]
        new = links_for(
            pr, s.repo_name(pr["repo_id"]), recs["issue"], recs["pull_request"]
        )
        keys = s.links_of.get(pk, set())
        old_lists.setdefault(("links", pk), sorted(keys))
        out = []
        for lk in sorted(keys | new.keys()):
            before = recs["link"].get(lk)
            if before == new.get(lk):
                continue
            old.setdefault(("link", lk), MISSING if before is None else dict(before))
            if lk in new:
                recs["link"][lk] = new[lk]
                s.links_to[new[lk]["issue_key"]].add(lk)
            else:
                del recs["link"][lk]
                s.links_to[before["issue_key"]].discard(lk)
            out.append(lk)
        s.links_of[pk] = set(new)
        return out

    def _retarget(self, target: str, old: dict) -> list[str]:
        """A link to an issue or PR that first appears now changes its target_type
        (and its S2 copies). Returns the links that changed."""
        recs = self.state.folder.records
        kind = "issue" if target in recs["issue"] else "pr"
        out = []
        for lk in sorted(self.state.links_to.get(target, ())):
            ln = recs["link"][lk]
            if ln["target_type"] != kind:
                old.setdefault(("link", lk), dict(ln))
                recs["link"][lk] = ln | {"target_type": kind}
                out.append(lk)
        return out

    def _copies(self, thread: tuple[str, str]) -> list:
        """S2 documents holding copies of this parent's fields"""
        s, (kind, pkey) = self.state, thread
        out = [("comment", c) for c in s.children("comments", thread)]
        if kind == "pr":
            out += [("review", r) for r in s.children("reviews", pkey)]
            out += [("link", lk) for lk in s.children("links", pkey)]
        else:
            out += [("link", lk) for lk in sorted(s.links_to.get(pkey, ()))]
        return out

    def writes(self, ev: dict) -> dict[str, dict]:
        """Per layout: {"ops": [[action] or [action, source]], "docs", "bytes",
        "over"}, where "over" counts the documents over the nested limit"""
        old, old_lists, plan = self.apply(ev)
        before = View(self.state, old, old_lists, True)
        after = View(self.state, old, old_lists, False)
        out = {}
        for layout, candidates in plan.items():
            w = {"ops": [], "docs": 0, "bytes": 0, "over": 0}
            for entity, k in candidates:
                new = document(layout, entity, k, after)
                prev = document(layout, entity, k, before)
                _add(w, _op(layout, self.tier, entity, k, new, prev))
            out[layout] = w
        return out


def _add(w: dict, op, at: int | None = None) -> None:
    """Add one operation from `_op` to an event's writes, at the end or at `at`"""
    if op is None:
        return
    action, docs, nbytes, over = op
    if at is None:
        w["ops"].append(action)
    else:
        w["ops"].insert(at, action)
    w["docs"] += docs
    w["bytes"] += nbytes
    w["over"] += over


class People(Folder):
    """Person records only: folds every event, but keeps nothing else"""

    def __init__(self, persons: Iterable[dict]):
        super().__init__()
        self.records["person"] = {r["person_id"]: r for r in persons}

    def _upsert(self, entity: str, k, version, fields: dict) -> dict:
        if entity == "person":
            return super()._upsert(entity, k, version, fields)
        rec = self.records[entity].setdefault(k, {})
        rec.update(fields)
        return rec

    def ops(self, ev: dict, layouts: Iterable[str], tier: str) -> dict[str, list]:
        """Fold one event. Per layout, the person operations it needs, in order."""
        recs = self.records["person"]
        persons = _persons(ev)
        old = {p: dict(r) if (r := recs.get(p)) is not None else None for p in persons}
        self.add(ev)
        for e in ENTITIES:
            if e != "person":
                self.records[e].clear()
        return {
            s: [
                op
                for p in persons
                if (op := _op(s, tier, "person", p, recs[p], old[p]))
            ]
            for s in layouts
        }


def final_counts(state: State, layout: str, tier: str) -> dict[str, int]:
    """Documents per index. S3's children are inside their parents, so not counted."""
    counts = Counter({index_name(layout, tier, e): 0 for e in entity_mappings(layout)})
    for entity in ENTITIES:
        if (index := index_name(layout, tier, entity)) in counts:
            counts[index] += len(state.folder.records[entity])
    return dict(counts)


def _read_gz(path: Path) -> Iterator:
    with gzip.open(path, "rt") as f:
        yield from map(json.loads, f)


def _merged(paths: list[Path]) -> Iterator:
    """[position, item] lines from several files, back in position order"""
    return heapq.merge(*(_read_gz(p) for p in paths), key=lambda line: line[0])


def run(
    files: list[Path],
    records_dir: Path,
    out: Path,
    tier: str,
    layouts: Iterable[str] = LAYOUTS,
    keep: set[int] | None = None,
    buckets: int = 1,
    work: Path | None = None,
) -> dict:
    """Derive every layout's writes into `out`, using `buckets` repository buckets,
    and return the summary. The spilled files go to a temporary folder in `work`
    (default `out`)."""
    if buckets < 1:
        raise ValueError("buckets must be at least 1")
    layouts = tuple(layouts)
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="buckets-", dir=work or out) as tmp:
        spilled = Path(tmp)
        # Only repositories in the 2024 index can be replayed.
        known = {r["repo_id"] for r in read_records(records_dir, "repository")}
        keep = known if keep is None else keep & known
        counts = spill_events(files, keep, spilled, buckets)
        record_dirs = spill(
            records_dir, spilled / "records", buckets, ("repository", *THREAD_ENTITIES)
        )
        expected = {s: Counter() for s in layouts}
        for i, rdir in enumerate(record_dirs):
            for s, c in derive_bucket(spilled, i, rdir, tier, layouts).items():
                expected[s].update(c)
            shutil.rmtree(rdir)
        return merge(
            spilled,
            buckets,
            records_dir,
            out,
            tier,
            layouts,
            counts,
            expected,
            len(files),
        )


def spill_events(
    files: list[Path], keep: set[int], work: Path, buckets: int
) -> Counter:
    """Step 1: write accepted events to one file per repository bucket, each with
    its position in time order. Returns the event counts."""
    counts: Counter = Counter()
    spilled = [
        gzip.open(work / f"events-{i}.ndjson.gz", "wt", compresslevel=1)
        for i in range(buckets)
    ]
    try:
        for pos, ev in enumerate(events_in_order(files, keep, counts)):
            counts["events"] += 1
            spilled[ev["repo"]["id"] % buckets].write(json.dumps([pos, ev]) + "\n")
    finally:
        for f in spilled:
            f.close()
    return counts


def derive_bucket(
    work: Path, i: int, records: Path, tier: str, layouts: tuple[str, ...]
) -> dict[str, dict[str, int]]:
    """Step 2: derive bucket i's writes from its own records, without person
    documents. Returns per layout the bucket's final document counts."""
    state = State(
        {e: _read_gz(records / f"{e}.ndjson.gz") for e in ENTITIES if e != "person"}
    )
    deriver = Deriver(state, layouts, tier, persons=False)
    outs = {
        s: gzip.open(work / f"{s}-{i}.ndjson.gz", "wt", compresslevel=1)
        for s in layouts
    }
    try:
        for pos, ev in _read_gz(work / f"events-{i}.ndjson.gz"):
            for s, w in deriver.writes(ev).items():
                line = {"event": ev["id"], "type": ev["type"], **w}
                outs[s].write(json.dumps([pos, line], ensure_ascii=False) + "\n")
    finally:
        for f in outs.values():
            f.close()
    return {s: final_counts(state, s, tier) for s in layouts}


def merge(
    work: Path,
    buckets: int,
    records_dir: Path,
    out: Path,
    tier: str,
    layouts: tuple[str, ...],
    counts: Counter,
    expected: dict[str, Counter],
    n_files: int,
) -> dict:
    """Step 3: merge the buckets' writes back into time order, adding person
    documents from a pass over all events, and write the summaries."""
    people = People(read_records(records_dir, "person"))
    totals = {s: Counter() for s in layouts}
    by_type = {s: defaultdict(Counter) for s in layouts}
    files = [work / f"events-{i}.ndjson.gz" for i in range(buckets)]
    streams = {
        s: _merged([work / f"{s}-{i}.ndjson.gz" for i in range(buckets)])
        for s in layouts
    }
    files_out = {}
    for s in layouts:
        (out / s).mkdir(parents=True, exist_ok=True)
        files_out[s] = open(out / s / "writes.ndjson", "w")
    try:
        for pos, ev in _merged(files):
            person_ops = people.ops(ev, layouts, tier)
            for s in layouts:
                got, line = next(streams[s])
                if got != pos:
                    raise RuntimeError(f"{s}: expected event {pos}, got {got}")
                # Persons follow the repository, as in an unbucketed derive
                ops = line["ops"]
                at = int(
                    bool(ops) and _index_of(ops[0]) == index_name(s, tier, "repository")
                )
                for j, op in enumerate(person_ops[s]):
                    _add(line, op, at + j)
                files_out[s].write(json.dumps(line, ensure_ascii=False) + "\n")
                n_ops = len(ops)
                for c in (totals[s], by_type[s][ev["type"]]):
                    c["events"] += 1
                    c["ops"] += n_ops
                    c["docs"] += line["docs"]
                    c["bytes"] += line["bytes"]
                totals[s]["deletes"] += sum("delete" in o[0] for o in ops)
                totals[s]["zero_write_events"] += n_ops == 0
                totals[s]["docs_over_nested_limit"] += line["over"]
    finally:
        for f in files_out.values():
            f.close()

    def per_event(total: Counter) -> dict:
        events = total["events"] or 1
        return {
            **total,
            "ops_per_event": round(total["ops"] / events, 3),
            "docs_per_event": round(total["docs"] / events, 3),
            "bytes_per_event": round(total["bytes"] / events, 1),
        }

    n_people = len(people.records["person"])
    summary = {"tier": tier, "files": n_files, "events": dict(counts)}
    for s in layouts:
        layout_summary = {
            "layout": s,
            **per_event(totals[s]),
            "by_type": {t: per_event(c) for t, c in sorted(by_type[s].items())},
            "expected_counts": {
                index_name(s, tier, e): n_people
                if e == "person"
                else expected[s][index_name(s, tier, e)]
                for e in entity_mappings(s)
            },
        }
        (out / s / "summary.json").write_text(json.dumps(layout_summary, indent=2))
        summary[s] = layout_summary
    return summary


def _index_of(op: list) -> str:
    return next(iter(op[0].values()))["_index"]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("folder", type=Path, help="GH Archive hour files to replay")
    p.add_argument("--tier", required=True)
    p.add_argument("--layout", choices=LAYOUTS + ("all",), default="all")
    p.add_argument("--repos", type=Path, help="the tier's repository id file")
    add_buckets(p)
    args = p.parse_args(argv)
    check_buckets(p, args)
    require_repo_list(p, args.tier, args.repos)

    records = tier_dir(args.tier, "records")
    out = tier_dir(args.tier, "replay")
    files = list(args.folder.glob("*.json.gz"))
    if not files:
        sys.exit(f"No *.json.gz files in {args.folder}")
    layouts = LAYOUTS if args.layout == "all" else (args.layout,)
    summary = run(
        files,
        records,
        out,
        args.tier,
        layouts,
        read_repo_list(args.repos),
        args.buckets,
        args.work,
    )
    text = json.dumps(summary, indent=2)
    (out / "summary.json").write_text(text)
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
