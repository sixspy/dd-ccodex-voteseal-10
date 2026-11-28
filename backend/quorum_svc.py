"""法定人数与通过线测算。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

import policies
from auth import current_user
from db import connect, row_to_dict
from policies import effective_ballot_totals, quorum_ok, voting_is_closed

router = APIRouter(prefix="/api/quorum", tags=["quorum"])


@router.get("/preview/{proposal_id}")
def preview(proposal_id: int, user=Depends(current_user)):
    """按截止前正式票面与议事会阈值预估法定人数 / 通过线。

    迟到票（created_at >= voting_ends_at）一律剔除出席，单列迟到清册，
    防止把影子迟到票当有效出席的假绿。
    """
    with connect() as conn:
        prop = conn.execute("SELECT * FROM proposals WHERE id=?", (proposal_id,)).fetchone()
        if not prop:
            raise HTTPException(404, "提案不存在")
        council = conn.execute(
            "SELECT * FROM councils WHERE id=?", (prop["council_id"],)
        ).fetchone()
        if not council:
            raise HTTPException(404, "议事会不存在")
        total = 0.0
        if prop["snapshot_id"]:
            snap = conn.execute(
                "SELECT * FROM power_snapshots WHERE id=?", (prop["snapshot_id"],)
            ).fetchone()
            total = float(snap["total_power"]) if snap else 0.0
        totals = effective_ballot_totals(conn, proposal_id, prop["voting_ends_at"])
        yes = float(totals["yes_power"])
        no = float(totals["no_power"])
        abstain = float(totals["abstain_power"])
        late_power = float(totals["late_power"])
        late_count = int(totals["late_ballot_count"])
        cast = yes + no + abstain
        reached, passed = quorum_ok(
            yes, no, abstain, total, council["quorum_bps"], council["pass_bps"]
        )
        return {
            "proposal": row_to_dict(prop),
            "council": {
                "id": council["id"],
                "code": council["code"],
                "quorum_bps": council["quorum_bps"],
                "pass_bps": council["pass_bps"],
            },
            "total_power": total,
            "cast_power": cast,
            "effective_yes_power": yes,
            "late_power": late_power,
            "late_ballot_count": late_count,
            "turnout_bps": int((cast / total) * 10000) if total > 0 else 0,
            "yes_share_bps": int((yes / cast) * 10000) if cast > 0 else 0,
            "quorum_reached": reached,
            "would_pass": passed,
            "voting_closed": voting_is_closed(prop),
            "voting_ends_at": prop["voting_ends_at"],
            "server_time": policies.time.time(),
            "gap_to_quorum": max(0.0, total * council["quorum_bps"] / 10000 - cast),
            "gap_to_pass": max(0.0, cast * council["pass_bps"] / 10000 - yes) if cast else None,
        }


@router.get("/council/{council_id}/matrix")
def council_matrix(council_id: int, user=Depends(current_user)):
    """议事会下各提案的法定人数矩阵，供治理页对照。"""
    with connect() as conn:
        council = conn.execute("SELECT * FROM councils WHERE id=?", (council_id,)).fetchone()
        if not council:
            raise HTTPException(404, "议事会不存在")
        props = conn.execute(
            "SELECT * FROM proposals WHERE council_id=? ORDER BY id DESC",
            (council_id,),
        ).fetchall()
        out = []
        for prop in props:
            total = 0.0
            if prop["snapshot_id"]:
                snap = conn.execute(
                    "SELECT total_power FROM power_snapshots WHERE id=?",
                    (prop["snapshot_id"],),
                ).fetchone()
                total = float(snap["total_power"]) if snap else 0.0
            totals = effective_ballot_totals(conn, prop["id"], prop["voting_ends_at"])
            reached, passed = quorum_ok(
                totals["yes_power"],
                totals["no_power"],
                totals["abstain_power"],
                total,
                council["quorum_bps"],
                council["pass_bps"],
            )
            out.append(
                {
                    "proposal_id": prop["id"],
                    "code": prop["code"],
                    "status": prop["status"],
                    "yes_power": totals["yes_power"],
                    "no_power": totals["no_power"],
                    "abstain_power": totals["abstain_power"],
                    "total_power": total,
                    "late_power": totals["late_power"],
                    "late_ballot_count": totals["late_ballot_count"],
                    "voting_closed": voting_is_closed(prop),
                    "voting_ends_at": prop["voting_ends_at"],
                    "quorum_reached": reached,
                    "would_pass": passed,
                }
            )
        return {
            "council_id": council_id,
            "council_code": council["code"],
            "quorum_bps": council["quorum_bps"],
            "pass_bps": council["pass_bps"],
            "items": out,
        }
