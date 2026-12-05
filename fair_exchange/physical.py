"""Replay of the *physical cabinet* facts described in the exercise.

Two cases' pick-up periods have elapsed; the copy station has a few cells that
are genuinely reusable again.  Two volunteer editors share the teaching-deposit
locker.  After the window closes the desk must say which cell can take a new
exchange.

Each sub-scenario below runs on its own fresh cabinet so the logical clocks do
not collide; all of them use the *same* acceptance code, so an uncontested case
and the day's two visitors are handled by one system.

1. an old short exchange that a person opened, pushed past retention -- what
   the old claim right became, and whether the desk may truthfully say the
   cabinet holds nothing (it may not, until a real clearance);
2. 待清 -> 真实清柜 (盘点签条) -> 格位移交, with the staggered return (first
   wide cell at beat 2, second only at beat 4);
3. drill packets relocated / returned with their own operation records;
4. the receiving desk booking two cells for a new pair, issuing a receipt
   number per party -- the *first* transaction really going through;
5. the receipt-void mutation (a merely-booked cell is lost; restored, then a
   cell made narrow: still empty, but the pair contract cannot be done);
6. the single acceptance delivered this shift and protected from moves until
   beat 5;
7. 乙's pair appointment at beat 4, leaving before beat 5; when wide cells run
   short the appointment is deferred and rebooked only with the person present.
"""

from __future__ import annotations

import json
import tempfile
from typing import Any, Dict

from .session import Session
from .vault import EARLY, EFFECTIVE, VaultError
from .warehouse import WarehouseError

RETENTION = 10


def _base(root: str) -> Session:
    s = Session(root)
    s.add_party("jia")
    s.add_party("yi")
    for cid in ("A", "B", "C", "D"):
        s.warehouse.add_cell(cid, "WIDE", 0)
    s.warehouse.add_cell("E", "NARROW", 0)
    s.intake.schedule_shift("DAY", "alice", 0, 100)
    s.intake.schedule_shift("NIGHT", "bob", 100, 200)
    return s


def _short_old_exchange(s: Session, order_id: str, cells: Dict[str, str],
                        tick_open: int = 0) -> Dict[str, Any]:
    """Both sides confirmed a short exchange; 甲 opens 乙's original."""
    s.open_case(order_id, "jia", "yi", retention_ticks=RETENTION, tick=tick_open)
    ra = s.deposit(order_id, "jia", b"JIA original (drill)", tick_open + 1)
    rb = s.deposit(order_id, "yi", b"YI original (drill)", tick_open + 1)
    s.vault.set_policy(order_id, EARLY, tick_open + 2)
    s.delegate(order_id, "jia", tick_open + 2)
    s.delegate(order_id, "yi", tick_open + 2)
    s.warehouse.place(cells["jia"], order_id, "jia", ra["ver"], "REAL", tick_open + 1)
    s.warehouse.place(cells["yi"], order_id, "yi", rb["ver"], "REAL", tick_open + 1)
    st = s.status(order_id)
    assert st["state"] == EFFECTIVE
    opened = s.claim_and_open(order_id, "jia", tick_open + 3)
    return {"order_id": order_id, "ver_a": ra["ver"], "ver_b": rb["ver"],
            "retained_until": st["retained_until"],
            "opened_by_jia": {"read_ver": opened["read_ver"], "tick": tick_open + 3}}


def replay_old_expiry(root: str) -> Dict[str, Any]:
    """The old claim right expires, but expiry is not clearance."""
    s = _base(root)
    old = _short_old_exchange(s, "old", {"jia": "A", "yi": "B"})
    ru = old["retained_until"]
    s.advance("old", ru + 1)
    claim_after = None
    try:
        tok = s.claim_token("old", "yi")
        s.vault.claim("old", "yi", tok["id"], tick=ru + 1)
        claim_after = "ALLOWED"
    except VaultError as e:
        claim_after = f"REJECTED:{e.code}"
    disp = s.warehouse.disposition("old", ru + 1)
    out = {
        **old,
        "state_after_expiry": s.status("old")["state"],
        "old_claim_right_after_expiry": claim_after,
        "cells_after_expiry": [
            {"cell_id": c["cell_id"], "status": c["status"],
             "returned_empty": c["returned_empty"]} for c in disp["cells"]],
        "may_say_cabinet_empty": disp["may_say_cabinet_empty"],
        "old_opens_still_queryable": len(s.vault.opens("old")),
        "old_contract_state": s.status("old")["state"],
    }
    s.close()
    return out


def replay_clearance_stagger(root: str) -> Dict[str, Any]:
    """待清 -> 真实清柜 -> 格位移交, with the second cell returning late."""
    s = _base(root)
    old = _short_old_exchange(s, "old", {"jia": "A", "yi": "B"})
    ru = old["retained_until"]
    s.advance("old", ru + 1)
    # 待清 both
    s.warehouse.mark_pending_clear("A", ru + 2, actor="alice", order_id="old")
    s.warehouse.mark_pending_clear("B", ru + 2, actor="alice", order_id="old")
    # beat 2: only the first wide cell comes back
    s.warehouse.clear("A", ru + 2, "admin", "SIGNOFF-BEAT2", order_id="old", actor="admin")
    after_first = s.warehouse.disposition("old", ru + 2)
    # beat 4: the second returns late
    s.warehouse.clear("B", ru + 4, "admin", "SIGNOFF-BEAT4", order_id="old", actor="admin")
    after_second = s.warehouse.disposition("old", ru + 4)
    # handover of responsibility
    h1 = s.warehouse.handover("A", ru + 2, "alice", "bob")
    h2 = s.warehouse.handover("B", ru + 4, "alice", "bob")
    out = {
        "returned_after_first_clear": after_first["returned_empty_cells"],
        "still_stale_after_first": [
            c["cell_id"] for c in after_first["cells"] if c["status"] == "STALE_OCCUPIED"],
        "may_say_cabinet_empty_after_first": after_first["may_say_cabinet_empty"],
        "returned_after_second_clear": after_second["returned_empty_cells"],
        "may_say_cabinet_empty_after_second": after_second["may_say_cabinet_empty"],
        "handovers": [h1, h2],
        "A_history": [e["event"] for e in s.warehouse.cell_history("A")],
    }
    s.close()
    return out


def replay_drill_moves(root: str) -> Dict[str, Any]:
    """Only drill packets live in the old cells; each move keeps its record."""
    s = _base(root)
    s.warehouse.add_cell("F", "WIDE", 0)
    s.warehouse.place("C", "drill1", "vol", 1, "DRILL", 1, actor="alice")
    relocate = s.warehouse.relocate("C", "F", 2, "alice", note="drill move")
    s.warehouse.clear("C", 3, "admin", "SIGNOFF-DRILL", order_id="drill1", actor="admin")
    s.warehouse.place("D", "drill2", "vol", 1, "DRILL", 2, actor="alice")
    returned = s.warehouse.return_packet("D", 3, "alice", note="drill returned")
    out = {
        "relocated": relocate, "returned": returned,
        "C_history": [e["event"] for e in s.warehouse.cell_history("C")],
        "D_history": [e["event"] for e in s.warehouse.cell_history("D")],
        "F_history": [e["event"] for e in s.warehouse.cell_history("F")],
    }
    s.close()
    return out


def replay_first_intake(root: str) -> Dict[str, Any]:
    """Book two genuinely empty wide cells, issue one receipt number per party.
    The exchange itself is a *real* vault order: both deposit, both confirm, so
    each party's cell holds a specific version and each receipt links back to a
    queryable case."""
    s = _base(root)
    w = s.warehouse
    d = s.intake
    w.handover("A", 0, "alice", "bob", note="teaching locker sign-off")
    # make A, B genuinely reusable via real clearance records
    for cid in ("A", "B"):
        w.place(cid, "seed-" + cid, "vol", 1, "DRILL", 0, actor="alice")
        w.clear(cid, 1, "admin", "SIGNOFF-" + cid, order_id="seed-" + cid, actor="admin")
    avail = w.available_wide()
    # the real exchange: both deposit originals, both confirm
    s.open_case("new1", "jia", "yi", retention_ticks=30, tick=4)
    ra = s.deposit("new1", "jia", b"JIA new original", 4)
    rb = s.deposit("new1", "yi", b"YI new original", 4)
    s.confirm("new1", "jia", 5)
    s.confirm("new1", "yi", 5)
    assert s.status("new1")["state"] == EFFECTIVE
    pw = d.request_pair_window("new1", ["jia", "yi"], 5, 20, 5, n_cells=2)
    d.mark_present("jia", 5)
    d.mark_present("yi", 5)
    ful = d.try_fulfill_pair("new1", 5, versions={"jia": ra["ver"], "yi": rb["ver"]},
                             receipt_nos={"jia": "NEW1-JIA", "yi": "NEW1-YI"})
    case_cells = s.case_cells("new1")
    trace = s.trace(receipt_no="NEW1-JIA")
    out = {
        "available_before": avail,
        "pair_window_id": pw["reservation_id"],
        "fulfilled": ful["fulfilled"],
        "cells": ful.get("cells"),
        "vers": {"jia": ra["ver"], "yi": rb["ver"]},
        "receipts": [r["receipt_no"] for r in ful.get("receipts", [])],
        "case_cells": case_cells,
        "contract_state": s.status("new1")["state"],
        "receipt_trace_cell": trace["warehouse"]["receipt"]["receipt"]["cell_id"],
        "receipt_trace_case_state": trace.get("case", {}).get("status", {}).get("state"),
    }
    s.close()
    return out


def replay_receipt_void_and_narrow(root: str) -> Dict[str, Any]:
    """Void only the field-clearance receipt: a merely-booked cell is lost.
    Restore it; make the cell narrow: still empty, but no pair contract."""
    s = _base(root)
    w = s.warehouse
    d = s.intake
    w.add_cell("H2", "WIDE", 0)
    w.place("H2", "seed", "vol", 1, "DRILL", 0, actor="alice")
    w.clear("H2", 1, "admin", "SIGNOFF-H", order_id="seed", actor="admin")
    # only book (do not deliver), then void the receipt
    bk = d.book_single("new2", "jia", "H2", 2)
    void = w.invalidate_clearance("H2", 3, "receipt torn")
    res_state = [r for r in d.reservations() if r["id"] == bk["reservation_id"]][0]["state"]
    deliver_blocked = None
    try:
        d.deliver_single(bk["reservation_id"], 4)
    except WarehouseError as e:
        deliver_blocked = e.code
    # restore the field receipt -> reusable again
    w.restore_clearance("H2", 5, "admin", "SIGNOFF-H2")
    restored_ok = w.reusable("H2")[0]
    # now make it narrow: still empty, but no pair contract
    w.set_width("H2", "NARROW", 6)
    narrow_empty = w.cell("H2")["state"] == "EMPTY"
    narrow_ok, narrow_why = w.reusable("H2")
    # one *wide* cell is available plus one narrow-but-empty cell: the pair
    # contract needs two wide cells, so it still cannot be done -- even though
    # the empty-cell fact is unchanged.
    w.add_cell("G", "WIDE", 7)
    w.restore_clearance("G", 7, "admin", "SIGNOFF-G")
    wide_avail = w.available_wide()
    pw = d.request_pair_window("new3", ["jia", "yi"], 7, 20, 7, n_cells=2)
    d.mark_present("jia", 7)
    d.mark_present("yi", 7)
    pair_fill = d.try_fulfill_pair("new3", 8)
    out = {
        "booked_state": bk["state"],
        "voided_clearance": void["voided_clearance"],
        "cancelled_reservations": void["cancelled_reservations"],
        "reservation_after_void": res_state,
        "deliver_after_void": deliver_blocked,
        "restored_reusable": restored_ok,
        "narrow_cell_empty": narrow_empty,
        "narrow_cell_reusable": narrow_ok,
        "narrow_cell_reason": narrow_why,
        "wide_available_after_narrow": wide_avail,
        "pair_window_available": pair_fill.get("available"),
        "pair_fulfilled": pair_fill["fulfilled"],
        "pair_block_reason": pair_fill.get("reason"),
    }
    s.close()
    return out


def replay_staggered_single(root: str) -> Dict[str, Any]:
    """甲 holds an accepted single at beat 2; it must go into the cabinet this
    shift and no one may move it before beat 5.  甲 also accepts a rebooking."""
    s = _base(root)
    w = s.warehouse
    d = s.intake
    # A cleared at beat 2
    w.place("A", "seed", "vol", 1, "DRILL", 0, actor="alice")
    w.clear("A", 2, "admin", "SIGNOFF-BEAT2", order_id="seed", actor="admin")
    d.schedule_shift("SHIFT-A", "alice", 2, 5)
    single = d.accept_single("new4", "jia", "A", 2, protected_until=5, ver=1,
                             receipt_no="NEW4-JIA")
    move_before_5 = None
    try:
        w.relocate("A", "D", 3, "alice")
    except WarehouseError as e:
        move_before_5 = e.code
    # after protection ends a move is ordinary (but the cell is still protected
    # through beat 5; attempt at beat 6)
    moved_after = None
    try:
        moved_after = w.relocate("A", "D", 6, "alice", note="after protection")
    except WarehouseError as e:
        moved_after = {"error": e.code}
    out = {
        "receipt_no": single["receipt_no"],
        "cell": single["cell_id"],
        "delivered_tick": 2,
        "receipt_protected_until": single["protected_until"],
        "move_before_beat5": move_before_5,
        "move_after_protection": moved_after,
    }
    s.close()
    return out


def replay_yi_pair_appointment(root: str) -> Dict[str, Any]:
    """乙 registered a paired exchange for beat 4 but leaves before beat 5.
    Wide cells run short -> the appointment is kept resumable (deferred) and
    rebooked only with 乙 present."""
    s = _base(root)
    w = s.warehouse
    d = s.intake
    # make exactly one wide cell reusable, so a pair cannot be fulfilled
    w.place("A", "seed", "vol", 1, "DRILL", 0, actor="alice")
    w.clear("A", 1, "admin", "SIGNOFF-A", order_id="seed", actor="admin")
    pw = d.request_pair_window("pnew", ["jia", "yi"], 4, 6, 1, n_cells=2)
    d.mark_present("jia", 4)
    d.mark_present("yi", 4)
    first = d.try_fulfill_pair("pnew", 4)
    # 乙 leaves before beat 5
    d.mark_absent("yi", 4, note="left before beat 5")
    present_at_6 = d.is_present("yi", 6)
    # rescheduling needs 乙 themselves present -> refused after leaving
    rebook_refused = None
    try:
        d.rebook_pair("pnew", "yi", 8, 12, 6)
    except WarehouseError as e:
        rebook_refused = e.code
    # q arrives in person and rebooks
    d.mark_present("yi", 9, note="on site to rebook")
    rebook_ok = d.rebook_pair("pnew", "yi", 9, 12, 9)
    out = {
        "pair_window_id": pw["reservation_id"],
        "first_attempt_fulfilled": first["fulfilled"],
        "first_attempt_reason": first.get("reason"),
        "first_attempt_state": first["state"],
        "yi_present_at_6_after_leaving": present_at_6,
        "rebook_while_absent": rebook_refused,
        "rebook_in_person": rebook_ok["state"],
        "resumable_not_cancelled": first["state"] == "DEFERRED",
    }
    s.close()
    return out


def replay_cabinet_after_intake(root: str) -> Dict[str, Any]:
    """By cell number, confirm the receiving batch; then one old packet that
    merely expired (never cleared) still blocks a new single; two destinations
    re-viewed by cell and receipt number."""
    s = _base(root)
    w = s.warehouse
    d = s.intake
    # reusable A, B
    for cid in ("A", "B"):
        w.place(cid, "seed-" + cid, "vol", 1, "DRILL", 0, actor="alice")
        w.clear(cid, 1, "admin", "SIGNOFF-" + cid, order_id="seed-" + cid, actor="admin")
    # old case occupies C and merely expires -- never cleared
    s.open_case("old2", "jia", "yi", retention_ticks=RETENTION, tick=0)
    ra = s.deposit("old2", "jia", b"J", 1)
    rb = s.deposit("old2", "yi", b"Y", 1)
    s.vault.set_policy("old2", EARLY, 2)
    s.delegate("old2", "jia", 2)
    s.delegate("old2", "yi", 2)
    w.place("C", "old2", "jia", ra["ver"], "REAL", 1)
    w.place("D", "old2", "yi", rb["ver"], "REAL", 1)
    old_ru = s.status("old2")["retained_until"]
    s.advance("old2", old_ru + 1)
    # old2 expired but C/D never cleared: cannot accept a new single there
    c_ok, c_why = w.reusable("C")
    # intake two cells for a real new pair (both deposit, both confirm)
    s.open_case("fresh", "jia", "yi", retention_ticks=30, tick=4)
    fa = s.deposit("fresh", "jia", b"JIA fresh", 4)
    fb = s.deposit("fresh", "yi", b"YI fresh", 4)
    s.confirm("fresh", "jia", 5)
    s.confirm("fresh", "yi", 5)
    pw = d.request_pair_window("fresh", ["jia", "yi"], 5, 20, 5, n_cells=2)
    d.mark_present("jia", 5)
    d.mark_present("yi", 5)
    ful = d.try_fulfill_pair("fresh", 5, versions={"jia": fa["ver"], "yi": fb["ver"]},
                             receipt_nos={"jia": "FRESH-JIA", "yi": "FRESH-YI"})
    # re-view two destinations by cell and receipt number
    trace_cell = s.trace(cell_id=ful["cells"][0])
    trace_rc = s.trace(receipt_no="FRESH-YI")
    out = {
        "cells_after_intake": [c["cell_id"] for c in w.cells()],
        "available_wide_after_intake": w.available_wide(),
        "fresh_pair_fulfilled": ful["fulfilled"],
        "fresh_cells": ful.get("cells"),
        "fresh_receipts": [r["receipt_no"] for r in ful.get("receipts", [])],
        "expired_old_cell_reusable": c_ok,
        "expired_old_cell_reason": c_why,
        "expired_old_disposition": {
            c["cell_id"]: c["status"] for c in w.disposition("old2", old_ru + 1)["cells"]},
        "trace_by_cell": {
            "cell": trace_cell["warehouse"]["cell"]["cell"]["cell_id"],
            "order": trace_cell.get("case", {}).get("status", {}).get("order_id"),
            "events": [e["event"] for e in trace_cell["warehouse"]["cell"]["events"]],
        },
        "trace_by_receipt": {
            "receipt_no": trace_rc["warehouse"]["receipt"]["receipt"]["receipt_no"],
            "cell": trace_rc["warehouse"]["receipt"]["receipt"]["cell_id"],
            "order": trace_rc.get("case", {}).get("status", {}).get("order_id"),
        },
    }
    s.close()
    return out


def replay_output(root: str | None = None) -> Dict[str, Any]:
    base = root or tempfile.mkdtemp(prefix="phys-")
    import os
    return {
        "1_old_expiry_not_clearance": replay_old_expiry(os.path.join(base, "old")),
        "2_clearance_stagger": replay_clearance_stagger(os.path.join(base, "clear")),
        "3_drill_moves": replay_drill_moves(os.path.join(base, "drill")),
        "4_first_intake": replay_first_intake(os.path.join(base, "intake")),
        "5_receipt_void_and_narrow": replay_receipt_void_and_narrow(
            os.path.join(base, "void")),
        "6_staggered_single": replay_staggered_single(os.path.join(base, "single")),
        "7_yi_pair_appointment": replay_yi_pair_appointment(os.path.join(base, "yi")),
        "8_cabinet_after_intake": replay_cabinet_after_intake(
            os.path.join(base, "after")),
    }


if __name__ == "__main__":
    print(json.dumps(replay_output(), indent=2, ensure_ascii=False, default=str))
