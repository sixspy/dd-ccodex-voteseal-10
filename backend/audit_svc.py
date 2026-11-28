"""审计查询。"""
from __future__ import annotations

from fastapi import APIRouter, Depends

from auth import current_user
from db import connect, rows_to_list

router = APIRouter(prefix="/api/audit", tags=["audit"])


@router.get("")
def list_audit(limit: int = 100, user=Depends(current_user)):
    limit = max(1, min(limit, 500))
    with connect() as conn:
        return rows_to_list(
            conn.execute(
                "SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        )


@router.get("/late-ballots")
def late_ballot_register(limit: int = 200, user=Depends(current_user)):
    """迟到票清册：仅收录截止后被整笔拒写的 ballot.rejected 审计。

    秘书核对口径只含截止戳与迟到票号；正式选票表零增，此处不落任何选票。
    """
    limit = max(1, min(limit, 500))
    with connect() as conn:
        rows = rows_to_list(
            conn.execute(
                "SELECT code, actor, target AS ballot_code, detail, created_at "
                "FROM audit_logs WHERE action='ballot.rejected' "
                "ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        )
        for r in rows:
            # detail 形如：投票已截止 ends_at=1732... voter=0x...
            ends_at = None
            for part in r["detail"].split():
                if part.startswith("ends_at="):
                    try:
                        ends_at = float(part.split("=", 1)[1])
                    except ValueError:
                        ends_at = None
            r["voting_ends_at"] = ends_at
        return {
            "count": len(rows),
            "register": rows,
        }
