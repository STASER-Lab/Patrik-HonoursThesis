import json

import pytest

from ingest.transform.bots import is_bot_account
from ingest.transform.build_records import main, run
from ingest.transform.fold import Folder
from ingest.transform.links import add_links, find_references
from ingest.transform.screen import Screen
from ingest.transform.validate import Validator, check

from .factories import (
    ALICE,
    BOB,
    comment_on_issue,
    comment_on_pr,
    ev,
    in_repo,
    pr_event,
    pr_merged,
    pr_obj,
    review_event,
    write_gz,
)

BOT = {"id": 3, "login": "dependabot[bot]", "type": "Bot"}
IN_TIER, OUTSIDE = 10, 99


def fold(*events):
    f = Folder()
    for e in events:
        assert check(e) is None
        f.add(e)
    return f


def test_screen_passes_only_five_type_events(tmp_path):
    lookalike = {
        "id": "9",
        "type": "PushEvent",
        "payload": {"note": 'quoted "type":"IssuesEvent" here'},
    }
    path = write_gz(
        tmp_path / "2024-01-10-0.json.gz",
        [
            pr_event(1),
            {"id": "2", "type": "PushEvent"},
            lookalike,
            '{"type":"IssuesEvent", broken',
            '["type":"IssuesEvent"]',
            '[{"type":"IssuesEvent"}]',
        ],
    )
    screen = Screen()
    assert [e["id"] for e in screen([path])] == ["1"]
    assert screen.counts == {"passed": 1, "other_types": 2, "unparseable": 3}


def test_validation_rejects_invalid_events():
    assert check({**pr_event(), "payload": {}}) == "empty payload"
    assert (
        check({**pr_event(), "created_at": "yesterday"}) == "bad timestamp created_at"
    )
    e = pr_event()
    del e["payload"]["pull_request"]["user"]
    assert check(e) == "missing payload.pull_request.user.id"


def test_duplicate_event_rejected():
    v = Validator()
    assert v(pr_event()) and not v(pr_event())
    assert v.rejected == {"duplicate event id": 1}


def test_pr_events_fold_into_latest_state():
    f = fold(pr_event(), pr_merged())
    pr = f.records["pull_request"]["10/5"]
    assert pr["state"] == "closed" and pr["merged"] is True
    assert pr["merged_at"] == "2024-01-10T12:00:00Z"
    assert len(f.records["pull_request"]) == 1


def test_latest_wins_even_when_events_arrive_out_of_order():
    assert (
        fold(pr_merged(), pr_event()).records["pull_request"]["10/5"]["merged"] is True
    )


def test_issue_comment_on_pr_links_by_number():
    f = fold(pr_event(), comment_on_pr())
    c = f.records["comment"]["77"]
    assert (c["parent_type"], c["parent_key"], c["kind"]) == (
        "pr",
        "10/5",
        "issue_comment",
    )
    assert not f.records["issue"]


def test_comment_alone_creates_parent_pr_from_snapshot():
    assert (
        fold(comment_on_pr()).records["pull_request"]["10/5"]["author_id"]
        == ALICE["id"]
    )


def test_issue_comment_on_issue():
    f = fold(comment_on_issue())
    assert f.records["comment"]["77"]["parent_type"] == "issue"
    assert "10/5" in f.records["issue"] and not f.records["pull_request"]


def test_review_belongs_to_its_pr_with_a_lowercase_state():
    r = fold(pr_event(), review_event(4)).records["review"][88]
    assert (r["state"], r["pr_key"], r["author_id"]) == ("approved", "10/5", BOB["id"])


def test_dismissed_review_wins_even_when_read_first():
    # GH Archive repeats a review when it is dismissed. Hour files are read in
    # text order (hour 10 before hour 2), so the later event can come first.
    approved = review_event(4, at="2024-01-10T02:00:00Z")
    dismissed = review_event(9, at="2024-01-10T10:00:00Z", state="DISMISSED")
    for events in ((approved, dismissed), (dismissed, approved)):
        assert fold(*events).records["review"][88]["state"] == "dismissed"


def test_latest_comment_version_wins_even_when_read_first():
    old = comment_on_pr(2, at="2024-01-10T11:00:00Z")
    new = comment_on_pr(8, at="2024-01-10T11:00:00Z")
    new["created_at"] = "2024-01-10T12:00:00Z"
    new["payload"]["comment"]["body"] = "edited"
    assert fold(new, old).records["comment"]["77"]["body"] == "edited"


def test_review_comment_is_a_pr_comment():
    e = ev(
        6,
        "PullRequestReviewCommentEvent",
        "2024-01-10T11:40:00Z",
        {
            "action": "created",
            "pull_request": pr_obj(),
            "comment": {
                "id": 88,
                "user": BOB,
                "body": "nit",
                "created_at": "2024-01-10T11:40:00Z",
            },
        },
        actor=BOB,
    )
    c = fold(e).records["comment"]["r88"]
    assert c["kind"] == "review_comment" and c["parent_key"] == "10/5"


def test_the_two_kinds_of_comments_can_share_an_id():
    review_comment = ev(
        6,
        "PullRequestReviewCommentEvent",
        "2024-12-14T00:00:00Z",
        {"pull_request": pr_obj(), "comment": comment_on_pr()["payload"]["comment"]},
    )
    comments = fold(comment_on_pr(), review_comment).records["comment"].values()
    assert [(c["kind"], c["comment_id"]) for c in comments] == [
        ("issue_comment", 77),
        ("review_comment", 77),
    ]


def test_bot_flag():
    f = fold(comment_on_pr(user=BOT, cid=90))
    assert f.records["person"][BOT["id"]]["is_bot"] is True
    assert f.records["person"][ALICE["id"]]["is_bot"] is False


@pytest.mark.parametrize(
    ("account", "expected"),
    [
        ({"login": "some-app", "type": "Bot"}, True),
        ({"login": "some-app[bot]", "type": "User"}, True),
        ({"login": "dependabot", "type": "User"}, True),
        ({"login": "wingetbot", "type": "User"}, True),
        ({"login": "k8s-ci-robot", "type": "User"}, True),
        ({"login": "JuliaTagBot", "type": "User"}, True),
        ({"login": "kibanamachine", "type": "User"}, True),
        ({"login": "aws-aemilia-pdx", "type": "User"}, True),
        ({"login": "paleolimbot", "type": "User"}, False),
        ({"login": "RyanJTalbot", "type": "User"}, False),
        ({"login": "olgabot", "type": "Bot"}, True),
        ({"login": "botanist", "type": "User"}, False),
        ({"login": None}, False),
        (ALICE, False),
    ],
)
def test_is_bot_account(account, expected):
    assert is_bot_account(account) is expected


def test_fork_flag():
    assert fold(pr_event(fork=True)).records["repository"][10]["is_fork"] is True


def test_person_login_follows_latest_event():
    renamed = comment_on_pr(
        eid=9, user={**BOB, "login": "bob-new"}, at="2024-01-10T13:00:00Z", cid=78
    )
    f = fold(comment_on_pr(), renamed)
    assert f.records["person"][BOB["id"]]["login"] == "bob-new"


def test_keywords_and_forms():
    body = (
        "Fixes #12. Also closes: #13 and RESOLVED #14.\n"
        "See https://github.com/org/proj/issues/15 - "
        "fixed https://github.com/org/proj/issues/16\n"
        "fixes other/repo#17"
    )
    assert find_references(body) == [
        ("fix", None, 12),
        ("close", None, 13),
        ("resolve", None, 14),
        ("fix", "org/proj", 16),
        ("fix", "other/repo", 17),
    ]


def test_non_matches():
    assert find_references("prefix #1, unfixed #2, see #4, fixes, #5") == []
    assert find_references("Fixes #1, #2") == [("fix", None, 1)]
    assert find_references(None) == []
    assert find_references("fixes #2904823942830498320948902") == []
    assert find_references("fıx #1, FİX #2, reſolve #3, FIX #4") == [("fix", None, 4)]


def test_add_links_types_targets_and_skips():
    body = "Fixes #7, fixes #5, fixes #99, fixes #8, fixes other/x#1, fixes #7"
    f = fold(
        comment_on_issue(50, cid=500, number=7),
        pr_event(1),
        pr_event(2, number=8, body=body),
        pr_event(3, number=9, body="closes org/proj#7"),
    )
    stats = add_links(f)
    assert stats["self_reference_skipped"] == 1 and stats["cross_repo_skipped"] == 1
    assert stats["duplicate_skipped"] == 1 and stats["links"] == 4


def test_latest_body_wins():
    f = fold(
        pr_event(1, number=8, body="fixes #1"),
        pr_event(2, "2024-01-10T11:00:00Z", number=8, body="fixes #2"),
    )
    add_links(f)
    assert list(f.records["link"]) == ["10/8->2"]


def _fork_pr(repo_id, eid):
    return in_repo(pr_event(eid, fork=True), repo_id)


def read(out, entity):
    return [
        json.loads(ln) for ln in (out / f"{entity}.ndjson").read_text().splitlines()
    ]


def test_tier_check_runs_before_validation(tmp_path):
    broken = {**pr_event(3), "payload": {}}
    files = [
        write_gz(
            tmp_path / "2024-01-10-0.json.gz",
            [
                pr_event(1),
                comment_on_pr(2),
                broken,
                in_repo({**broken, "id": "4"}, OUTSIDE),
                in_repo(pr_event(5), OUTSIDE),
                {**pr_event(6), "repo": None},
                {"id": "7", "type": "PushEvent", "repo": {"id": IN_TIER}},
                '{"type":"IssuesEvent", not json',
            ],
        )
    ]
    out = tmp_path / "out"
    s = run(files, {IN_TIER}, out)
    assert s["events_accepted"] == 2
    assert s["events_rejected"] == {"empty payload": 1}
    assert s["events_outside_repo_list"] == 2
    assert s["events_no_repo_id"] == 1
    assert s["events_other_types"] == 1
    assert s["events_unparseable"] == 1
    assert [p["pr_key"] for p in read(out, "pull_request")] == ["10/5"]


def test_forks_are_dropped_and_events_counted(tmp_path):
    events = [
        pr_event(1),
        comment_on_pr(2),
        _fork_pr(12, eid=3),
        in_repo(comment_on_pr(4, cid=79), 12),
    ]
    out = tmp_path / "out"
    s = run([write_gz(tmp_path / "a.json.gz", events)], None, out)
    assert [(r["repo_id"], r["events"]) for r in read(out, "repository")] == [
        (IN_TIER, 2)
    ]
    assert all(r["repo_id"] == IN_TIER for r in read(out, "comment"))
    assert s["forks_dropped"] == {"repos": 1, "events": 2}
    assert s["records"]["repository"] == 1


def test_raw_size_is_the_files_own_and_leaves_out_forks(tmp_path):
    kept, fork = pr_event(1, number=6, body="é" * 500_000), _fork_pr(12, eid=2)
    fork["payload"]["pull_request"]["body"] = "x" * 3_000_000
    s = run([write_gz(tmp_path / "a.json.gz", [kept, fork])], None, tmp_path / "out")
    assert s["raw_mb"] == 1.0  # é takes two bytes, as in GH Archive's files


def test_bucket_count_does_not_change_the_records(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    alice_new = {"id": 1, "login": "alice-new", "type": "User"}
    renamed = comment_on_pr(2, user=alice_new, at="2024-01-10T13:00:00Z")
    renamed["payload"]["issue"]["user"] = alice_new
    events = [
        in_repo(pr_event(1), 10),
        in_repo(renamed, 10),
        in_repo(pr_event(3), 11),
        in_repo(pr_event(4, number=6, body="Fixes #5"), 11),
        in_repo(comment_on_pr(5, cid=78), 11),
        _fork_pr(12, eid=6),
    ]
    raw = tmp_path / "raw"
    write_gz(raw / "2024-01-10-0.json.gz", events)

    outputs = {}
    for n in (1, 2, 3):
        out = tmp_path / f"data/t{n}/records"
        assert main([str(raw), "--tier", f"t{n}", "--buckets", str(n)]) == 0
        assert not list(out.glob("buckets-*"))
        summary = json.loads((out / "summary.json").read_text())
        for k in ("seconds", "buckets"):
            summary.pop(k)
        files = {
            p.name: sorted(p.read_text().splitlines()) for p in out.glob("*.ndjson")
        }
        outputs[n] = (files, summary)

    assert outputs[1] == outputs[2] == outputs[3]
    people = [json.loads(ln) for ln in outputs[2][0]["person.ndjson"]]
    assert {p["person_id"]: p["login"] for p in people}[1] == "alice-new"
    assert len(outputs[2][0]["link.ndjson"]) == 1
    assert outputs[2][1]["forks_dropped"] == {"repos": 1, "events": 1}
