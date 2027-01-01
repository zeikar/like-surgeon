"""Tests for the ``sync`` dispatcher (``likesurgeon.sync_dispatch``).

It runs against ``FakeAccount`` (both clients at once): YouTube likes plus how
each renders in YT Music, so every write moves LM the way the rendering model
says (docs/design/ll-lm-alignment.md §2).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from likesurgeon.db import make_session_factory
from likesurgeon.diagnosis import ISSUE_CANONICAL_VERSION, ISSUE_SHADOW_DUPLICATE
from likesurgeon.models import Diagnosis, DiagnosisItem, SyncAttempt
from likesurgeon.sync import PlannedAction, SkipRecord
from likesurgeon.sync_dispatch import (
    B_NOT_SHOWN_STOP,
    CANONICALIZE_STOP,
    QUOTA_REJECTED,
    RESTORED_STOP,
    ROLLBACK_STOP,
    ExecResult,
    execute,
    relike_stop,
)
from likesurgeon.sync_preflight import stranded_unliked_video_ids
from likesurgeon.youtube_client import YouTubeWriteError
from likesurgeon.ytmusic_client import UnexpectedResponseError

from .fake_account import FakeAccount
from .sync_items import (
    canonical_merge,
    canonical_repoint,
    make_diagnosis,
    pair,
    relike,
    relike_ytmusic,
    repoint,
    unlike_shadow,
    unrendered,
)


@pytest.fixture(autouse=True)
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """No real waits; the requested ones are recorded."""
    waits: list[float] = []
    monkeypatch.setattr("likesurgeon.sync_dispatch.time.sleep", waits.append)
    return waits


def _attempts(session: Session, item_id: int) -> list[SyncAttempt]:
    return list(
        session.scalars(
            select(SyncAttempt)
            .where(SyncAttempt.diagnosis_item_id == item_id)
            .order_by(SyncAttempt.id)
        ).all()
    )


def _steps(session: Session, item_id: int) -> list[tuple[str, str]]:
    return [(r.kind, r.status) for r in _attempts(session, item_id)]


_PRECHECKS = [("repoint_precheck_a", "applied"), ("repoint_precheck_b", "applied")]
_ROLLBACK = [("repoint_rollback", "applied"), ("repoint_rollback_verify", "applied")]
_REPOINT_UNLIKED = [
    *_PRECHECKS,
    ("repoint_like", "applied"),
    ("repoint_verify", "applied"),
    ("repoint_b_shown", "applied"),
    ("repoint_unlike", "applied"),
    ("repoint_unlike_verify", "applied"),
]
_RESTORED = [("lm_check", "failed"), ("restore_like", "applied"), ("restore_verify", "applied")]


# ---------------------------------------------------------------------------
# execute — repoint
# ---------------------------------------------------------------------------


def test_repoint_moves_the_like_and_leaves_lm_unchanged(
    session: Session, sleeps: list[float]
) -> None:
    item = pair(session, make_diagnosis(session))
    session.commit()
    acct = FakeAccount(["x", "A", "y"], renders={"A": "B"})
    lm_before = sorted(acct.lm)

    res = execute(session, [repoint(item)], [], ytm=acct, yt=acct)

    assert res == ExecResult(applied=1, failed=0, skipped=0)
    assert acct.rate_calls == [("B", "like"), ("A", "none")]
    assert "A" not in acct.liked and "B" in acct.liked
    assert sorted(acct.lm) == lm_before
    session.refresh(item)
    assert item.status == "applied"
    assert item.reason == "diagnosis-time evidence"
    rows = _attempts(session, item.id)
    assert [(r.kind, r.status) for r in rows] == [*_REPOINT_UNLIKED, ("lm_check", "applied")]
    assert rows[-1].reason == "as expected: no change"
    assert sleeps == [5, 5]  # each write confirmed after a wait; no LM re-read


def test_repoint_stops_before_unliking_a_when_bs_like_does_not_land(session: Session) -> None:
    """videos.rate("like") on B returned OK but the rating didn't change (seen
    live). Unliking A then would drop the song from both platforms."""
    item = pair(session, make_diagnosis(session))
    session.commit()
    acct = FakeAccount(["x", "A", "y"], renders={"A": "B"})
    acct.like_does_not_land = {"B"}

    res = execute(session, [repoint(item)], [], ytm=acct, yt=acct)

    assert res == ExecResult(applied=0, failed=0, skipped=1)
    assert acct.rate_calls == [("B", "like")]
    assert "A" in acct.liked
    session.refresh(item)
    assert item.status == "skipped"
    assert _steps(session, item.id) == [
        *_PRECHECKS,
        ("repoint_like", "applied"),
        ("repoint_verify", "skipped"),
    ]


@pytest.mark.parametrize("kind", ["repoint", "canonical"])
def test_a_b_that_stays_hidden_never_costs_as_entry(
    session: Session, sleeps: list[float], kind: str
) -> None:
    """YT Music's "Show your liked music from YouTube" is off: a like made
    through the API isn't shown, neither B's nor a re-like of A. Unliking A
    would lose its entry for good, so B must show first."""
    diag = make_diagnosis(session)
    if kind == "repoint":
        items = [pair(session, diag, a=f"A{i}", b=f"B{i}") for i in range(2)]
        renders: dict[str, str | None] = {"A0": "B0", "A1": "B1"}
        actions = [repoint(it, f"A{i}", f"B{i}") for i, it in enumerate(items)]
    else:
        items = [_canonical(session, diag, a=f"A{i}", b=f"B{i}") for i in range(2)]
        renders = {}
        actions = [canonical_repoint(it, f"A{i}", f"B{i}") for i, it in enumerate(items)]
    session.commit()
    acct = FakeAccount(["x", "A0", "A1"], renders={**renders, "B0": None, "B1": None})
    acct.relike_renders = {"A0": None, "A1": None}
    lm_before = acct.lm

    res = execute(session, actions, [], ytm=acct, yt=acct)

    assert acct.lm == lm_before
    assert acct.rate_calls == [("B0", "like"), ("B0", "none")]  # A0 untouched, B0 undone
    assert res == ExecResult(
        applied=0, failed=0, skipped=1, unattempted=1, aborted=B_NOT_SHOWN_STOP
    )
    session.refresh(items[0])
    assert items[0].status == "skipped"
    head = _REPOINT_UNLIKED[:4] if kind == "repoint" else _CANONICAL_REPOINTED[:4]
    rows = _attempts(session, items[0].id)
    assert [(r.kind, r.status) for r in rows] == [
        *head,
        (f"{kind}_b_shown", "failed"),
        *(_ROLLBACK if kind == "repoint" else _CANONICAL_ROLLBACK),
    ]
    assert rows[4].reason.startswith("expected +B0, got no change")
    assert sleeps == [5, 15, 5]
    assert stranded_unliked_video_ids(session) == frozenset()
    assert _attempts(session, items[1].id) == []


def test_lm_read_failure_before_as_unlike_leaves_a_alone(session: Session) -> None:
    first, second, actions = _two_repoints(session)
    acct = FakeAccount(["A1", "A2"], renders={"A1": "B1", "A2": "B2"})
    acct.lm_read_errors = {2: UnexpectedResponseError("network down")}

    res = execute(session, actions, [], ytm=acct, yt=acct)

    assert (res.applied, res.failed, res.skipped, res.unattempted) == (0, 1, 0, 1)
    assert res.aborted is not None and "network down" in res.aborted
    assert acct.rate_calls == [("B1", "like"), ("B1", "none")]
    session.refresh(first)
    assert first.status == "open"
    assert _steps(session, first.id) == [
        *_REPOINT_UNLIKED[:4],
        ("repoint_b_shown", "failed"),
        *_ROLLBACK,
    ]
    assert _attempts(session, second.id) == []


def test_a_hidden_b_whose_undo_fails_is_reported(session: Session) -> None:
    item = pair(session, make_diagnosis(session))
    session.commit()
    acct = FakeAccount(["A"], renders={"A": "B", "B": None})
    acct.rate_errors = {("B", "none")}

    res = execute(session, [repoint(item)], [], ytm=acct, yt=acct)

    assert res == ExecResult(
        applied=0, failed=0, skipped=1, left_liked=("B",), aborted=B_NOT_SHOWN_STOP
    )
    assert "A" in acct.liked


def test_a_b_that_shows_only_on_the_re_read_is_repointed(
    session: Session, sleeps: list[float]
) -> None:
    item = pair(session, make_diagnosis(session))
    session.commit()
    acct = FakeAccount(["x", "A"], renders={"A": "B"})
    acct.lm_stale_reads = {2}

    res = execute(session, [repoint(item)], [], ytm=acct, yt=acct)

    assert res == ExecResult(applied=1, failed=0, skipped=0)
    assert sleeps == [5, 15, 5]


def test_repoint_restores_a_when_its_unlike_drops_another_song(
    session: Session, sleeps: list[float]
) -> None:
    """The diagnosis pairs A with B, but A actually shows as C (B is backed
    by D): unliking A drops C from YT Music. The LM check catches it, re-reads
    once after 15 s, then re-likes A, which brings C back."""
    item = pair(session, make_diagnosis(session))
    session.commit()
    acct = FakeAccount(["A", "D"], renders={"A": "C", "D": "B"})

    res = execute(session, [repoint(item)], [], ytm=acct, yt=acct)

    assert res == ExecResult(applied=0, failed=0, skipped=1, restored=1, aborted=RESTORED_STOP)
    # B's like is undone too: it was this run's, and the pair was wrong.
    assert acct.rate_calls == [("B", "like"), ("A", "none"), ("A", "like"), ("B", "none")]
    assert "A" in acct.liked and "B" not in acct.liked and "C" in acct.lm
    session.refresh(item)
    assert item.status == "skipped"
    rows = _attempts(session, item.id)
    assert [(r.kind, r.status) for r in rows] == [*_REPOINT_UNLIKED, *_RESTORED, *_ROLLBACK]
    assert rows[7].reason.startswith("expected no change, got -C +B")
    assert sleeps == [5, 5, 15, 5, 5]
    assert acct.lm_reads == 4  # baseline, B shown, check, re-read


@pytest.mark.parametrize("restore_breaks", ["rate_error", "like_does_not_land"])
def test_repoint_restore_failure_leaves_a_in_left_unliked(
    session: Session, restore_breaks: str
) -> None:
    item = pair(session, make_diagnosis(session))
    session.commit()
    acct = FakeAccount(["A", "D"], renders={"A": "C", "D": "B"})
    if restore_breaks == "rate_error":
        acct.rate_errors = {("A", "like")}
        tail = [("restore_like", "failed")]
    else:
        acct.like_does_not_land = {"A"}
        tail = [("restore_like", "applied"), ("restore_verify", "failed")]

    res = execute(session, [repoint(item)], [], ytm=acct, yt=acct)

    assert res == ExecResult(
        applied=0, failed=1, skipped=0, left_unliked=("A",), aborted=RESTORED_STOP
    )
    assert "A" not in acct.liked
    session.refresh(item)
    assert item.status == "open"
    assert _steps(session, item.id) == [*_REPOINT_UNLIKED, ("lm_check", "failed"), *tail]


def test_a_repoint_whose_b_is_already_liked_is_stale_and_skipped(session: Session) -> None:
    item = pair(session, make_diagnosis(session))
    session.commit()
    acct = FakeAccount(["A", "B"], renders={"A": "B", "B": "E"})

    res = execute(session, [repoint(item)], [], ytm=acct, yt=acct)

    assert res == ExecResult(applied=0, failed=0, skipped=1)
    assert acct.rate_calls == []
    session.refresh(item)
    assert item.status == "skipped"
    rows = _attempts(session, item.id)
    assert [(r.kind, r.status) for r in rows] == [
        ("repoint_precheck_a", "applied"),
        ("repoint_precheck_b", "skipped"),
    ]
    assert "stale" in rows[-1].reason and "compare-likes" in rows[-1].reason


def test_a_failed_restore_also_stops_the_run(session: Session) -> None:
    first, second, actions = _two_repoints(session)
    acct = FakeAccount(["A1", "D", "A2"], renders={"A1": "C", "D": "B1", "A2": "B2"})
    acct.rate_errors = {("A1", "like")}

    res = execute(session, actions, [], ytm=acct, yt=acct)

    assert res.left_unliked == ("A1",) and res.unattempted == 1
    assert res.aborted == RESTORED_STOP
    assert _attempts(session, second.id) == []


def test_a_like_that_errors_without_landing_leaves_nothing_to_undo(session: Session) -> None:
    item = pair(session, make_diagnosis(session))
    session.commit()
    acct = FakeAccount(["A"], renders={"A": "B"})
    acct.rate_errors = {("B", "like")}

    res = execute(session, [repoint(item)], [], ytm=acct, yt=acct)

    assert res == ExecResult(applied=0, failed=1, skipped=0)
    assert acct.rate_calls == [("B", "like")]
    assert _steps(session, item.id) == [
        *_PRECHECKS,
        ("repoint_like", "failed"),
        ("repoint_verify", "skipped"),
    ]


@pytest.mark.parametrize("breaks", ["rate_error", "unlike_does_not_land"])
def test_a_failed_rollback_of_b_is_reported_without_blocking_a_restore(
    session: Session, breaks: str
) -> None:
    item = pair(session, make_diagnosis(session))
    session.commit()
    acct = FakeAccount(["A", "D"], renders={"A": "C", "D": "B"})
    if breaks == "rate_error":
        acct.rate_errors = {("B", "none")}
        tail = [("repoint_rollback", "failed")]
    else:
        acct.unlike_lands_late = {"B": 99}  # never lands within the run
        tail = [("repoint_rollback", "applied"), ("repoint_rollback_verify", "failed")]

    res = execute(session, [repoint(item)], [], ytm=acct, yt=acct)

    assert res.restored == 1 and res.left_liked == ("B",) and res.left_unliked == ()
    assert "A" in acct.liked and "B" in acct.liked
    session.refresh(item)
    assert item.status == "skipped"
    assert _steps(session, item.id)[-len(tail) :] == tail


def test_an_unconfirmed_b_rollback_stops_the_run(session: Session) -> None:
    first, second, actions = _two_repoints(session)
    acct = FakeAccount(["A1", "D", "A2"], renders={"A1": "C", "D": "B1", "A2": "B2"})
    acct.rate_errors = {("B1", "none")}  # not a quota failure

    res = execute(session, actions, [], ytm=acct, yt=acct)

    assert res.left_liked == ("B1",) and res.restored == 1
    assert res.aborted == ROLLBACK_STOP and res.unattempted == 1
    assert not res.quota_exhausted
    assert _attempts(session, second.id) == []


def test_a_failed_restore_keeps_b_liked(session: Session) -> None:
    """With A unliked and not re-liked, B's like is the song's only one."""
    item = pair(session, make_diagnosis(session))
    session.commit()
    acct = FakeAccount(["A", "D"], renders={"A": "C", "D": "B"})
    acct.rate_errors = {("A", "like")}

    res = execute(session, [repoint(item)], [], ytm=acct, yt=acct)

    assert res.left_unliked == ("A",) and res.left_liked == ()
    assert ("B", "none") not in acct.rate_calls


@pytest.mark.parametrize("kind", ["repoint", "unlike_shadow"])
def test_a_stale_finding_whose_a_is_no_longer_liked_is_skipped_without_writes(
    session: Session, kind: str
) -> None:
    """The user unliked A after the scan: re-liking it in a restore would undo that."""
    if kind == "repoint":
        item = pair(session, make_diagnosis(session))
        acct = FakeAccount(["x"], renders={"A": "B"})
        action, check = repoint(item), "repoint_precheck_a"
    else:
        item = pair(session, make_diagnosis(session), ISSUE_SHADOW_DUPLICATE)
        acct = FakeAccount(["x", "B", "B"], renders={})  # B shown twice, A not liked
        action, check = unlike_shadow(item), "unlike_shadow_precheck_a"
    session.commit()

    res = execute(session, [action], [], ytm=acct, yt=acct)

    assert res == ExecResult(applied=0, failed=0, skipped=1)
    assert acct.rate_calls == []
    session.refresh(item)
    assert item.status == "skipped"
    rows = _attempts(session, item.id)
    assert (rows[-1].kind, rows[-1].status) == (check, "skipped")
    assert "rating is not like" in rows[-1].reason


_STILL_LIKED = [
    ("restore_like", "applied"),
    ("restore_verify", "applied"),
    ("lm_check", "applied"),
]


def test_repoint_unlike_that_does_not_take_relikes_a_and_checks_lm(session: Session) -> None:
    """The unlike of A1 errors and A1 still reads liked. It could still land
    late, so A1 is re-liked and LM is checked against A1 never unliked (B1's
    like adds one entry). That check's read is the next action's baseline."""
    diag = make_diagnosis(session)
    items = [pair(session, diag, a=f"A{i}", b=f"B{i}") for i in range(3)]
    session.commit()
    acct = FakeAccount(["A0", "A1", "A2"], renders={f"A{i}": f"B{i}" for i in range(3)})
    acct.rate_errors = {("A1", "none")}
    actions = [repoint(it, f"A{i}", f"B{i}") for i, it in enumerate(items)]

    res = execute(session, actions, [], ytm=acct, yt=acct)

    # The restore stops the run: action 2 is never attempted.
    assert res == ExecResult(
        applied=1, failed=0, skipped=1, restored=1, unattempted=1, aborted=RESTORED_STOP
    )
    assert "A1" in acct.liked and "B1" not in acct.liked  # B1's like was undone
    rows = _attempts(session, items[1].id)
    assert [(r.kind, r.status) for r in rows] == [
        *_PRECHECKS,
        ("repoint_like", "applied"),
        ("repoint_verify", "applied"),
        ("repoint_b_shown", "applied"),
        ("repoint_unlike", "failed"),
        ("repoint_unlike_verify", "failed"),
        *_STILL_LIKED,
        *_ROLLBACK,
    ]
    assert rows[-3].reason == "as expected: +B1"
    for it in items:
        session.refresh(it)
    assert [it.status for it in items] == ["applied", "skipped", "open"]
    assert _attempts(session, items[2].id) == []
    assert acct.lm_reads == 5  # baseline + B shown and a check per attempted action


@pytest.mark.parametrize("kind", ["repoint", "unlike_shadow"])
def test_an_unlike_landing_after_its_verify_read_cannot_win(session: Session, kind: str) -> None:
    """getRating(A) still reads 'like', then the unlike lands. Re-liking A
    (a later like wins) keeps it liked, and the LM check confirms nothing left."""
    if kind == "repoint":
        item = pair(session, make_diagnosis(session))
        acct = FakeAccount(["x", "A", "y"], renders={"A": "B"})
        action, head = repoint(item), [*_REPOINT_UNLIKED[:6]]
        rate_calls = [("B", "like"), ("A", "none"), ("A", "like"), ("B", "none")]
        tail = _ROLLBACK
    else:
        item = pair(session, make_diagnosis(session), ISSUE_SHADOW_DUPLICATE)
        acct = FakeAccount(["x", "A", "B", "y"], renders={"A": "B"})
        action = unlike_shadow(item)
        head = [
            ("unlike_shadow_precheck", "applied"),
            ("unlike_shadow_precheck_a", "applied"),
            ("unlike_shadow_unlike", "applied"),
        ]
        rate_calls = [("A", "none"), ("A", "like")]
        tail = []
    session.commit()
    acct.unlike_lands_late = {"A": 1}

    res = execute(session, [action], [], ytm=acct, yt=acct)

    assert res == ExecResult(applied=0, failed=0, skipped=1, restored=1, aborted=RESTORED_STOP)
    assert acct.rate_calls == rate_calls
    assert "A" in acct.liked
    session.refresh(item)
    assert item.status == "skipped"
    verify = "repoint_unlike_verify" if kind == "repoint" else "unlike_shadow_verify"
    assert _steps(session, item.id) == [*head, (verify, "failed"), *_STILL_LIKED, *tail]


def test_an_unlike_landing_after_the_first_relike_is_relike_again(session: Session) -> None:
    """Out of order: the unlike lands only after the first re-like was
    confirmed. LM then shows A's entry gone, so A is re-liked once more."""
    item = pair(session, make_diagnosis(session))
    session.commit()
    acct = FakeAccount(["x", "A", "y"], renders={"A": "B"})
    acct.unlike_lands_late = {"A": 2}  # after the restore_verify read

    res = execute(session, [repoint(item)], [], ytm=acct, yt=acct)

    assert res == ExecResult(applied=0, failed=0, skipped=1, restored=1, aborted=RESTORED_STOP)
    assert "A" in acct.liked
    assert _steps(session, item.id) == [
        *_REPOINT_UNLIKED[:6],
        ("repoint_unlike_verify", "failed"),
        *_STILL_LIKED[:2],
        ("lm_check", "failed"),
        ("restore_like", "applied"),
        ("restore_verify", "applied"),
        *_ROLLBACK,
    ]


def test_a_late_unlike_whose_relike_fails_still_gets_the_lm_check(session: Session) -> None:
    item = pair(session, make_diagnosis(session))
    session.commit()
    acct = FakeAccount(["x", "A", "y"], renders={"A": "B"})
    acct.unlike_lands_late = {"A": 1}
    acct.rate_errors = {("A", "like")}

    res = execute(session, [repoint(item)], [], ytm=acct, yt=acct)

    assert res == ExecResult(
        applied=0, failed=1, skipped=0, left_unliked=("A",), aborted=RESTORED_STOP
    )
    assert "A" not in acct.liked
    assert _steps(session, item.id) == [
        *_REPOINT_UNLIKED[:6],
        ("repoint_unlike_verify", "failed"),
        ("restore_like", "failed"),
        ("lm_check", "failed"),  # A's late unlike took its entry
        ("restore_like", "failed"),
    ]


def test_a_restore_stops_the_run_and_later_actions_stay_untouched(session: Session) -> None:
    """Action 1's LM mismatch proves a pair of this diagnosis was wrong; the
    pairs after it may be too, so nothing more is written."""
    diag = make_diagnosis(session)
    items = [pair(session, diag, a=f"A{i}", b=f"B{i}") for i in range(3)]
    session.commit()
    # A1 really shows as C; B1 is D's.
    acct = FakeAccount(
        ["A0", "A1", "D", "A2"], renders={"A0": "B0", "A1": "C", "D": "B1", "A2": "B2"}
    )
    actions = [repoint(it, f"A{i}", f"B{i}") for i, it in enumerate(items)]

    res = execute(session, actions, [], ytm=acct, yt=acct)

    assert res == ExecResult(
        applied=1, failed=0, skipped=1, restored=1, unattempted=1, aborted=RESTORED_STOP
    )
    for it in items:
        session.refresh(it)
    assert [it.status for it in items] == ["applied", "skipped", "open"]
    assert _attempts(session, items[2].id) == []
    assert ("B2", "like") not in acct.rate_calls and "A2" in acct.liked


def test_a_matching_check_is_the_next_actions_baseline(session: Session) -> None:
    diag = make_diagnosis(session)
    first = pair(session, diag, a="A1", b="B1")
    second = pair(session, diag, a="A2", b="B2")
    session.commit()
    acct = FakeAccount(["A1", "A2"], renders={"A1": "B1", "A2": "B2"})

    res = execute(
        session, [repoint(first, "A1", "B1"), repoint(second, "A2", "B2")], [], ytm=acct, yt=acct
    )

    assert res == ExecResult(applied=2, failed=0, skipped=0)
    assert acct.lm_reads == 5  # baseline + B shown and a check per action


# ---------------------------------------------------------------------------
# execute — unlike_shadow
# ---------------------------------------------------------------------------


def test_unlike_shadow_removes_one_b_from_lm(session: Session) -> None:
    item = pair(session, make_diagnosis(session), ISSUE_SHADOW_DUPLICATE)
    session.commit()
    acct = FakeAccount(["x", "A", "B", "y"], renders={"A": "B"})  # LM: x B B y

    res = execute(session, [unlike_shadow(item)], [], ytm=acct, yt=acct)

    assert res == ExecResult(applied=1, failed=0, skipped=0)
    assert acct.rate_calls == [("A", "none")]
    assert acct.lm == ["x", "B", "y"]
    session.refresh(item)
    assert item.status == "applied"
    rows = _attempts(session, item.id)
    assert [(r.kind, r.status) for r in rows] == [
        ("unlike_shadow_precheck", "applied"),
        ("unlike_shadow_precheck_a", "applied"),
        ("unlike_shadow_unlike", "applied"),
        ("unlike_shadow_verify", "applied"),
        ("lm_check", "applied"),
    ]
    assert rows[-1].reason == "as expected: -B"


def test_unlike_shadow_restores_a_when_the_pair_was_wrong(session: Session) -> None:
    """A actually shows as C; B's second copy is D's. Unliking A drops C."""
    item = pair(session, make_diagnosis(session), ISSUE_SHADOW_DUPLICATE)
    session.commit()
    acct = FakeAccount(["x", "A", "B", "D"], renders={"A": "C", "D": "B"})  # LM: x C B B

    res = execute(session, [unlike_shadow(item)], [], ytm=acct, yt=acct)

    assert res == ExecResult(applied=0, failed=0, skipped=1, restored=1, aborted=RESTORED_STOP)
    assert acct.rate_calls == [("A", "none"), ("A", "like")]
    assert sorted(acct.lm) == ["B", "B", "C", "x"]
    session.refresh(item)
    assert item.status == "skipped"
    assert _steps(session, item.id)[-3:] == _RESTORED


@pytest.mark.parametrize(
    ("liked", "renders", "why"),
    [
        (["x", "A", "D"], {"A": "B", "D": "B"}, "rating is not like"),  # B itself isn't liked
        (["x", "A", "B", "y"], {"A": None}, "shows B 1 time(s)"),  # no shadow behind B now
    ],
)
def test_unlike_shadow_prechecks_skip_without_writing(
    session: Session, liked: list[str], renders: dict[str, str | None], why: str
) -> None:
    item = pair(session, make_diagnosis(session), ISSUE_SHADOW_DUPLICATE)
    session.commit()
    acct = FakeAccount(liked, renders=renders)

    res = execute(session, [unlike_shadow(item)], [], ytm=acct, yt=acct)

    assert res == ExecResult(applied=0, failed=0, skipped=1)
    assert acct.rate_calls == []
    session.refresh(item)
    assert item.status == "skipped"
    [row] = _attempts(session, item.id)
    assert (row.kind, row.status) == ("unlike_shadow_precheck", "skipped")
    assert why in row.reason


@pytest.mark.parametrize("kind", ["repoint", "unlike_shadow"])
def test_a_failed_rating_read_of_b_is_a_failure_and_a_stays_liked(
    session: Session, kind: str
) -> None:
    """Not a verify miss: the item stays 'open' for a later run."""
    if kind == "repoint":
        item = pair(session, make_diagnosis(session))
        acct = FakeAccount(["A"], renders={"A": "B"})
        action, head, verify = (
            repoint(item),
            [("repoint_precheck_a", "applied")],
            "repoint_precheck_b",
        )
    else:
        item = pair(session, make_diagnosis(session), ISSUE_SHADOW_DUPLICATE)
        acct = FakeAccount(["A", "B"], renders={"A": "B"})
        action, head, verify = unlike_shadow(item), [], "unlike_shadow_precheck"
    session.commit()
    acct.rating_errors = {"B"}

    res = execute(session, [action], [], ytm=acct, yt=acct)

    assert res == ExecResult(applied=0, failed=1, skipped=0)
    assert ("A", "none") not in acct.rate_calls
    session.refresh(item)
    assert item.status == "open"
    rows = _attempts(session, item.id)
    assert [(r.kind, r.status) for r in rows] == [*head, (verify, "failed")]
    assert "boom" in rows[-1].reason


# ---------------------------------------------------------------------------
# execute — LM read failures
# ---------------------------------------------------------------------------


def test_lm_read_failure_before_the_first_action_runs_nothing(session: Session) -> None:
    diag = make_diagnosis(session)
    items = [pair(session, diag, a=f"A{i}", b=f"B{i}") for i in range(2)]
    report_only = pair(session, diag, confidence=0.5)
    session.commit()
    acct = FakeAccount(["A0", "A1"], renders={"A0": "B0", "A1": "B1"})
    acct.lm_read_errors = {1: UnexpectedResponseError("cookies expired")}
    actions = [repoint(it, f"A{i}", f"B{i}") for i, it in enumerate(items)]
    skip = SkipRecord(report_only.id, "repoint", "report-only finding")

    res = execute(session, actions, [skip], ytm=acct, yt=acct)

    assert (res.applied, res.failed, res.skipped, res.unattempted) == (0, 0, 1, 2)
    assert res.aborted is not None and "cookies expired" in res.aborted
    assert acct.rate_calls == [] and acct.rating_reads == []
    assert all(_attempts(session, it.id) == [] for it in items)
    assert _steps(session, report_only.id) == [("repoint", "skipped")]


def test_lm_read_failure_after_an_unlike_restores_a_and_stops(session: Session) -> None:
    diag = make_diagnosis(session)
    first = pair(session, diag, a="A1", b="B1")
    second = pair(session, diag, a="A2", b="B2")
    session.commit()
    acct = FakeAccount(["A1", "A2"], renders={"A1": "B1", "A2": "B2"})
    acct.lm_read_errors = {3: UnexpectedResponseError("network down")}

    res = execute(
        session, [repoint(first, "A1", "B1"), repoint(second, "A2", "B2")], [], ytm=acct, yt=acct
    )

    assert (res.applied, res.failed, res.skipped, res.restored) == (0, 0, 1, 1)
    assert res.unattempted == 1
    assert res.aborted is not None and "network down" in res.aborted
    assert acct.rate_calls == [("B1", "like"), ("A1", "none"), ("A1", "like"), ("B1", "none")]
    assert "A1" in acct.liked and "B1" not in acct.liked
    assert _steps(session, first.id)[-5:] == [
        ("lm_check", "failed"),
        ("restore_like", "applied"),
        ("restore_verify", "applied"),
        *_ROLLBACK,
    ]
    assert _attempts(session, second.id) == []


# ---------------------------------------------------------------------------
# execute — YouTube quota
# ---------------------------------------------------------------------------


def _two_repoints(session: Session) -> tuple[DiagnosisItem, DiagnosisItem, list[PlannedAction]]:
    diag = make_diagnosis(session)
    first = pair(session, diag, a="A1", b="B1")
    second = pair(session, diag, a="A2", b="B2")
    session.commit()
    return first, second, [repoint(first, "A1", "B1"), repoint(second, "A2", "B2")]


def test_quota_on_the_first_write_stops_the_run(session: Session) -> None:
    first, second, actions = _two_repoints(session)
    acct = FakeAccount(["A1", "A2"], renders={"A1": "B1", "A2": "B2"})
    acct.quota_after = 2  # the two prechecks pass

    res = execute(session, actions, [], ytm=acct, yt=acct)

    assert res == ExecResult(applied=0, failed=1, skipped=0, quota_exhausted=True, unattempted=1)
    assert acct.rate_calls == [("B1", "like")]
    assert _steps(session, first.id) == [*_PRECHECKS, ("repoint_like", "failed")]
    assert _attempts(session, second.id) == []


def test_quota_on_the_unlike_leaves_a_liked(session: Session) -> None:
    """The quota error rejects the unlike outright: A is untouched, so B's like
    is undone — which the exhausted quota rejects too, leaving B reported."""
    first, _, actions = _two_repoints(session)
    acct = FakeAccount(["A1", "A2"], renders={"A1": "B1", "A2": "B2"})
    acct.quota_after = 4  # 2 prechecks + like B1 + getRating B1

    res = execute(session, actions, [], ytm=acct, yt=acct)

    assert res == ExecResult(
        applied=0,
        failed=1,
        skipped=0,
        quota_exhausted=True,
        unattempted=1,
        left_liked=("B1",),
        aborted=ROLLBACK_STOP,
    )
    assert "A1" in acct.liked
    rows = _attempts(session, first.id)
    assert [(r.kind, r.status) for r in rows] == [
        *_REPOINT_UNLIKED[:5],
        ("repoint_unlike", "failed"),
        ("repoint_rollback", "failed"),
    ]
    # Nothing was sent, so an unlike with nothing after it doesn't strand A here.
    assert rows[5].reason.startswith(QUOTA_REJECTED)
    assert stranded_unliked_video_ids(session) == frozenset()


def test_quota_after_the_unlike_still_runs_the_lm_check(session: Session) -> None:
    """getRating(A) hits the quota after A's unlike landed. The LM check needs
    no YouTube quota and passes, so A's unlike stands: nothing is stranded."""
    first, _, actions = _two_repoints(session)
    acct = FakeAccount(["A1", "A2"], renders={"A1": "B1", "A2": "B2"})
    acct.quota_after = 5

    res = execute(session, actions, [], ytm=acct, yt=acct)

    assert res == ExecResult(applied=0, failed=1, skipped=0, quota_exhausted=True, unattempted=1)
    assert _steps(session, first.id) == [
        *_REPOINT_UNLIKED[:6],
        ("repoint_unlike_verify", "failed"),
        ("lm_check", "applied"),
    ]


@pytest.mark.parametrize(
    ("quota_after", "tail"),
    [
        # getRating(A) hits the quota; so does the restore it then needs.
        (
            5,
            [
                ("repoint_unlike_verify", "failed"),
                ("lm_check", "failed"),
                ("restore_like", "failed"),
            ],
        ),
        # The re-like itself hits the quota.
        (
            6,
            [
                ("repoint_unlike_verify", "applied"),
                ("lm_check", "failed"),
                ("restore_like", "failed"),
            ],
        ),
        # The re-like lands, but can't be confirmed.
        (
            7,
            [
                ("repoint_unlike_verify", "applied"),
                ("lm_check", "failed"),
                ("restore_like", "applied"),
                ("restore_verify", "failed"),
            ],
        ),
    ],
)
def test_quota_mid_action_never_leaves_a_unliked_unreported(
    session: Session, quota_after: int, tail: list[tuple[str, str]]
) -> None:
    first, second, actions = _two_repoints(session)
    acct = FakeAccount(["A1", "D", "A2"], renders={"A1": "C", "D": "B1", "A2": "B2"})
    acct.quota_after = quota_after

    res = execute(session, actions, [], ytm=acct, yt=acct)

    assert res == ExecResult(
        applied=0,
        failed=1,
        skipped=0,
        quota_exhausted=True,
        unattempted=1,
        left_unliked=("A1",),
        aborted=RESTORED_STOP,
    )
    assert _steps(session, first.id) == [*_REPOINT_UNLIKED[:6], *tail]
    assert _attempts(session, second.id) == []
    assert stranded_unliked_video_ids(session) == {"A1"}  # and on later runs too


# ---------------------------------------------------------------------------
# execute — skips and commit cadence
# ---------------------------------------------------------------------------


def test_skips_are_recorded_and_leave_items_open(session: Session) -> None:
    item = pair(session, make_diagnosis(session), confidence=0.5)
    session.commit()
    acct = FakeAccount([])

    res = execute(
        session, [], [SkipRecord(item.id, "repoint", "report-only finding")], ytm=acct, yt=acct
    )

    assert res == ExecResult(applied=0, failed=0, skipped=1)
    assert acct.lm_reads == 0
    session.refresh(item)
    assert item.status == "open"  # plan-time skip ≠ terminal 'skipped'
    assert item.reason == "diagnosis-time evidence"
    [row] = _attempts(session, item.id)
    assert (row.kind, row.status, row.reason) == ("repoint", "skipped", "report-only finding")


def test_execute_commits_per_action(session: Session) -> None:
    """A crash in action 2 must not roll back action 1's rows or status."""
    factory = make_session_factory(session.bind)
    first, second, actions = _two_repoints(session)

    class CrashingAccount(FakeAccount):
        def rate_video(self, video_id: str, rating: str) -> None:
            if video_id == "B2":
                raise RuntimeError("transport crash")
            super().rate_video(video_id, rating)

    acct = CrashingAccount(["A1", "A2"], renders={"A1": "B1", "A2": "B2"})
    with pytest.raises(RuntimeError, match="transport crash"):
        execute(session, actions, [], ytm=acct, yt=acct)

    fresh = factory()
    try:
        assert fresh.get(DiagnosisItem, first.id).status == "applied"
        assert fresh.get(DiagnosisItem, second.id).status == "open"
        assert _steps(fresh, first.id) == [*_REPOINT_UNLIKED, ("lm_check", "applied")]
        assert _attempts(fresh, second.id) == []
    finally:
        fresh.close()


# ---------------------------------------------------------------------------
# execute — interrupts, writes that error yet land, stale LM reads
# ---------------------------------------------------------------------------


def test_an_interrupt_after_the_unlike_is_recorded_and_strands_a(session: Session) -> None:
    """Ctrl-C while the LM check reads: the rows so far plus ``interrupted``
    are committed before the interrupt propagates, so A is reported stranded."""
    factory = make_session_factory(session.bind)
    item = pair(session, make_diagnosis(session))
    session.commit()
    acct = FakeAccount(["x", "A", "y"], renders={"A": "B"})
    acct.lm_read_errors = {3: KeyboardInterrupt()}  # after the baseline and B shown

    with pytest.raises(KeyboardInterrupt):
        execute(session, [repoint(item)], [], ytm=acct, yt=acct)

    fresh = factory()
    try:
        assert _steps(fresh, item.id) == [*_REPOINT_UNLIKED, ("interrupted", "failed")]
        assert fresh.get(DiagnosisItem, item.id).status == "open"
        assert stranded_unliked_video_ids(fresh) == {"A"}
    finally:
        fresh.close()


def test_an_interrupt_whose_row_cant_be_saved_still_names_a(
    session: Session, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    item = pair(session, make_diagnosis(session))
    session.commit()
    acct = FakeAccount(["x", "A", "y"], renders={"A": "B"})
    acct.lm_read_errors = {3: KeyboardInterrupt()}
    real_commit, commits = session.commit, []

    def commit() -> None:
        commits.append(1)
        if len(commits) == 3:  # after like B and unlike A: the interrupt handler's
            raise RuntimeError("database is locked")
        real_commit()

    monkeypatch.setattr(session, "commit", commit)

    with pytest.raises(KeyboardInterrupt):  # the original, not the DB error
        execute(session, [repoint(item)], [], ytm=acct, yt=acct)

    [line] = capsys.readouterr().err.splitlines()
    assert "stopped after unliking YouTube video A" in line


def test_each_write_row_is_on_disk_before_the_next_wait(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hard kill can't be caught, so each write's row must already be
    committed when the wait after it starts: B's like makes the next sync
    refuse until a re-scan, A's unlike also marks A possibly stranded."""
    factory = make_session_factory(session.bind)
    item = pair(session, make_diagnosis(session))
    session.commit()
    acct = FakeAccount(["x", "A", "y"], renders={"A": "B"})
    committed_at_waits: list[list[tuple[str, str]]] = []

    def sleep(_seconds: float) -> None:
        fresh = factory()
        try:
            committed_at_waits.append(_steps(fresh, item.id))
        finally:
            fresh.close()

    monkeypatch.setattr("likesurgeon.sync_dispatch.time.sleep", sleep)

    execute(session, [repoint(item)], [], ytm=acct, yt=acct)

    # Wait 1 confirms B's like; wait 2 confirms A's unlike.
    assert committed_at_waits[0] == [*_PRECHECKS, ("repoint_like", "applied")]
    assert committed_at_waits[1] == _REPOINT_UNLIKED[:6]


def test_an_unlike_that_errors_but_lands_is_still_checked(session: Session) -> None:
    item = pair(session, make_diagnosis(session))
    session.commit()
    acct = FakeAccount(["x", "A", "y"], renders={"A": "B"})
    acct.rate_errors_after_landing = {("A", "none")}

    res = execute(session, [repoint(item)], [], ytm=acct, yt=acct)

    # A is unliked as intended and LM checks out, but a call errored.
    assert res == ExecResult(applied=0, failed=1, skipped=0)
    assert "A" not in acct.liked
    assert _steps(session, item.id) == [
        *_REPOINT_UNLIKED[:5],
        ("repoint_unlike", "failed"),
        ("repoint_unlike_verify", "applied"),
        ("lm_check", "applied"),
    ]
    assert stranded_unliked_video_ids(session) == frozenset()


def test_a_like_that_errors_but_lands_makes_the_next_action_reread_lm(session: Session) -> None:
    first, second, actions = _two_repoints(session)
    acct = FakeAccount(["A1", "A2"], renders={"A1": "B1", "A2": "B2"})
    acct.rate_errors_after_landing = {("B1", "like")}

    res = execute(session, actions, [], ytm=acct, yt=acct)

    assert res == ExecResult(applied=1, failed=1, skipped=0)
    # The like landed despite the error: B1 is confirmed, then undone (A1 untouched).
    assert _steps(session, first.id) == [
        *_PRECHECKS,
        ("repoint_like", "failed"),
        ("repoint_verify", "applied"),
        *_ROLLBACK,
    ]
    assert "A1" in acct.liked and "B1" not in acct.liked
    session.refresh(second)
    assert second.status == "applied"
    assert acct.lm_reads == 4  # baseline, fresh baseline after B1's stray like, B2 shown, check


def test_a_stale_lm_read_is_settled_by_the_re_read(session: Session, sleeps: list[float]) -> None:
    item = pair(session, make_diagnosis(session), ISSUE_SHADOW_DUPLICATE)
    session.commit()
    acct = FakeAccount(["x", "A", "B", "y"], renders={"A": "B"})
    acct.lm_stale_reads = {2}  # the first post-unlike read still shows B twice

    res = execute(session, [unlike_shadow(item)], [], ytm=acct, yt=acct)

    assert res == ExecResult(applied=1, failed=0, skipped=0)
    assert acct.rate_calls == [("A", "none")]
    assert 15 in sleeps
    assert acct.lm_reads == 3
    assert _steps(session, item.id)[-1] == ("lm_check", "applied")


# ---------------------------------------------------------------------------
# execute — relike
# ---------------------------------------------------------------------------

_RELIKED = [
    ("relike_precheck", "applied"),
    ("relike_unlike", "applied"),
    ("relike_unlike_verify", "applied"),
    ("relike_like", "applied"),
    ("relike_verify", "applied"),
]
# The unlike still reads 'like' (it lands late, or not at all).
_LATE_UNLIKE = [
    *_RELIKED[:2],
    ("relike_unlike_verify", "failed"),
    ("relike_like", "applied"),
    ("relike_verify", "applied"),
    ("relike_lm_check", "applied"),
]


def _unrendered_a(
    session: Session,
    shown_as: str | None = "A",
    account: type[FakeAccount] = FakeAccount,
) -> tuple[DiagnosisItem, FakeAccount]:
    """LL ``x A y`` with A liked but not shown in YT Music; once re-liked, A
    shows as ``shown_as``."""
    item = unrendered(session, make_diagnosis(session))
    session.commit()
    acct = account(["x", "A", "y"], renders={"A": None})
    acct.relike_renders = {"A": shown_as}
    return item, acct


def _run_relike(
    session: Session,
    shown_as: str | None = "A",
    account: type[FakeAccount] = FakeAccount,
    action: Callable[[DiagnosisItem], PlannedAction] = relike,
    **account_attrs: Any,
) -> tuple[DiagnosisItem, FakeAccount, ExecResult]:
    """Run one relike of ``_unrendered_a`` against an account with ``account_attrs`` set."""
    item, acct = _unrendered_a(session, shown_as, account)
    for name, value in account_attrs.items():
        setattr(acct, name, value)
    return item, acct, execute(session, [action(item)], [], ytm=acct, yt=acct)


def _two_unrendered(session: Session) -> tuple[DiagnosisItem, DiagnosisItem, FakeAccount]:
    """Two unrendered As (A2 older, A1 newer), both shown once re-liked."""
    diag = make_diagnosis(session)
    older = unrendered(session, diag, a="A2")
    newer = unrendered(session, diag, a="A1")
    session.commit()
    acct = FakeAccount(["A1", "x", "A2"], renders={"A1": None, "A2": None})
    acct.relike_renders = {"A1": "A1", "A2": "A2"}
    return older, newer, acct


@pytest.mark.parametrize(("shown_as", "diff"), [("A", "+A"), ("T", "+T")])
def test_relike_makes_yt_music_show_a(
    session: Session, sleeps: list[float], shown_as: str, diff: str
) -> None:
    item, acct, res = _run_relike(session, shown_as)

    assert res == ExecResult(applied=1, failed=0, skipped=0)
    assert acct.rate_calls == [("A", "none"), ("A", "like")]
    assert acct.liked[0] == "A"  # the re-like moved it to the top
    session.refresh(item)
    assert item.status == "applied"
    rows = _attempts(session, item.id)
    assert [(r.kind, r.status) for r in rows] == [*_RELIKED, ("relike_lm_check", "applied")]
    assert rows[-1].reason == f"as expected: {diff}"
    assert sleeps == [5, 5]  # no LM re-read
    assert acct.lm_reads == 2  # baseline, check


def test_a_relike_yt_music_still_does_not_show_is_skipped(
    session: Session, sleeps: list[float]
) -> None:
    item, acct, res = _run_relike(session, None)

    assert res == ExecResult(applied=0, failed=0, skipped=1)
    assert "A" in acct.liked
    session.refresh(item)
    assert item.status == "skipped"
    rows = _attempts(session, item.id)
    assert [(r.kind, r.status) for r in rows] == [*_RELIKED, ("relike_lm_check", "skipped")]
    assert "still doesn't show" in rows[-1].reason
    assert sleeps == [5, 5, 15]
    assert acct.lm_reads == 3


def test_a_relike_whose_a_is_no_longer_liked_is_skipped_without_writes(session: Session) -> None:
    item = unrendered(session, make_diagnosis(session))
    session.commit()
    acct = FakeAccount(["x", "y"])

    res = execute(session, [relike(item)], [], ytm=acct, yt=acct)

    assert res == ExecResult(applied=0, failed=0, skipped=1)
    assert acct.rate_calls == []
    session.refresh(item)
    assert item.status == "skipped"
    assert _steps(session, item.id) == [("relike_precheck", "skipped")]


def test_a_relike_whose_like_does_not_land_leaves_a_unliked(session: Session) -> None:
    """Both re-like attempts read back unliked. The LM check still runs — an
    unrendered A leaves it unchanged — then A is reported and the run stops."""
    item, acct, res = _run_relike(session, like_does_not_land={"A"})

    assert res == ExecResult(
        applied=0, failed=1, skipped=0, left_unliked=("A",), aborted=relike_stop("A", liked=False)
    )
    assert "A" not in acct.liked
    session.refresh(item)
    assert item.status == "open"
    rows = _attempts(session, item.id)
    assert [(r.kind, r.status) for r in rows] == [
        *_RELIKED[:3],
        ("relike_like", "applied"),
        ("relike_verify", "failed"),
        ("relike_like", "applied"),
        ("relike_verify", "failed"),
        ("relike_lm_check", "applied"),
    ]
    assert rows[-1].reason.startswith("no change")
    assert stranded_unliked_video_ids(session) == {"A"}


def test_a_relike_whose_first_like_errors_is_retried(session: Session) -> None:
    class FirstLikeErrors(FakeAccount):
        def rate_video(self, video_id: str, rating: str) -> None:
            if (video_id, rating) == ("A", "like") and (video_id, rating) not in self.rate_calls:
                self.rate_calls.append((video_id, rating))
                raise YouTubeWriteError(video_id, rating, "boom")
            super().rate_video(video_id, rating)

    item, acct, res = _run_relike(session, account=FirstLikeErrors)

    assert res == ExecResult(applied=1, failed=0, skipped=0)
    assert acct.rate_calls == [("A", "none"), ("A", "like"), ("A", "like")]
    assert _steps(session, item.id) == [
        *_RELIKED[:3],
        ("relike_like", "failed"),
        *_RELIKED[3:],
        ("relike_lm_check", "applied"),
    ]


def test_an_unconfirmed_relike_unlike_fails_and_stops_the_run(session: Session) -> None:
    """getRating(A) still reads 'like' after the unlike, so the state is unclear:
    the re-like and LM check still run, then the run stops for a re-scan."""
    item, acct, res = _run_relike(session, unlike_lands_late={"A": 2})

    assert res == ExecResult(applied=0, failed=1, skipped=0, aborted=relike_stop("A", liked=True))
    assert acct.rate_calls == [("A", "none"), ("A", "like")]
    session.refresh(item)
    assert item.status == "open"
    assert _steps(session, item.id) == _LATE_UNLIKE


@pytest.mark.parametrize(("change", "diff"), [("drop_y", "-y +A"), ("add_z", "+A +z")])
def test_a_relike_that_changes_lm_otherwise_stops_the_run(
    session: Session, change: str, diff: str
) -> None:
    """Re-liking A may add its own entry, nothing else: an entry gone, or a
    second one added, means LM changed in a way the diagnosis doesn't explain.
    A stays liked."""

    class OtherChange(FakeAccount):
        def fetch_liked_songs(self, limit: int | None = None) -> list[dict[str, Any]]:
            songs = super().fetch_liked_songs(limit)
            if self.lm_reads == 1:
                return songs
            if change == "drop_y":
                return [s for s in songs if s["videoId"] != "y"]
            return [*songs, {"videoId": "z"}]

    item, acct, res = _run_relike(session, account=OtherChange)

    assert res == ExecResult(applied=0, failed=1, skipped=0, aborted=relike_stop("A", liked=True))
    assert "A" in acct.liked
    session.refresh(item)
    assert item.status == "open"
    rows = _attempts(session, item.id)
    assert [(r.kind, r.status) for r in rows] == [*_RELIKED, ("relike_lm_check", "failed")]
    assert rows[-1].reason.startswith(
        f"expected nothing removed and at most one entry added, got {diff}"
    )


def test_lm_read_failure_after_a_relike_stops_the_run(session: Session) -> None:
    item, acct, res = _run_relike(
        session, lm_read_errors={2: UnexpectedResponseError("network down")}
    )

    assert (res.applied, res.failed, res.skipped) == (0, 1, 0)
    assert res.aborted is not None and "network down" in res.aborted
    assert "A" in acct.liked
    assert _steps(session, item.id) == [*_RELIKED, ("relike_lm_check", "failed")]


def test_quota_on_the_relike_unlike_sends_nothing(session: Session) -> None:
    item, acct, res = _run_relike(session, quota_after=1)  # the precheck passes

    assert res == ExecResult(applied=0, failed=1, skipped=0, quota_exhausted=True)
    assert acct.rate_calls == [("A", "none")]
    rows = _attempts(session, item.id)
    assert [(r.kind, r.status) for r in rows] == _RELIKED[:1] + [("relike_unlike", "failed")]
    assert rows[-1].reason.startswith(QUOTA_REJECTED)
    assert stranded_unliked_video_ids(session) == frozenset()


def test_quota_on_the_relike_likes_still_runs_the_lm_check(session: Session) -> None:
    item, acct, res = _run_relike(session, quota_after=3)  # precheck, unlike, its verify

    assert res == ExecResult(
        applied=0,
        failed=1,
        skipped=0,
        quota_exhausted=True,
        left_unliked=("A",),
        aborted=relike_stop("A", liked=False),
    )
    assert _steps(session, item.id) == [
        *_RELIKED[:3],
        ("relike_like", "failed"),
        ("relike_like", "failed"),
        ("relike_lm_check", "applied"),
    ]
    assert stranded_unliked_video_ids(session) == {"A"}  # newest settling row: the unlike


def test_an_interrupt_during_a_relikes_lm_check_strands_a(session: Session) -> None:
    factory = make_session_factory(session.bind)
    item, acct = _unrendered_a(session)
    acct.lm_read_errors = {2: KeyboardInterrupt()}

    with pytest.raises(KeyboardInterrupt):
        execute(session, [relike(item)], [], ytm=acct, yt=acct)

    fresh = factory()
    try:
        assert _steps(fresh, item.id) == [*_RELIKED, ("interrupted", "failed")]
        assert stranded_unliked_video_ids(fresh) == {"A"}
    finally:
        fresh.close()


def test_two_relikes_check_lm_once_each(session: Session) -> None:
    older, newer, acct = _two_unrendered(session)

    res = execute(session, [relike(older, "A2"), relike(newer, "A1")], [], ytm=acct, yt=acct)

    assert res == ExecResult(applied=2, failed=0, skipped=0)
    assert acct.rate_calls == [("A2", "none"), ("A2", "like"), ("A1", "none"), ("A1", "like")]
    assert acct.lm == ["A1", "A2", "x"]
    assert acct.lm_reads == 3  # baseline + one check per action


def test_a_relike_unlike_that_errors_but_lands_fails_without_stopping(session: Session) -> None:
    """The unlike errors yet lands, and the rest goes as planned: ``failed``
    for the errored call, but A and LM are as expected, so the next relike runs
    against this check's read."""
    older, newer, acct = _two_unrendered(session)
    acct.rate_errors_after_landing = {("A2", "none")}

    res = execute(session, [relike(older, "A2"), relike(newer, "A1")], [], ytm=acct, yt=acct)

    assert res == ExecResult(applied=1, failed=1, skipped=0)
    assert acct.rate_calls == [("A2", "none"), ("A2", "like"), ("A1", "none"), ("A1", "like")]
    session.refresh(older)
    session.refresh(newer)
    assert (older.status, newer.status) == ("open", "applied")
    assert _steps(session, older.id) == [
        _RELIKED[0],
        ("relike_unlike", "failed"),
        *_RELIKED[2:],
        ("relike_lm_check", "applied"),
    ]
    assert acct.lm_reads == 3  # baseline + one check per action


# ---------------------------------------------------------------------------
# execute — relike_ytmusic (YT Music hides likes made on YouTube)
# ---------------------------------------------------------------------------


def _run_relike_ytmusic(
    session: Session, account: type[FakeAccount] = FakeAccount, **account_attrs: Any
) -> tuple[DiagnosisItem, FakeAccount, ExecResult]:
    """One relike in YT Music of an A that a YouTube re-like would leave hidden."""
    return _run_relike(session, None, account, relike_ytmusic, **account_attrs)


def test_relike_ytmusic_shows_a_like_youtube_relikes_leave_hidden(
    session: Session, sleeps: list[float]
) -> None:
    item, acct, res = _run_relike_ytmusic(session)

    assert res == ExecResult(applied=1, failed=0, skipped=0)
    assert acct.rate_calls == []  # nothing was rated on YouTube
    assert acct.rate_song_calls == [("A", "none"), ("A", "like")]
    assert acct.rating_reads == ["A", "A", "A"]  # precheck, unlike, like
    assert acct.lm == ["A", "x", "y"]
    session.refresh(item)
    assert item.status == "applied"
    rows = _attempts(session, item.id)
    assert [(r.kind, r.status) for r in rows] == [*_RELIKED, ("relike_lm_check", "applied")]
    assert rows[1].reason == "YT Music rate_song(none) ok"
    assert sleeps == [5, 5]


def test_a_relike_ytmusic_like_that_errors_but_lands_is_confirmed_by_the_retry(
    session: Session,
) -> None:
    class FirstLikeTimesOut(FakeAccount):
        def rate_song(self, video_id: str, rating: str) -> None:
            first = (video_id, rating) not in self.rate_song_calls
            super().rate_song(video_id, rating)
            if first and rating == "like":
                raise UnexpectedResponseError("timed out")

    _, acct, res = _run_relike_ytmusic(session, FirstLikeTimesOut)

    assert res == ExecResult(applied=1, failed=0, skipped=0)
    assert acct.rate_song_calls == [("A", "none"), ("A", "like"), ("A", "like")]
    assert acct.rate_calls == []


def test_a_relike_ytmusic_that_cannot_like_falls_back_to_youtube_and_stops(
    session: Session,
) -> None:
    """YT Music took the unlike but refuses the like: a YouTube like keeps A
    liked, hidden as it was, and the run stops with the finding open."""
    item, acct, res = _run_relike_ytmusic(session, rate_song_errors={("A", "like")})

    assert res == ExecResult(applied=0, failed=1, skipped=0, aborted=relike_stop("A", liked=True))
    assert acct.rate_song_calls == [("A", "none"), ("A", "like"), ("A", "like")]
    assert acct.rate_calls == [("A", "like")]
    assert "A" in acct.liked and "A" not in acct.lm
    session.refresh(item)
    assert item.status == "open"
    rows = _attempts(session, item.id)
    assert [(r.kind, r.status) for r in rows] == [
        *_RELIKED[:3],
        ("relike_like", "failed"),
        ("relike_like", "failed"),
        *_RELIKED[3:],
        ("relike_lm_check", "applied"),
    ]
    assert rows[3].reason == "YT Music rate_song(like): rate_song boom"
    assert stranded_unliked_video_ids(session) == frozenset()


def test_a_relike_ytmusic_whose_every_like_fails_leaves_a_unliked(session: Session) -> None:
    _, acct, res = _run_relike_ytmusic(
        session, rate_song_errors={("A", "like")}, rate_errors={("A", "like")}
    )

    assert res == ExecResult(
        applied=0, failed=1, skipped=0, left_unliked=("A",), aborted=relike_stop("A", liked=False)
    )
    assert "A" not in acct.liked
    assert stranded_unliked_video_ids(session) == {"A"}


class _OtherAccountInYTMusic(FakeAccount):
    """YT Music takes ratings but is signed in to another account."""

    def rate_song(self, video_id: str, rating: str) -> None:
        self.rate_song_calls.append((video_id, rating))


@pytest.mark.parametrize(
    ("account", "attrs"),
    [(FakeAccount, {"rate_song_errors": {("A", "none")}}), (_OtherAccountInYTMusic, {})],
)
def test_a_relike_ytmusic_whose_unlike_does_not_take_never_likes_in_ytmusic(
    session: Session, account: type[FakeAccount], attrs: dict[str, Any]
) -> None:
    """The like that guards against a late unlike goes to YouTube: another
    account in YT Music must not gain one. A stays liked and hidden."""
    item, acct, res = _run_relike_ytmusic(session, account, **attrs)

    assert res == ExecResult(applied=0, failed=1, skipped=0, aborted=relike_stop("A", liked=True))
    assert acct.rate_song_calls == [("A", "none")]
    assert acct.rate_calls == [("A", "like")]
    assert acct.liked == ["x", "A", "y"]
    assert acct.lm == ["x", "y"]
    session.refresh(item)
    assert item.status == "open"
    assert stranded_unliked_video_ids(session) == frozenset()


def test_an_interrupt_during_a_relike_ytmusic_strands_a(session: Session) -> None:
    class InterruptedLike(FakeAccount):
        def rate_song(self, video_id: str, rating: str) -> None:
            if rating == "like":
                raise KeyboardInterrupt
            super().rate_song(video_id, rating)

    item, acct = _unrendered_a(session, None, InterruptedLike)

    with pytest.raises(KeyboardInterrupt):
        execute(session, [relike_ytmusic(item)], [], ytm=acct, yt=acct)

    assert "A" not in acct.liked
    assert _steps(session, item.id) == [*_RELIKED[:3], ("interrupted", "failed")]
    assert stranded_unliked_video_ids(session) == {"A"}


def test_quota_during_a_relike_ytmusic_reports_a_and_stops(session: Session) -> None:
    """The ratings cost no quota but confirming them does: once it is gone, A's
    like lands unconfirmed, so A is reported and nothing else runs."""
    older, newer, acct = _two_unrendered(session)
    acct.quota_after = 2  # precheck and the unlike's confirmation

    res = execute(
        session,
        [relike_ytmusic(older, "A2"), relike_ytmusic(newer, "A1")],
        [],
        ytm=acct,
        yt=acct,
    )

    assert (res.failed, res.unattempted, res.quota_exhausted) == (1, 1, True)
    assert res.left_unliked == ("A2",)
    assert "A2" in acct.liked
    assert ("A1", "none") not in acct.rate_song_calls


# ---------------------------------------------------------------------------
# execute — canonicalize (canonical_repoint / canonical_merge)
# ---------------------------------------------------------------------------

_CANONICAL_PRECHECKS = [("canonical_precheck_a", "applied"), ("canonical_precheck_b", "applied")]
_CANONICAL_REPOINTED = [
    *_CANONICAL_PRECHECKS,
    ("canonical_like", "applied"),
    ("canonical_verify", "applied"),
    ("canonical_b_shown", "applied"),
    ("canonical_unlike", "applied"),
    ("canonical_unlike_verify", "applied"),
]
_CANONICAL_MERGED = [
    *_CANONICAL_PRECHECKS,
    ("canonical_unlike", "applied"),
    ("canonical_unlike_verify", "applied"),
]
_CANONICAL_ROLLBACK = [("canonical_rollback", "applied"), ("canonical_rollback_verify", "applied")]


def _canonical(
    session: Session, diag: Diagnosis | None = None, *, a: str = "A", b: str = "B"
) -> DiagnosisItem:
    return pair(session, diag or make_diagnosis(session), ISSUE_CANONICAL_VERSION, a=a, b=b)


def _two_canonical(session: Session) -> tuple[DiagnosisItem, DiagnosisItem]:
    diag = make_diagnosis(session)
    first = _canonical(session, diag, a="A1", b="B1")
    second = _canonical(session, diag, a="A2", b="B2")
    session.commit()
    return first, second


def test_canonical_repoint_moves_the_like_to_b(session: Session) -> None:
    item = _canonical(session)
    session.commit()
    acct = FakeAccount(["x", "A", "y"])

    res = execute(session, [canonical_repoint(item)], [], ytm=acct, yt=acct)

    assert res == ExecResult(applied=1, failed=0, skipped=0)
    assert acct.rate_calls == [("B", "like"), ("A", "none")]
    assert sorted(acct.lm) == ["B", "x", "y"]  # A gone, B added, same length
    session.refresh(item)
    assert item.status == "applied"
    assert item.reason == "diagnosis-time evidence"
    rows = _attempts(session, item.id)
    assert [(r.kind, r.status) for r in rows] == [*_CANONICAL_REPOINTED, ("lm_check", "applied")]
    assert "repoint" in rows[1].reason
    assert rows[-1].reason == "as expected: -A +B"


def test_canonical_repoint_stops_before_unliking_a_when_bs_like_does_not_land(
    session: Session,
) -> None:
    item = _canonical(session)
    session.commit()
    acct = FakeAccount(["x", "A", "y"])
    acct.like_does_not_land = {"B"}

    res = execute(session, [canonical_repoint(item)], [], ytm=acct, yt=acct)

    assert res == ExecResult(applied=0, failed=0, skipped=1)
    assert acct.rate_calls == [("B", "like")]
    assert "A" in acct.liked
    session.refresh(item)
    assert item.status == "skipped"
    assert _steps(session, item.id) == [
        *_CANONICAL_PRECHECKS,
        ("canonical_like", "applied"),
        ("canonical_verify", "skipped"),
    ]


def test_canonical_merge_unlikes_a_and_keeps_b(session: Session) -> None:
    item = _canonical(session)
    session.commit()
    acct = FakeAccount(["B", "x", "A"])

    res = execute(session, [canonical_merge(item)], [], ytm=acct, yt=acct)

    assert res == ExecResult(applied=1, failed=0, skipped=0)
    assert acct.rate_calls == [("A", "none")]
    assert acct.lm == ["B", "x"]
    session.refresh(item)
    assert item.status == "applied"
    assert item.reason == "diagnosis-time evidence"
    rows = _attempts(session, item.id)
    assert [(r.kind, r.status) for r in rows] == [*_CANONICAL_MERGED, ("lm_check", "applied")]
    assert "merge" in rows[1].reason
    assert rows[-1].reason == "as expected: -A"


def test_a_planned_canonical_repoint_whose_b_is_liked_merges(session: Session) -> None:
    item = _canonical(session)
    session.commit()
    acct = FakeAccount(["B", "x", "A"])

    res = execute(session, [canonical_repoint(item)], [], ytm=acct, yt=acct)

    assert res == ExecResult(applied=1, failed=0, skipped=0)
    assert acct.rate_calls == [("A", "none")]
    rows = _attempts(session, item.id)
    assert [(r.kind, r.status) for r in rows] == [*_CANONICAL_MERGED, ("lm_check", "applied")]
    assert "merge" in rows[1].reason


def test_a_planned_canonical_merge_whose_b_is_not_liked_repoints(session: Session) -> None:
    item = _canonical(session)
    session.commit()
    acct = FakeAccount(["x", "A", "y"])

    res = execute(session, [canonical_merge(item)], [], ytm=acct, yt=acct)

    assert res == ExecResult(applied=1, failed=0, skipped=0)
    assert acct.rate_calls == [("B", "like"), ("A", "none")]
    rows = _attempts(session, item.id)
    assert [(r.kind, r.status) for r in rows] == [*_CANONICAL_REPOINTED, ("lm_check", "applied")]
    assert "repoint" in rows[1].reason


def test_two_as_sharing_one_b_repoint_then_merge(session: Session) -> None:
    diag = make_diagnosis(session)
    older = _canonical(session, diag, a="A2")
    newer = _canonical(session, diag, a="A1")
    session.commit()
    acct = FakeAccount(["x", "A1", "A2"])
    actions = [canonical_repoint(older, "A2"), canonical_merge(newer, "A1")]

    res = execute(session, actions, [], ytm=acct, yt=acct)

    assert res == ExecResult(applied=2, failed=0, skipped=0)
    assert acct.rate_calls == [("B", "like"), ("A2", "none"), ("A1", "none")]
    assert acct.lm == ["B", "x"]
    assert _steps(session, older.id) == [*_CANONICAL_REPOINTED, ("lm_check", "applied")]
    assert _steps(session, newer.id) == [*_CANONICAL_MERGED, ("lm_check", "applied")]
    assert acct.lm_reads == 4  # baseline, B shown, one check per action


@pytest.mark.parametrize(
    ("liked", "renders", "shown"),
    [
        (["x", "A", "y"], {"A": "Z"}, 0),  # A's like shows as something else
        (["X", "A"], {"X": "A"}, 2),  # another like also shows as A
    ],
)
def test_canonical_skips_when_lm_does_not_show_a_exactly_once(
    session: Session, liked: list[str], renders: dict[str, str | None], shown: int
) -> None:
    item = _canonical(session)
    session.commit()
    acct = FakeAccount(liked, renders=renders)

    res = execute(session, [canonical_repoint(item)], [], ytm=acct, yt=acct)

    assert res == ExecResult(applied=0, failed=0, skipped=1)
    assert acct.rate_calls == [] and acct.rating_reads == []
    session.refresh(item)
    assert item.status == "skipped"
    [row] = _attempts(session, item.id)
    assert (row.kind, row.status) == ("canonical_precheck_lm", "skipped")
    assert f"A {shown} time(s)" in row.reason


def test_canonical_skips_when_a_is_shown_but_not_liked_itself(session: Session) -> None:
    """LM shows A, but X's like backs that entry."""
    item = _canonical(session)
    session.commit()
    acct = FakeAccount(["X"], renders={"X": "A"})

    res = execute(session, [canonical_repoint(item)], [], ytm=acct, yt=acct)

    assert res == ExecResult(applied=0, failed=0, skipped=1)
    assert acct.rate_calls == []
    session.refresh(item)
    assert item.status == "skipped"
    assert _steps(session, item.id) == [("canonical_precheck_a", "skipped")]


def test_canonical_fails_without_writes_when_bs_rating_is_unreadable(session: Session) -> None:
    item = _canonical(session)
    session.commit()
    acct = FakeAccount(["x", "A", "y"])
    acct.rating_errors = {"B"}

    res = execute(session, [canonical_repoint(item)], [], ytm=acct, yt=acct)

    assert res == ExecResult(applied=0, failed=1, skipped=0)
    assert acct.rate_calls == []
    session.refresh(item)
    assert item.status == "open"
    rows = _attempts(session, item.id)
    assert [(r.kind, r.status) for r in rows] == [
        ("canonical_precheck_a", "applied"),
        ("canonical_precheck_b", "failed"),
    ]
    assert "boom" in rows[-1].reason


def test_canonical_merge_skips_when_b_is_liked_but_not_shown(session: Session) -> None:
    item = _canonical(session)
    session.commit()
    acct = FakeAccount(["B", "x", "A"], renders={"B": None})

    res = execute(session, [canonical_merge(item)], [], ytm=acct, yt=acct)

    assert res == ExecResult(applied=0, failed=0, skipped=1)
    assert acct.rate_calls == []
    session.refresh(item)
    assert item.status == "skipped"
    rows = _attempts(session, item.id)
    assert [(r.kind, r.status) for r in rows] == [
        *_CANONICAL_PRECHECKS,
        ("canonical_precheck_lm", "skipped"),
    ]
    assert "doesn't show B" in rows[-1].reason


def test_canonical_repoint_restores_a_and_undoes_b_when_another_song_drops(
    session: Session,
) -> None:
    """A1's like shows as C (the A1 entry is D's), so unliking it drops C: A1
    is re-liked, B's like undone, and the run stops."""
    first, second = _two_canonical(session)
    acct = FakeAccount(["x", "D", "A1", "A2"], renders={"D": "A1", "A1": "C"})
    actions = [canonical_repoint(first, "A1", "B1"), canonical_repoint(second, "A2", "B2")]

    res = execute(session, actions, [], ytm=acct, yt=acct)

    assert res == ExecResult(
        applied=0, failed=0, skipped=1, restored=1, unattempted=1, aborted=CANONICALIZE_STOP
    )
    assert acct.rate_calls == [("B1", "like"), ("A1", "none"), ("A1", "like"), ("B1", "none")]
    assert "A1" in acct.liked and "B1" not in acct.liked
    session.refresh(first)
    assert first.status == "skipped"
    assert _steps(session, first.id) == [*_CANONICAL_REPOINTED, *_RESTORED, *_CANONICAL_ROLLBACK]
    assert _attempts(session, second.id) == []


def test_canonical_merge_restores_a_when_lm_does_not_change(session: Session) -> None:
    diag = make_diagnosis(session)
    first = _canonical(session, diag, a="A1")
    second = _canonical(session, diag, a="A2", b="B2")
    session.commit()
    acct = FakeAccount(["B", "x", "A1", "A2"])
    acct.lm_stale_reads = {2, 3}  # both post-unlike reads still show A1
    actions = [canonical_merge(first, "A1"), canonical_repoint(second, "A2", "B2")]

    res = execute(session, actions, [], ytm=acct, yt=acct)

    assert res == ExecResult(
        applied=0, failed=0, skipped=1, restored=1, unattempted=1, aborted=CANONICALIZE_STOP
    )
    assert acct.rate_calls == [("A1", "none"), ("A1", "like")]
    assert "A1" in acct.liked
    assert _steps(session, first.id) == [*_CANONICAL_MERGED, *_RESTORED]
    assert _attempts(session, second.id) == []


def test_quota_on_the_canonical_unlike_leaves_a_liked(session: Session) -> None:
    first, second = _two_canonical(session)
    acct = FakeAccount(["A1", "A2"])
    acct.quota_after = 4  # 2 prechecks + like B1 + getRating B1
    actions = [canonical_repoint(first, "A1", "B1"), canonical_repoint(second, "A2", "B2")]

    res = execute(session, actions, [], ytm=acct, yt=acct)

    assert res == ExecResult(
        applied=0,
        failed=1,
        skipped=0,
        quota_exhausted=True,
        unattempted=1,
        left_liked=("B1",),
        aborted=ROLLBACK_STOP,
    )
    # The last two were rejected by the quota: nothing was sent.
    assert acct.rate_calls == [("B1", "like"), ("A1", "none"), ("B1", "none")]
    assert "A1" in acct.liked
    rows = _attempts(session, first.id)
    assert [(r.kind, r.status) for r in rows] == [
        *_CANONICAL_REPOINTED[:5],
        ("canonical_unlike", "failed"),
        ("canonical_rollback", "failed"),
    ]
    assert rows[5].reason.startswith(QUOTA_REJECTED)
    assert stranded_unliked_video_ids(session) == frozenset()


def test_an_interrupt_after_the_canonical_unlike_strands_a(session: Session) -> None:
    factory = make_session_factory(session.bind)
    item = _canonical(session)
    session.commit()
    acct = FakeAccount(["x", "A", "y"])
    acct.lm_read_errors = {3: KeyboardInterrupt()}  # after the baseline and B shown

    with pytest.raises(KeyboardInterrupt):
        execute(session, [canonical_repoint(item)], [], ytm=acct, yt=acct)

    assert acct.rate_calls == [("B", "like"), ("A", "none")]
    fresh = factory()
    try:
        assert _steps(fresh, item.id) == [*_CANONICAL_REPOINTED, ("interrupted", "failed")]
        assert fresh.get(DiagnosisItem, item.id).status == "open"
        assert stranded_unliked_video_ids(fresh) == {"A"}
    finally:
        fresh.close()


def test_a_failed_canonical_restore_leaves_a_unliked_and_stops(session: Session) -> None:
    """Unliking A drops another song and A's re-like fails: A is reported, B's like
    stays (it is the song's only like now), and the run stops."""
    item = _canonical(session)
    session.commit()
    acct = FakeAccount(["x", "D", "A"], renders={"D": "A", "A": "C"})
    acct.rate_errors = {("A", "like")}

    res = execute(session, [canonical_repoint(item)], [], ytm=acct, yt=acct)

    assert res == ExecResult(
        applied=0, failed=1, skipped=0, left_unliked=("A",), aborted=CANONICALIZE_STOP
    )
    assert acct.rate_calls == [("B", "like"), ("A", "none"), ("A", "like")]
    assert "A" not in acct.liked and "B" in acct.liked
    session.refresh(item)
    assert item.status == "open"
    assert _steps(session, item.id) == [
        *_CANONICAL_REPOINTED,
        ("lm_check", "failed"),
        ("restore_like", "failed"),
    ]
    assert stranded_unliked_video_ids(session) == {"A"}


def test_lm_read_failure_after_the_canonical_unlike_keeps_its_own_stop(session: Session) -> None:
    item = _canonical(session)
    session.commit()
    acct = FakeAccount(["x", "A", "y"])
    acct.lm_read_errors = {3: UnexpectedResponseError("network down")}

    res = execute(session, [canonical_repoint(item)], [], ytm=acct, yt=acct)

    assert (res.applied, res.failed, res.skipped, res.restored) == (0, 0, 1, 1)
    assert res.aborted is not None and "network down" in res.aborted
    assert res.aborted != CANONICALIZE_STOP
    assert acct.rate_calls == [("B", "like"), ("A", "none"), ("A", "like"), ("B", "none")]
    assert "A" in acct.liked and "B" not in acct.liked
    assert _steps(session, item.id) == [
        *_CANONICAL_REPOINTED,
        ("lm_check", "failed"),
        ("restore_like", "applied"),
        ("restore_verify", "applied"),
        *_CANONICAL_ROLLBACK,
    ]


def test_a_failed_b_rollback_after_a_canonical_restore_reports_b(session: Session) -> None:
    item = _canonical(session)
    session.commit()
    acct = FakeAccount(["x", "D", "A"], renders={"D": "A", "A": "C"})
    acct.rate_errors = {("B", "none")}

    res = execute(session, [canonical_repoint(item)], [], ytm=acct, yt=acct)

    assert res == ExecResult(
        applied=0, failed=0, skipped=1, restored=1, left_liked=("B",), aborted=ROLLBACK_STOP
    )
    assert acct.rate_calls == [("B", "like"), ("A", "none"), ("A", "like"), ("B", "none")]
    assert "A" in acct.liked and "B" in acct.liked
    assert _steps(session, item.id) == [
        *_CANONICAL_REPOINTED,
        *_RESTORED,
        ("canonical_rollback", "failed"),
    ]
