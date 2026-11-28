"""议决策略与状态闸。"""
from __future__ import annotations

import time

from fastapi import HTTPException

from models import PROPOSAL_STATES, SNAPSHOT_STATES, TIMELOCK_STATES


def assert_proposal_status(row, *allowed: str) -> None:
    if row is None:
        raise HTTPException(404, "提案不存在")
    if row["status"] not in allowed:
        raise HTTPException(409, f"提案状态不允许：当前={row['status']} 允许={allowed}")


def voting_is_closed(row, now: float | None = None) -> bool:
    """截止判定：voting_ends_at 当刻即关闭（>= 口径），全链路唯一口径。"""
    if row is None or not row["voting_ends_at"]:
        return False
    current = time.time() if now is None else now
    return current >= float(row["voting_ends_at"])


def effective_ballot_totals(conn, proposal_id: int, voting_ends_at: float | None) -> dict:
    """按截止戳拆账：有效票（截止前）与迟到票（截止当刻及以后）分开聚合。

    迟到票永不进出席/法定人数测算；只读正式 ballots 表，账实同源。
    """
    if voting_ends_at is None:
        # 无截止窗：全部为有效票，SQL 内不出现占位符
        row = conn.execute(
            """
            SELECT
              COALESCE(SUM(CASE WHEN choice='yes' THEN power END),0) AS yes_power,
              COALESCE(SUM(CASE WHEN choice='no' THEN power END),0) AS no_power,
              COALESCE(SUM(CASE WHEN choice='abstain' THEN power END),0) AS abstain_power,
              0 AS late_power,
              COUNT(*) AS ballot_count,
              0 AS late_ballot_count
            FROM ballots WHERE proposal_id=?
            """,
            (proposal_id,),
        ).fetchone()
        return {k: row[k] for k in row.keys()}

    # 六个 CASE 各需一个截止戳占位符，末位再补 proposal_id
    params: list = [voting_ends_at] * 6 + [proposal_id]
    row = conn.execute(
        """
        SELECT
          COALESCE(SUM(CASE WHEN created_at < ? AND choice='yes' THEN power END),0) AS yes_power,
          COALESCE(SUM(CASE WHEN created_at < ? AND choice='no' THEN power END),0) AS no_power,
          COALESCE(SUM(CASE WHEN created_at < ? AND choice='abstain' THEN power END),0) AS abstain_power,
          COALESCE(SUM(CASE WHEN created_at >= ? THEN power END),0) AS late_power,
          SUM(CASE WHEN created_at < ? THEN 1 ELSE 0 END) AS ballot_count,
          SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END) AS late_ballot_count
        FROM ballots WHERE proposal_id=?
        """,
        params,
    ).fetchone()
    return {k: row[k] for k in row.keys()}



def assert_snapshot_status(row, *allowed: str) -> None:
    if row is None:
        raise HTTPException(404, "快照不存在")
    if row["status"] not in allowed:
        raise HTTPException(409, f"快照状态不允许：当前={row['status']} 允许={allowed}")


def assert_queue_status(row, *allowed: str) -> None:
    if row is None:
        raise HTTPException(404, "时锁条目不存在")
    if row["status"] not in allowed:
        raise HTTPException(409, f"时锁状态不允许：当前={row['status']} 允许={allowed}")


def assert_council_active(row) -> None:
    if row is None:
        raise HTTPException(404, "议事会不存在")
    if row["status"] != "active":
        raise HTTPException(409, "议事会未激活")


def quorum_ok(yes: float, no: float, abstain: float, total: float, quorum_bps: int, pass_bps: int) -> tuple[bool, bool]:
    cast = yes + no + abstain
    if total <= 0:
        return False, False
    reached = (cast / total) * 10000 >= quorum_bps
    passed = reached and (yes / max(cast, 1e-9)) * 10000 >= pass_bps
    return reached, passed


def known_states() -> dict:
    return {
        "proposal": list(PROPOSAL_STATES),
        "snapshot": list(SNAPSHOT_STATES),
        "timelock": list(TIMELOCK_STATES),
    }
