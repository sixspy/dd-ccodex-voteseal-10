"""投票。

voteseal-10 截止禁票案（甲路径：截止后整笔拒写，正式选票零增）：
  - 截止判定走 policies.voting_is_closed 唯一口径，voting_ends_at 当刻即禁；
  - 「截止投票互斥」锁与选票 INSERT、票面 UPDATE 同在一个 BEGIN IMMEDIATE
    事务内提交，跨连接真互斥，败者 409、零正式改；
  - 迟到票不进 ballots，只落 ballot.rejected 审计（迟到清册），票面零改；
  - 读侧按截止戳给选票打 late 标记，迟到票不进任何出席测算。
"""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

import policies
from auth import current_user, require_roles
from db import audit, connect, row_to_dict, rows_to_list
from locks import release, try_acquire
from policies import assert_proposal_status, voting_is_closed

router = APIRouter(prefix="/api/ballots", tags=["ballots"])


class BallotIn(BaseModel):
    code: str
    proposal_id: int
    voter: str
    choice: str = Field(pattern="^(yes|no|abstain)$")
    note: str = ""


def _deadline_key(proposal_id: int) -> str:
    return f"deadline-vote:{proposal_id}"


@router.get("")
def list_ballots(proposal_id: int | None = None, user=Depends(current_user)):
    with connect() as conn:
        if proposal_id:
            rows = conn.execute(
                """
                SELECT b.*,
                       CASE WHEN p.voting_ends_at IS NOT NULL
                                 AND b.created_at >= p.voting_ends_at
                            THEN 1 ELSE 0 END AS late
                FROM ballots b
                JOIN proposals p ON p.id = b.proposal_id
                WHERE b.proposal_id=? ORDER BY b.id
                """,
                (proposal_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT b.*,
                       CASE WHEN p.voting_ends_at IS NOT NULL
                                 AND b.created_at >= p.voting_ends_at
                            THEN 1 ELSE 0 END AS late
                FROM ballots b
                JOIN proposals p ON p.id = b.proposal_id
                ORDER BY b.id DESC LIMIT 200
                """
            ).fetchall()
        data = rows_to_list(rows)
        for item in data:
            item["late"] = bool(item["late"])
        return data


@router.post("")
def cast_ballot(body: BallotIn, user=Depends(require_roles("admin", "delegate"))):
    key = _deadline_key(body.proposal_id)
    with connect() as conn:
        # 零忙等：写锁冲突立即裁决为互斥失败，不排队等窗口
        conn.execute("PRAGMA busy_timeout=0")
        try:
            # 单事务：锁、截止判定、选票 INSERT、票面 UPDATE、审计同生共死
            conn.execute("BEGIN IMMEDIATE")
            if not try_acquire(conn, key, user["username"], "deadline-vote"):
                conn.rollback()
                raise HTTPException(409, "同提案投票争用中")

            prop = conn.execute(
                "SELECT * FROM proposals WHERE id=?", (body.proposal_id,)
            ).fetchone()
            assert_proposal_status(prop, "voting")

            now = policies.time.time()
            if voting_is_closed(prop, now):
                # 甲路径：整笔拒写。仅留迟到清册审计，正式选票零增、票面零改
                audit(
                    conn,
                    user["username"],
                    "ballot.rejected",
                    body.code,
                    f"投票已截止 ends_at={prop['voting_ends_at']} voter={body.voter}",
                )
                release(conn, key, user["username"])
                try:
                    conn.commit()
                except sqlite3.OperationalError as exc:  # 提交撞锁：锁释放后重提，保审计不丢
                    conn.rollback()
                    raise HTTPException(409, f"同提案投票争用中：{exc}") from exc
                raise HTTPException(409, "投票已截止，禁止落正式选票")

            if conn.execute(
                "SELECT 1 FROM ballots WHERE proposal_id=? AND voter=?",
                (body.proposal_id, body.voter),
            ).fetchone():
                conn.rollback()
                raise HTTPException(409, "该地址已投票")
            row = conn.execute(
                "SELECT * FROM snapshot_rows WHERE snapshot_id=? AND address=?",
                (prop["snapshot_id"], body.voter),
            ).fetchone()
            if not row or row["power"] <= 0:
                conn.rollback()
                raise HTTPException(409, "快照中无投票权")
            power = float(row["power"])
            conn.execute(
                "INSERT INTO ballots(code,proposal_id,voter,choice,power,created_at,note) "
                "VALUES(?,?,?,?,?,?,?)",
                (body.code, body.proposal_id, body.voter, body.choice, power, now, body.note),
            )
            col = {"yes": "yes_power", "no": "no_power", "abstain": "abstain_power"}[body.choice]
            conn.execute(
                f"UPDATE proposals SET {col}={col}+? WHERE id=?",
                (power, body.proposal_id),
            )
            audit(conn, user["username"], "ballot.cast", body.code, f"{body.choice}:{power}")
            release(conn, key, user["username"])
            conn.commit()
        except HTTPException:
            raise
        except sqlite3.OperationalError as exc:
            conn.rollback()
            # 写锁争用归一为互斥语义，禁止裸库异常逃逸
            raise HTTPException(409, f"同提案投票争用中：{exc}") from exc
        return row_to_dict(
            conn.execute("SELECT * FROM ballots WHERE code=?", (body.code,)).fetchone()
        )
