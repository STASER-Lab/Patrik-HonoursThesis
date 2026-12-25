"""GitHub events and files that several test modules build"""

import gzip
import json

REPO = {"id": 10, "name": "org/proj"}
ALICE = {"id": 1, "login": "alice.r", "type": "User"}
BOB = {"id": 2, "login": "bob62", "type": "User"}

T24 = "2024-01-10T10:00:00Z"
T25 = "2025-01-10T10:00:00Z"


def ev(eid, event_type, created_at, payload, actor=ALICE):
    return {
        "id": str(eid),
        "type": event_type,
        "created_at": created_at,
        "actor": actor,
        "repo": REPO,
        "payload": payload,
    }


def pr_obj(
    number=5, body="b", state="open", merged_at=None, closed_at=None, fork=False
):
    return {
        "number": number,
        "id": 999,
        "user": ALICE,
        "title": "Fix",
        "body": body,
        "state": state,
        "created_at": T24,
        "closed_at": closed_at,
        "merged_at": merged_at,
        "base": {"repo": {"id": REPO["id"], "fork": fork}},
    }


def pr_event(eid=1, at=T24, number=5, **fields):
    pr = pr_obj(number, **fields)
    payload = {"action": "opened", "number": number, "pull_request": pr}
    return ev(eid, "PullRequestEvent", at, payload)


def pr_merged(eid=3, at="2024-01-10T12:00:00Z", **fields):
    return pr_event(eid, at, state="closed", merged_at=at, closed_at=at, **fields)


def issue_event(eid, number, at=T25, state="open"):
    issue = {
        "number": number,
        "id": 500 + number,
        "user": ALICE,
        "title": "Bug",
        "body": "x",
        "state": state,
        "created_at": T24,
        "closed_at": None,
    }
    return ev(eid, "IssuesEvent", at, {"action": "opened", "issue": issue})


def comment_on_pr(eid=2, user=BOB, at="2024-01-10T11:00:00Z", cid=77, number=5):
    issue_view = {
        "number": number,
        "id": 12345,
        "user": ALICE,
        "title": "Fix",
        "body": "b",
        "state": "open",
        "created_at": T24,
        "closed_at": None,
        "pull_request": {"url": "x", "merged_at": None},
    }
    comment = {"id": cid, "user": user, "body": "LGTM", "created_at": at}
    payload = {"action": "created", "issue": issue_view, "comment": comment}
    return ev(eid, "IssueCommentEvent", at, payload, actor=user)


def comment_on_issue(eid=2, **options):
    """GitHub sends the same event for both. Only `pull_request` tells them apart."""
    event = comment_on_pr(eid, **options)
    del event["payload"]["issue"]["pull_request"]
    return event


def review_event(eid, rid=88, at=T24, state="APPROVED"):
    review = {
        "id": rid,
        "user": BOB,
        "state": state,
        "body": "ok",
        "submitted_at": at,
    }
    payload = {"action": "created", "pull_request": pr_obj(), "review": review}
    return ev(eid, "PullRequestReviewEvent", at, payload, actor=BOB)


def in_repo(event, repo_id):
    return {**event, "repo": {"id": repo_id, "name": f"org/r{repo_id}"}}


def two_repos():
    """2024: Alice opens a PR in repo 10 and in repo 11, and Bob comments on both.
    Window: Bob renames, then comments in both repositories, which 2 buckets derive
    separately."""
    renamed = {**BOB, "login": "bob-renamed"}
    y24 = [in_repo(pr_event(1), r) for r in (10, 11)]
    y24 += [in_repo(comment_on_pr(2 + r, cid=r), r) for r in (10, 11)]
    window = [
        in_repo(
            comment_on_pr(20 + i, renamed, f"2025-01-10T10:0{5 + i}:00Z", 90 + i), r
        )
        for i, r in enumerate((11, 10, 11, 10))
    ]
    return y24, window


def write_gz(path, items):
    """An hour file as GH Archive writes it. Text items are written as they are."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt") as f:
        for item in items:
            is_text = isinstance(item, str)
            f.write(item if is_text else json.dumps(item, separators=(",", ":")))
            f.write("\n")
    return path


def write_records(folder, entity, records):
    folder.mkdir(parents=True, exist_ok=True)
    lines = "".join(json.dumps(r) + "\n" for r in records)
    (folder / f"{entity}.ndjson").write_text(lines)
