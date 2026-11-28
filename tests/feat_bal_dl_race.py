"""voteseal-10 回执复现链·争用（截止投票互斥）。

失败测：两路抢同一提案的「截止投票互斥」锁，无 DB 级互斥时双成——
  - 一个 500（裸 sqlite 冲突）或两张正式选票；
修复后期望：
  - 失败者拿 409，正式选票只增一张，败方零正式改；
  - 锁服务 try_acquire 跨连接互斥，不抛裸库异常。
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod

DB_FILE = ROOT / "data" / "test_voteseal10_race.db"
dbmod.DB_PATH = DB_FILE
if DB_FILE.exists():
    DB_FILE.unlink()

import ballots_svc  # noqa: E402
import policies  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from app import app  # noqa: E402
from locks import try_acquire, release  # noqa: E402

LOCK_KEY_TMPL = "deadline-vote:{pid}"


@pytest.fixture(scope="module")
def client():
    dbmod.init_db()
    with TestClient(app) as c:
        yield c


def _headers(client, username="admin", password="admin123"):
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _make_proposal(client, h):
    snap = client.post(
        "/api/snapshots",
        headers=h,
        json={"code": f"SNAP-DL-R-{time.time_ns()}", "council_id": 1, "block_label": "dl-race"},
    ).json()
    client.post(f"/api/snapshots/{snap['id']}/freeze", headers=h)
    prop = client.post(
        "/api/proposals",
        headers=h,
        json={
            "code": f"PROP-DL-R-{time.time_ns()}",
            "council_id": 1,
            "title": "截止互斥争用案",
            "body": "两路抢截止投票互斥锁",
            "calldata_digest": "cd_dl_race",
        },
    ).json()
    r = client.post(
        f"/api/proposals/{prop['id']}/publish",
        headers=h,
        json={"snapshot_id": snap["id"], "voting_secs": 3600},
    )
    assert r.status_code == 200, r.text
    return client.get(f"/api/proposals/{prop['id']}", headers=h).json()


class _Ballot:
    def __init__(self, code, pid, voter):
        self.code = code
        self.proposal_id = pid
        self.voter = voter
        self.choice = "yes"
        self.note = ""


def test_try_acquire_serializes_two_connections():
    """锁服务：跨连接争同一键，败者拿 False，不允许裸 IntegrityError 逃逸。"""
    key = f"deadline-vote:unit-{time.time_ns()}"
    c1 = dbmod.connect()
    c2 = dbmod.connect()
    try:
        assert try_acquire(c1, key, "holder-a", "race") is True
        c1.commit()  # 持锁落盘后，第二连接才能见到占用
        assert try_acquire(c2, key, "holder-b", "race") is False
    finally:
        release(c1, key, "holder-a")
        c1.commit()
        c1.close()
        c2.close()


def test_two_threads_race_one_wins_zero_extra_official_ballot(client, monkeypatch):
    h = _headers(client)
    prop = _make_proposal(client, h)
    pid, ends_at = prop["id"], float(prop["voting_ends_at"])
    monkeypatch.setattr(policies.time, "time", lambda: ends_at - 100)

    # 快照内 5 个选民，取互不重叠的两组对，避免「已投票」干扰争用裁决
    pairs = [("0xAAA1", "0xBBB2"), ("0xCCC3", "0xDDD4")]
    rounds = len(pairs)
    for rnd, (voter_a, voter_b) in enumerate(pairs):
        results: list[dict] = []
        barrier = threading.Barrier(2)

        def worker(voter: str):
            barrier.wait()
            body = _Ballot(f"BAL-DL-R-{rnd}-{voter}-{time.time_ns()}", pid, voter)
            try:
                out = ballots_svc.cast_ballot(body, {"username": "admin", "role": "admin"})
                results.append({"voter": voter, "status": 200, "code": out["code"]})
            except HTTPException as exc:
                results.append({"voter": voter, "status": exc.status_code})
            except Exception as exc:  # 裸库冲突 = 无锁双成事故面
                results.append({"voter": voter, "status": 500, "err": type(exc).__name__})

        t1 = threading.Thread(target=worker, args=(voter_a,))
        t2 = threading.Thread(target=worker, args=(voter_b,))
        t1.start(); t2.start(); t1.join(); t2.join()

        statuses = sorted(x["status"] for x in results)
        # 禁止 500：争用必须走 409 互斥语义
        assert 500 not in statuses, f"第{rnd}轮出现裸库冲突：{results}"
        assert statuses == [200, 409], f"第{rnd}轮期望一成一拒，实得：{results}"

    with dbmod.connect() as conn:
        # 每轮各只允许一张正式票，败方零正式改
        n = conn.execute(
            "SELECT COUNT(*) c FROM ballots WHERE proposal_id=?", (pid,)
        ).fetchone()["c"]
        assert n == rounds
        tally = conn.execute(
            "SELECT yes_power FROM proposals WHERE id=?", (pid,)
        ).fetchone()
        # 每轮胜者算力 1200 或 800，票面增量必须等于正式票算力之和（账实同源）
        ballot_sum = conn.execute(
            "SELECT COALESCE(SUM(power),0) s FROM ballots WHERE proposal_id=?", (pid,)
        ).fetchone()["s"]
        assert float(tally["yes_power"]) == float(ballot_sum)
        # 锁随事务释放，不残留
        assert conn.execute(
            "SELECT COUNT(*) c FROM resource_locks WHERE resource_key=?",
            (LOCK_KEY_TMPL.format(pid=pid),),
        ).fetchone()["c"] == 0


def test_race_at_deadline_both_rejected_when_closed(client, monkeypatch):
    """截止时刻两路齐发：截止态与零增同核，两路皆拒、正式零票。"""
    h = _headers(client)
    prop = _make_proposal(client, h)
    pid, ends_at = prop["id"], float(prop["voting_ends_at"])
    monkeypatch.setattr(policies.time, "time", lambda: ends_at + 1)

    results: list[int] = []
    barrier = threading.Barrier(2)

    def worker(voter: str):
        barrier.wait()
        body = _Ballot(f"BAL-DL-R-CLOSED-{voter}-{time.time_ns()}", pid, voter)
        try:
            ballots_svc.cast_ballot(body, {"username": "admin", "role": "admin"})
            results.append(200)
        except HTTPException as exc:
            results.append(exc.status_code)
        except Exception:
            results.append(500)

    t1 = threading.Thread(target=worker, args=("0xCCC3",))
    t2 = threading.Thread(target=worker, args=("0xDDD4",))
    t1.start(); t2.start(); t1.join(); t2.join()

    assert results == [409, 409]
    with dbmod.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) c FROM ballots WHERE proposal_id=?", (pid,)
        ).fetchone()["c"] == 0
