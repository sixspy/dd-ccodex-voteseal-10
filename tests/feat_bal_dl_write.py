"""voteseal-10 回执复现链·甲路径（截止禁票）。

口径：超过 voting_ends_at 的投票整笔拒写——
  - 接口返回 409；
  - ballots 正式选票零增；
  - proposals 票面（yes/no/abstain_power）零改；
  - 仅留一条 ballot.rejected 审计（迟到清册），非正式选票；
  - 截止时刻（含 voting_ends_at 当刻）即禁票。
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod

DB_FILE = ROOT / "data" / "test_voteseal10_write.db"
dbmod.DB_PATH = DB_FILE
if DB_FILE.exists():
    DB_FILE.unlink()

import ballots_svc  # noqa: E402
import policies  # noqa: E402
from app import app  # noqa: E402


@pytest.fixture(scope="module")
def client():
    dbmod.init_db()
    with TestClient(app) as c:
        yield c


def _headers(client, username="admin", password="admin123"):
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _make_voting_proposal(client, h, *, voting_secs):
    """新建快照+提案并公示，返回 (proposal_id, voting_ends_at)。"""
    snap = client.post(
        "/api/snapshots",
        headers=h,
        json={"code": f"SNAP-DL-W-{time.time_ns()}", "council_id": 1, "block_label": "dl-write"},
    ).json()
    client.post(f"/api/snapshots/{snap['id']}/freeze", headers=h)
    prop = client.post(
        "/api/proposals",
        headers=h,
        json={
            "code": f"PROP-DL-W-{time.time_ns()}",
            "council_id": 1,
            "title": "截止禁票甲案",
            "body": "截止后整笔拒写",
            "calldata_digest": "cd_dl_write",
        },
    ).json()
    r = client.post(
        f"/api/proposals/{prop['id']}/publish",
        headers=h,
        json={"snapshot_id": snap["id"], "voting_secs": voting_secs},
    )
    assert r.status_code == 200, r.text
    detail = client.get(f"/api/proposals/{prop['id']}", headers=h).json()
    return detail["id"], float(detail["voting_ends_at"])


def _formal_ballot_count(conn, proposal_id: int) -> int:
    return conn.execute(
        "SELECT COUNT(*) c FROM ballots WHERE proposal_id=?", (proposal_id,)
    ).fetchone()["c"]


def _tally_row(conn, proposal_id: int):
    return conn.execute(
        "SELECT yes_power, no_power, abstain_power FROM proposals WHERE id=?",
        (proposal_id,),
    ).fetchone()


def test_ballot_after_deadline_is_rejected_and_zero_official_write(client, monkeypatch):
    """失败测甲：截止后仍插入正式选票。修复后期望整笔拒写、正式零增。"""
    h = _headers(client)
    pid, ends_at = _make_voting_proposal(client, h, voting_secs=60)

    # 截止前先落一张合法票，确认窗口内写入正常
    ok = client.post(
        "/api/ballots",
        headers=h,
        json={"code": f"BAL-DL-W-OK-{time.time_ns()}", "proposal_id": pid,
              "voter": "0xAAA1", "choice": "yes"},
    )
    assert ok.status_code == 200, ok.text

    with dbmod.connect() as conn:
        before_count = _formal_ballot_count(conn, pid)
        before_tally = _tally_row(conn, pid)

    # 时钟拨到截止时刻之后（迟到委托人仍提交 yes）
    monkeypatch.setattr(policies.time, "time", lambda: ends_at + 5)

    late = client.post(
        "/api/ballots",
        headers=h,
        json={"code": f"BAL-DL-W-LATE-{time.time_ns()}", "proposal_id": pid,
              "voter": "0xBBB2", "choice": "yes"},
    )
    assert late.status_code == 409, late.text
    assert "截止" in late.json()["detail"]

    with dbmod.connect() as conn:
        # 正式选票零增
        assert _formal_ballot_count(conn, pid) == before_count
        # 票面零改
        after_tally = _tally_row(conn, pid)
        assert tuple(after_tally) == tuple(before_tally)
        # 迟到票号不得出现在正式选票表
        assert conn.execute(
            "SELECT 1 FROM ballots WHERE proposal_id=? AND voter='0xBBB2'", (pid,)
        ).fetchone() is None


def test_ballot_exactly_at_deadline_is_rejected(client, monkeypatch):
    """截止当刻即禁票（>= 口径，不是仅 > 才拦）。"""
    h = _headers(client)
    pid, ends_at = _make_voting_proposal(client, h, voting_secs=60)

    monkeypatch.setattr(policies.time, "time", lambda: ends_at)
    r = client.post(
        "/api/ballots",
        headers=h,
        json={"code": f"BAL-DL-W-EDGE-{time.time_ns()}", "proposal_id": pid,
              "voter": "0xCCC3", "choice": "no"},
    )
    assert r.status_code == 409, r.text
    with dbmod.connect() as conn:
        assert _formal_ballot_count(conn, pid) == 0


def test_rejected_late_ballot_only_leaves_audit_not_official_ballot(client, monkeypatch):
    """迟到票只许进迟到清册（审计），不得进正式选票，也不得改票面。"""
    h = _headers(client)
    pid, ends_at = _make_voting_proposal(client, h, voting_secs=60)
    late_code = f"BAL-DL-W-AUD-{time.time_ns()}"

    monkeypatch.setattr(policies.time, "time", lambda: ends_at + 10)
    r = client.post(
        "/api/ballots",
        headers=h,
        json={"code": late_code, "proposal_id": pid, "voter": "0xDDD4", "choice": "yes"},
    )
    assert r.status_code == 409

    with dbmod.connect() as conn:
        assert _formal_ballot_count(conn, pid) == 0
        rejected = conn.execute(
            "SELECT * FROM audit_logs WHERE action='ballot.rejected' AND target=?",
            (late_code,),
        ).fetchall()
        assert len(rejected) == 1
        assert "截止" in rejected[0]["detail"]
