"""voteseal-10 回执复现链·乙路径（影子迟到票假绿）。

口径：迟到票不得进出席测算——
  - 截止后读侧必须明示 voting_closed 与截止时刻；
  - 直接混进 ballots 的影子迟到票（连同被改写的票面列）在法定人数/出席测算中剔除；
  - 提案详情、选票列表须给迟到票打 late 标记并造迟到清册，不得当有效出席展示假绿。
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

DB_FILE = ROOT / "data" / "test_voteseal10_fake.db"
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


def _make_proposal(client, h, *, voting_secs=60):
    snap = client.post(
        "/api/snapshots",
        headers=h,
        json={"code": f"SNAP-DL-F-{time.time_ns()}", "council_id": 1, "block_label": "dl-fake"},
    ).json()
    client.post(f"/api/snapshots/{snap['id']}/freeze", headers=h)
    prop = client.post(
        "/api/proposals",
        headers=h,
        json={
            "code": f"PROP-DL-F-{time.time_ns()}",
            "council_id": 1,
            "title": "迟到票假绿乙案",
            "body": "影子迟到票不得计出席",
            "calldata_digest": "cd_dl_fake",
        },
    ).json()
    r = client.post(
        f"/api/proposals/{prop['id']}/publish",
        headers=h,
        json={"snapshot_id": snap["id"], "voting_secs": voting_secs},
    )
    assert r.status_code == 200, r.text
    detail = client.get(f"/api/proposals/{prop['id']}", headers=h).json()
    return detail


def _dirty_late_write(proposal_id: int, ends_at: float, code: str, voter: str, power: float):
    """模拟快照侧脏读事故：截止后迟到票被写入正式表并改写票面列。"""
    with dbmod.connect() as conn:
        conn.execute(
            "INSERT INTO ballots(code,proposal_id,voter,choice,power,created_at,note) "
            "VALUES(?,?,?,?,?,?,?)",
            (code, proposal_id, voter, "yes", power, ends_at + 5, "脏写迟到票"),
        )
        conn.execute(
            "UPDATE proposals SET yes_power=yes_power+? WHERE id=?", (power, proposal_id)
        )
        conn.commit()


def test_quorum_preview_excludes_late_ballot_and_marks_closed(client, monkeypatch):
    """失败测乙：投票页/法定人数把影子迟到票当成有效出席（假绿）。"""
    h = _headers(client)
    prop = _make_proposal(client, h)
    pid, ends_at = prop["id"], float(prop["voting_ends_at"])

    # 截止前一张合法 yes（0xAAA1=1200）
    monkeypatch.setattr(policies.time, "time", lambda: ends_at - 10)
    ok = client.post(
        "/api/ballots",
        headers=h,
        json={"code": f"BAL-DL-F-OK-{time.time_ns()}", "proposal_id": pid,
              "voter": "0xAAA1", "choice": "yes"},
    )
    assert ok.status_code == 200, ok.text

    # 事故脏写：0xBBB2(800) 迟到 yes，票面列被改写
    late_code = f"BAL-DL-F-LATE-{time.time_ns()}"
    _dirty_late_write(pid, ends_at, late_code, "0xBBB2", 800)

    monkeypatch.setattr(policies.time, "time", lambda: ends_at + 30)
    preview = client.get(f"/api/quorum/preview/{pid}", headers=h)
    assert preview.status_code == 200, preview.text
    body = preview.json()

    # 截止态必须同核明示，而不是只闪一个页角标
    assert body["voting_closed"] is True
    assert body["voting_ends_at"] == ends_at
    assert body["server_time"] >= ends_at

    # 出席测算只含截止前正式票：1200，不含迟到 800
    assert body["cast_power"] == 1200
    assert body["effective_yes_power"] == 1200
    assert body["late_power"] == 800
    assert body["late_ballot_count"] == 1

    # 议事会阈值 quorum=40%（总 3200）：1200 未达法定；若混入迟到 2000 则假绿
    assert body["quorum_reached"] is False
    assert body["would_pass"] is False


def test_proposal_detail_flags_late_ballot_and_keeps_register(client, monkeypatch):
    h = _headers(client)
    prop = _make_proposal(client, h)
    pid, ends_at = prop["id"], float(prop["voting_ends_at"])
    late_code = f"BAL-DL-F-DET-{time.time_ns()}"
    _dirty_late_write(pid, ends_at, late_code, "0xCCC3", 600)
    monkeypatch.setattr(policies.time, "time", lambda: ends_at + 20)

    detail = client.get(f"/api/proposals/{pid}", headers=h).json()
    assert detail["voting_closed"] is True
    late_rows = [b for b in detail["ballots"] if b["late"]]
    assert [b["code"] for b in late_rows] == [late_code]
    assert detail["late_ballots"] == [late_code]
    # 正式有效票清册不含迟到票
    assert all(not b["late"] for b in detail["ballots"] if b["code"] != late_code)


def test_ballot_list_marks_late_and_quorum_matrix_excludes_late(client, monkeypatch):
    h = _headers(client)
    prop = _make_proposal(client, h)
    pid, ends_at = prop["id"], float(prop["voting_ends_at"])
    late_code = f"BAL-DL-F-LST-{time.time_ns()}"
    _dirty_late_write(pid, ends_at, late_code, "0xDDD4", 400)
    monkeypatch.setattr(policies.time, "time", lambda: ends_at + 20)

    rows = client.get(f"/api/ballots?proposal_id={pid}", headers=h).json()
    late = [r for r in rows if r["code"] == late_code]
    assert len(late) == 1 and late[0]["late"] is True

    matrix = client.get("/api/quorum/council/1/matrix", headers=h).json()
    item = next(x for x in matrix["items"] if x["proposal_id"] == pid)
    assert item["voting_closed"] is True
    # 矩阵同样剔除迟到票：有效赞成列为 0，迟到 400 单列
    assert item["yes_power"] == 0
    assert item["late_power"] == 400
