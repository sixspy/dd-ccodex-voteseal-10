"""voteseal-10 互斥压测命令：race_ballot_deadline。

两路（截止前并发 / 截止当刻齐发）反复抢同一提案的「截止投票互斥」锁，验收：
  1. 截止前每轮恰一成一拒（200/409），正式选票只增一张，票面与票账同源；
  2. 截止后两路皆 409，正式选票零增；
  3. 全程无 500（裸库冲突）、无残留锁；
  4. 迟到清册（ballot.rejected 审计）条数与被拒次数一致。

用法：
  python scripts/race_ballot_deadline.py
"""
from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod

DB_FILE = ROOT / "data" / "test_race_ballot_deadline.db"
dbmod.DB_PATH = DB_FILE
if DB_FILE.exists():
    DB_FILE.unlink()

from fastapi.testclient import TestClient

import ballots_svc
import policies
from app import app
from fastapi import HTTPException

ROUNDS_OPEN = 2  # 截止前并发轮次（选民两两不重叠）
OPEN_PAIRS = [("0xAAA1", "0xBBB2"), ("0xCCC3", "0xDDD4")]
CLOSED_PAIRS = [("0xEEE5", "0xAAA1"), ("0xBBB2", "0xCCC3")]
DEADLINE_KEY_TMPL = "deadline-vote:{pid}"


def _login(client) -> dict:
    r = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    r.raise_for_status()
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _make_voting_proposal(client, h) -> tuple[int, float]:
    snap = client.post(
        "/api/snapshots",
        headers=h,
        json={"code": f"SNAP-RACE-{time.time_ns()}", "council_id": 1, "block_label": "race"},
    ).json()
    client.post(f"/api/snapshots/{snap['id']}/freeze", headers=h)
    prop = client.post(
        "/api/proposals",
        headers=h,
        json={
            "code": f"PROP-RACE-{time.time_ns()}",
            "council_id": 1,
            "title": "截止互斥压测案",
            "body": "race_ballot_deadline",
            "calldata_digest": "cd_race",
        },
    ).json()
    client.post(
        f"/api/proposals/{prop['id']}/publish",
        headers=h,
        json={"snapshot_id": snap["id"], "voting_secs": 3600},
    )
    detail = client.get(f"/api/proposals/{prop['id']}", headers=h).json()
    return detail["id"], float(detail["voting_ends_at"])


class _Body:
    def __init__(self, code, pid, voter):
        self.code = code
        self.proposal_id = pid
        self.voter = voter
        self.choice = "yes"
        self.note = ""


def _fire_pair(pid: int, pair: tuple[str, str]) -> list[dict]:
    results: list[dict] = []
    barrier = threading.Barrier(2)

    def worker(voter: str):
        barrier.wait()
        body = _Body(f"BAL-RACE-{voter}-{time.time_ns()}", pid, voter)
        try:
            ballots_svc.cast_ballot(body, {"username": "admin", "role": "admin"})
            results.append({"voter": voter, "status": 200})
        except HTTPException as exc:
            results.append({"voter": voter, "status": exc.status_code})
        except Exception as exc:  # 裸库冲突即事故
            results.append({"voter": voter, "status": 500, "err": type(exc).__name__})

    threads = [threading.Thread(target=worker, args=(v,)) for v in pair]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def main() -> int:
    dbmod.init_db()
    failures: list[str] = []
    real_time = policies.time.time
    try:
        with TestClient(app) as client:
            h = _login(client)
            pid, ends_at = _make_voting_proposal(client, h)

            # 段一·争用核销：截止前并发，每轮一成一拒
            policies.time.time = lambda: ends_at - 100  # type: ignore[assignment]
            for rnd, pair in enumerate(OPEN_PAIRS):
                res = _fire_pair(pid, pair)
                statuses = sorted(x["status"] for x in res)
                print(f"[open  r{rnd}] {pair} -> {res}")
                if 500 in statuses:
                    failures.append(f"r{rnd} 出现裸库冲突 500：{res}")
                if statuses != [200, 409]:
                    failures.append(f"r{rnd} 期望 [200,409]，实得 {statuses}")

            with dbmod.connect() as conn:
                ballot_n = conn.execute(
                    "SELECT COUNT(*) c FROM ballots WHERE proposal_id=?", (pid,)
                ).fetchone()["c"]
                ballot_sum = conn.execute(
                    "SELECT COALESCE(SUM(power),0) s FROM ballots WHERE proposal_id=?", (pid,)
                ).fetchone()["s"]
                yes_power = conn.execute(
                    "SELECT yes_power FROM proposals WHERE id=?", (pid,)
                ).fetchone()["yes_power"]
            if ballot_n != ROUNDS_OPEN:
                failures.append(f"截止前正式票应恰为 {ROUNDS_OPEN} 张，实得 {ballot_n}")
            if float(yes_power) != float(ballot_sum):
                failures.append(f"账实背离：票面 yes={yes_power} 票账 sum={ballot_sum}")
            print(f"[open  ledger] ballots={ballot_n} yes_power={yes_power} sum={ballot_sum}")

            # 段二·取舍：截止当刻后两路齐发，皆拒、正式零增
            policies.time.time = lambda: ends_at + 1  # type: ignore[assignment]
            before = ballot_n
            for rnd, pair in enumerate(CLOSED_PAIRS):
                res = _fire_pair(pid, pair)
                statuses = sorted(x["status"] for x in res)
                print(f"[close r{rnd}] {pair} -> {res}")
                if statuses != [409, 409]:
                    failures.append(f"截止轮 r{rnd} 期望 [409,409]，实得 {statuses}")

            with dbmod.connect() as conn:
                after = conn.execute(
                    "SELECT COUNT(*) c FROM ballots WHERE proposal_id=?", (pid,)
                ).fetchone()["c"]
                locks_left = conn.execute(
                    "SELECT COUNT(*) c FROM resource_locks WHERE resource_key=?",
                    (DEADLINE_KEY_TMPL.format(pid=pid),),
                ).fetchone()["c"]
                rejected = conn.execute(
                    "SELECT COUNT(*) c FROM audit_logs WHERE action='ballot.rejected'"
                ).fetchone()["c"]
            if after != before:
                failures.append(f"截止后正式票漂移：{before} -> {after}")
            if locks_left != 0:
                failures.append(f"互斥锁残留 {locks_left} 把")
            # 每对仅持锁胜者能走到截止闸并记一条迟到清册；锁败者在互斥闸即被 409
            expected_rejected = len(CLOSED_PAIRS)
            if rejected != expected_rejected:
                failures.append(
                    f"迟到清册应记 {expected_rejected} 条 ballot.rejected，实得 {rejected}"
                )
            print(
                f"[close ledger] ballots_before={before} after={after} "
                f"rejected_audit={rejected} locks={locks_left}"
            )
    finally:
        policies.time.time = real_time  # type: ignore[assignment]

    if failures:
        print("RACE FAILED：")
        for f in failures:
            print(" -", f)
        return 1
    print("RACE OK：截止前一成一拒、账实同源；截止后零正式改、锁无残留。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
