"""Physical cabinet layer ("格位 / 清柜 / 接货") on top of the logical vault.

The vault in :mod:`fair_exchange.vault` reasons about *packets and claim
rights*.  This module adds the *physical* facts a desk needs after a window
closes:

* every packet version can be placed in a numbered **cell** (柜号), and cells
  have a width -- a *wide* cell can accept a new item, a *narrow* one cannot;
* a cell only becomes reusable when it has a genuine **field clearance**
  (实地清柜) backed by the administrator's inventory sign-off
  (清柜盘点签条), *not* merely because the claim right expired;
* clearance has a **pending** (待清) stage and a **handover** (格位移交) record;
* drill packets (演练封包) may be relocated or returned, and each such move
  keeps its own operation record;
* the **receiving desk** (接货岗) manages wide-cell capacity, pair
  time-windows (成对时窗预留), single acceptance on truly empty cells, staff
  shift schedules, and issues a **receipt number** (收件号) to each party.

The key invariant: ``expired != cleared``.  An expired retention right only
means nobody may still *claim*; the packet may still be sitting in the cell.
Only a signed field clearance can return the cell to the pool.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

from .crypto import canonical_json

# cell widths
WIDE = "WIDE"
NARROW = "NARROW"

# cell states
EMPTY = "EMPTY"
OCCUPIED = "OCCUPIED"
PENDING_CLEAR = "PENDING_CLEAR"

# content kinds
REAL = "REAL"
DRILL = "DRILL"

# clearance states
CLEAR_PENDING = "PENDING"
CLEARED = "CLEARED"
CLEAR_VOID = "VOID"

# reservations / receipts
HELD = "HELD"
FULFILLED = "FULFILLED"
DEFERRED = "DEFERRED"
LAPSED = "LAPSED"
CANCELLED = "CANCELLED"

SINGLE = "SINGLE"
PAIR = "PAIR"
PAIR_WINDOW = "PAIR_WINDOW"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS cells(
    cell_id TEXT PRIMARY KEY,
    width TEXT NOT NULL,
    state TEXT NOT NULL,
    content_kind TEXT,
    order_id TEXT,
    party TEXT,
    ver INTEGER,
    protected_until INTEGER,
    touched_tick INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS cell_events(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tick INTEGER NOT NULL,
    cell_id TEXT NOT NULL,
    event TEXT NOT NULL,
    order_id TEXT,
    party TEXT,
    ver INTEGER,
    actor TEXT,
    ref TEXT,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_cell_events ON cell_events(cell_id, id);
CREATE INDEX IF NOT EXISTS idx_cell_events_order ON cell_events(order_id, id);

CREATE TABLE IF NOT EXISTS placements(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT NOT NULL,
    party TEXT,
    ver INTEGER,
    cell_id TEXT NOT NULL,
    placed_tick INTEGER NOT NULL,
    ended_tick INTEGER,
    end_kind TEXT,
    kind TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_placements_order ON placements(order_id, id);
CREATE INDEX IF NOT EXISTS idx_placements_cell ON placements(cell_id, id);

CREATE TABLE IF NOT EXISTS clearances(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cell_id TEXT NOT NULL,
    order_id TEXT,
    tick INTEGER NOT NULL,
    state TEXT NOT NULL,
    signoff_by TEXT,
    signoff_ref TEXT,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_clearances ON clearances(cell_id, id);

CREATE TABLE IF NOT EXISTS reservations(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    tick_start INTEGER NOT NULL,
    tick_end INTEGER,
    state TEXT NOT NULL,
    cells TEXT,
    parties TEXT,
    created_tick INTEGER NOT NULL,
    detail TEXT
);

CREATE TABLE IF NOT EXISTS receipts(
    receipt_no TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    party TEXT NOT NULL,
    cell_id TEXT,
    issued_tick INTEGER NOT NULL,
    kind TEXT NOT NULL,
    state TEXT NOT NULL,
    protected_until INTEGER,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_receipts_cell ON receipts(cell_id);
CREATE INDEX IF NOT EXISTS idx_receipts_order ON receipts(order_id);

CREATE TABLE IF NOT EXISTS shifts(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    shift_id TEXT NOT NULL,
    staff TEXT NOT NULL,
    tick_start INTEGER NOT NULL,
    tick_end INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS presence(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    party TEXT NOT NULL,
    event TEXT NOT NULL,
    tick INTEGER NOT NULL,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_presence ON presence(party, tick);
"""


class WarehouseError(Exception):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code

    def __repr__(self) -> str:
        return f"WarehouseError({self.code!r}, {str(self)!r})"


class Warehouse:
    """Physical cells, clearances, moves and handovers.

    Shares the vault's SQLite connection so a deposit and a placement can be
    reasoned about in one place.  All logical time is caller-supplied ticks.
    """

    def __init__(self, vault):
        self.vault = vault
        self.conn: sqlite3.Connection = vault.conn
        self.conn.executescript(_SCHEMA)

    @property
    def _tx(self):
        return self.vault._tx

    # -- helpers -------------------------------------------------------------

    def _event(self, tick: int, cell_id: str, event: str,
               order_id: Optional[str] = None, party: Optional[str] = None,
               ver: Optional[int] = None, actor: Optional[str] = None,
               ref: Optional[str] = None, detail: Any = None) -> None:
        self.conn.execute(
            "INSERT INTO cell_events(tick,cell_id,event,order_id,party,ver,actor,ref,detail) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (tick, cell_id, event, order_id, party, ver, actor, ref,
             canonical_json(detail) if detail is not None else None),
        )

    def _raw_cell(self, cell_id: str) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM cells WHERE cell_id=?", (cell_id,)).fetchone()
        if row is None:
            raise WarehouseError("NO_CELL", f"unknown cell {cell_id}")
        return row

    def _placement_open(self, order_id: str, party: Optional[str], ver: Optional[int],
                        cell_id: str, tick: int, kind: str) -> int:
        cur = self.conn.execute(
            "INSERT INTO placements(order_id,party,ver,cell_id,placed_tick,kind) "
            "VALUES(?,?,?,?,?,?)",
            (order_id, party, ver, cell_id, tick, kind),
        )
        return cur.lastrowid

    def _placements_close(self, cell_id: str, tick: int, end_kind: str) -> None:
        self.conn.execute(
            "UPDATE placements SET ended_tick=?, end_kind=? "
            "WHERE cell_id=? AND ended_tick IS NULL", (tick, end_kind, cell_id),
        )

    def placements(self, order_id: str) -> List[Dict[str, Any]]:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM placements WHERE order_id=? ORDER BY id", (order_id,)
        ).fetchall()]

    def cell(self, cell_id: str) -> Dict[str, Any]:
        return dict(self._raw_cell(cell_id))

    def cells(self) -> List[Dict[str, Any]]:
        return [dict(r) for r in
                self.conn.execute("SELECT * FROM cells ORDER BY cell_id").fetchall()]

    def _valid_clearance(self, cell_id: str) -> Optional[sqlite3.Row]:
        """Latest non-voided field clearance for a cell."""
        return self.conn.execute(
            "SELECT * FROM clearances WHERE cell_id=? AND state=? ORDER BY id DESC LIMIT 1",
            (cell_id, CLEARED),
        ).fetchone()

    def reusable(self, cell_id: str) -> Tuple[bool, Optional[str]]:
        """A cell may accept a new item only if it is empty, wide, and backed by
        a live field clearance -- not merely expired."""
        c = self._raw_cell(cell_id)
        if c["width"] != WIDE:
            return False, "NARROW_CELL"
        if c["state"] != EMPTY:
            return False, "NOT_EMPTY"
        if self._valid_clearance(cell_id) is None:
            return False, "NO_FIELD_CLEARANCE"
        return True, None

    def _require_reusable(self, cell_ids: List[str]) -> None:
        for cid in cell_ids:
            ok, why = self.reusable(cid)
            if not ok:
                raise WarehouseError(why, f"cell {cid} cannot accept a new item ({why})")

    def _held_single_cells(self) -> List[str]:
        held: List[str] = []
        for r in self.conn.execute(
                "SELECT cells FROM reservations WHERE kind=? AND state=?",
                (SINGLE, HELD)).fetchall():
            held.extend(json.loads(r["cells"] or "[]"))
        return held

    def available_wide(self) -> List[str]:
        """Genuinely reusable wide cells, excluding any merely booked (HELD)
        single reservation -- a booking already claims its cell."""
        held = set(self._held_single_cells())
        out = []
        for c in self.cells():
            if c["cell_id"] in held:
                continue
            if c["width"] == WIDE and c["state"] == EMPTY \
                    and self._valid_clearance(c["cell_id"]) is not None:
                out.append(c["cell_id"])
        return out

    # -- cell registration ---------------------------------------------------

    def add_cell(self, cell_id: str, width: str = WIDE, tick: int = 0) -> Dict[str, Any]:
        if width not in (WIDE, NARROW):
            raise WarehouseError("BAD_WIDTH", width)
        with self._tx():
            if self.conn.execute("SELECT 1 FROM cells WHERE cell_id=?", (cell_id,)).fetchone():
                raise WarehouseError("CELL_EXISTS", cell_id)
            self.conn.execute(
                "INSERT INTO cells(cell_id,width,state,touched_tick) VALUES(?,?,?,?)",
                (cell_id, width, EMPTY, tick),
            )
            self._event(tick, cell_id, "ADDED", detail={"width": width})
            return self.cell(cell_id)

    def set_width(self, cell_id: str, width: str, tick: int) -> Dict[str, Any]:
        """Reconfigure a cell's width (used to model a cell that can no longer
        take new items).  Emptiness is unaffected -- only the width is."""
        if width not in (WIDE, NARROW):
            raise WarehouseError("BAD_WIDTH", width)
        with self._tx():
            c = self._raw_cell(cell_id)
            self.conn.execute("UPDATE cells SET width=?, touched_tick=? WHERE cell_id=?",
                              (width, tick, cell_id))
            self._event(tick, cell_id, "WIDTH_CHANGED",
                        detail={"from": c["width"], "to": width})
            return self.cell(cell_id)

    # -- placing / clearing / moving ----------------------------------------

    def place(self, cell_id: str, order_id: str, party: str, ver: Optional[int],
              kind: str, tick: int, protected_until: Optional[int] = None,
              actor: Optional[str] = None) -> Dict[str, Any]:
        """Administratively seed content into a cell (old items, drill packets).

        Unlike :meth:`accept_single`, this does not demand a prior field
        clearance -- it is how an already-present original first enters the
        cabinet."""
        if kind not in (REAL, DRILL):
            raise WarehouseError("BAD_KIND", kind)
        with self._tx():
            c = self._raw_cell(cell_id)
            if c["state"] != EMPTY:
                raise WarehouseError("CELL_OCCUPIED", f"cell {cell_id} is not empty")
            self.conn.execute(
                "UPDATE cells SET state=?, content_kind=?, order_id=?, party=?, ver=?, "
                "protected_until=?, touched_tick=? WHERE cell_id=?",
                (OCCUPIED, kind, order_id, party, ver, protected_until, tick, cell_id),
            )
            self._placement_open(order_id, party, ver, cell_id, tick, kind)
            self._event(tick, cell_id, "PLACED", order_id, party, ver, actor,
                        detail={"kind": kind, "protected_until": protected_until})
            return self.cell(cell_id)

    def mark_pending_clear(self, cell_id: str, tick: int,
                           actor: Optional[str] = None,
                           order_id: Optional[str] = None) -> Dict[str, Any]:
        """Advance to 待清: a return is requested but not yet signed off."""
        with self._tx():
            c = self._raw_cell(cell_id)
            if c["state"] not in (OCCUPIED, PENDING_CLEAR):
                raise WarehouseError("NOT_OCCUPIED", f"cell {cell_id} holds nothing")
            self.conn.execute(
                "UPDATE cells SET state=?, touched_tick=? WHERE cell_id=?",
                (PENDING_CLEAR, tick, cell_id),
            )
            self.conn.execute(
                "INSERT INTO clearances(cell_id,order_id,tick,state,detail) VALUES(?,?,?,?,?)",
                (cell_id, order_id or c["order_id"], tick, CLEAR_PENDING,
                 canonical_json({"actor": actor}).decode()),
            )
            self._event(tick, cell_id, "PENDING_CLEAR", order_id or c["order_id"],
                        c["party"], c["ver"], actor,
                        detail={"kind": c["content_kind"]})
            return self.cell(cell_id)

    def clear(self, cell_id: str, tick: int, signoff_by: str, signoff_ref: str,
              order_id: Optional[str] = None, actor: Optional[str] = None,
              detail: Any = None) -> Dict[str, Any]:
        """真实清柜: the administrator certifies the cell is empty under an
        inventory sign-off (清柜盘点签条).  This is what returns a cell to the
        pool; expiry alone does not."""
        if not signoff_by or not signoff_ref:
            raise WarehouseError("NO_SIGNOFF",
                                 "a real clearance needs an inventory sign-off")
        with self._tx():
            self._clear_in_tx(cell_id, tick, signoff_by, signoff_ref, order_id,
                              actor, detail)
            return self.cell(cell_id)

    def _clear_in_tx(self, cell_id: str, tick: int, signoff_by: str, signoff_ref: str,
                     order_id: Optional[str] = None, actor: Optional[str] = None,
                     detail: Any = None) -> sqlite3.Row:
        c = self._raw_cell(cell_id)
        if c["protected_until"] is not None and tick < c["protected_until"]:
            raise WarehouseError("CELL_PROTECTED",
                                 "nobody may move this item before its protection ends")
        oid = order_id or c["order_id"]
        self.conn.execute(
            "UPDATE cells SET state=?, content_kind=NULL, order_id=NULL, party=NULL, "
            "ver=NULL, protected_until=NULL, touched_tick=? WHERE cell_id=?",
            (EMPTY, tick, cell_id),
        )
        self.conn.execute(
            "INSERT INTO clearances(cell_id,order_id,tick,state,signoff_by,signoff_ref,detail) "
            "VALUES(?,?,?,?,?,?,?)",
            (cell_id, oid, tick, CLEARED, signoff_by, signoff_ref,
             canonical_json(detail).decode() if detail is not None else None),
        )
        self._placements_close(cell_id, tick, "CLEARED")
        self._event(tick, cell_id, "CLEARED", oid, c["party"], c["ver"], actor,
                    ref=signoff_ref,
                    detail={"signoff_by": signoff_by, "kind": c["content_kind"]})
        return c

    def handover(self, cell_id: str, tick: int, from_actor: str, to_actor: str,
                 note: Optional[str] = None) -> Dict[str, Any]:
        """格位移交: record that responsibility for a cell passed between desk
        staff."""
        with self._tx():
            self._raw_cell(cell_id)
            self._event(tick, cell_id, "HANDOVER", actor=from_actor, ref=to_actor,
                        detail={"from": from_actor, "to": to_actor, "note": note})
            return {"cell_id": cell_id, "tick": tick,
                    "from": from_actor, "to": to_actor, "note": note}

    def invalidate_clearance(self, cell_id: str, tick: int, reason: str,
                             actor: Optional[str] = None) -> Dict[str, Any]:
        """Void the cell's field-clearance receipt (as if the signed paper was
        changed).  The cell may still be physically empty, but it can no longer
        accept a new item, and any merely-booked reservation loses it."""
        with self._tx():
            row = self._valid_clearance(cell_id)
            if row is None:
                raise WarehouseError("NO_CLEARANCE", f"cell {cell_id} has no live clearance")
            self.conn.execute("UPDATE clearances SET state=? WHERE id=?",
                              (CLEAR_VOID, row["id"]))
            self.conn.execute("UPDATE cells SET touched_tick=? WHERE cell_id=?",
                              (tick, cell_id))
            self._event(tick, cell_id, "CLEARANCE_VOIDED", row["order_id"], actor=actor,
                        detail={"reason": reason, "clearance_id": row["id"]})
            # any reservation that was only *held* over this cell loses it
            cancelled = []
            for r in self.conn.execute(
                    "SELECT * FROM reservations WHERE kind=? AND state=?",
                    (SINGLE, HELD)).fetchall():
                cells = json.loads(r["cells"] or "[]")
                if cell_id in cells:
                    self.conn.execute("UPDATE reservations SET state=? WHERE id=?",
                                      (CANCELLED, r["id"]))
                    cancelled.append(r["id"])
            for rc in self.conn.execute(
                    "SELECT * FROM receipts WHERE cell_id=? AND state=?",
                    (cell_id, HELD)).fetchall():
                self.conn.execute("UPDATE receipts SET state=? WHERE receipt_no=?",
                                  (CANCELLED, rc["receipt_no"]))
            return {"cell_id": cell_id, "voided_clearance": row["id"],
                    "cancelled_reservations": cancelled}

    def restore_clearance(self, cell_id: str, tick: int, signoff_by: str,
                          signoff_ref: str) -> Dict[str, Any]:
        """Restore the field-clearance receipt (as if it was re-issued).  The
        cell can accept new items again; its width is unchanged."""
        with self._tx():
            self._raw_cell(cell_id)
            self.conn.execute(
                "INSERT INTO clearances(cell_id,order_id,tick,state,signoff_by,signoff_ref) "
                "VALUES(?,?,?,?,?,?)",
                (cell_id, None, tick, CLEARED, signoff_by, signoff_ref),
            )
            self._event(tick, cell_id, "CLEARANCE_RESTORED", actor=signoff_by,
                        ref=signoff_ref)
            return self.cell(cell_id)

    def relocate(self, from_cell: str, to_cell: str, tick: int, actor: str,
                 note: Optional[str] = None) -> Dict[str, Any]:
        """移存 a packet to another cell; a drill packet keeps its own operation
        record."""
        with self._tx():
            src = self._raw_cell(from_cell)
            if src["state"] != OCCUPIED:
                raise WarehouseError("NOT_OCCUPIED", f"cell {from_cell} holds nothing")
            if src["protected_until"] is not None and tick < src["protected_until"]:
                raise WarehouseError("CELL_PROTECTED",
                                     "nobody may move this item before its protection ends")
            dst = self._raw_cell(to_cell)
            if dst["state"] != EMPTY:
                raise WarehouseError("CELL_OCCUPIED", f"cell {to_cell} is not empty")
            if src["content_kind"] == REAL and dst["width"] != WIDE:
                raise WarehouseError("NARROW_CELL", "a real packet needs a wide cell")
            self.conn.execute(
                "UPDATE cells SET state=?, content_kind=NULL, order_id=NULL, party=NULL, "
                "ver=NULL, protected_until=NULL, touched_tick=? WHERE cell_id=?",
                (EMPTY, tick, from_cell),
            )
            self.conn.execute(
                "UPDATE cells SET state=?, content_kind=?, order_id=?, party=?, ver=?, "
                "protected_until=?, touched_tick=? WHERE cell_id=?",
                (OCCUPIED, src["content_kind"], src["order_id"], src["party"], src["ver"],
                 src["protected_until"], tick, to_cell),
            )
            self._placements_close(from_cell, tick, "RELOCATED")
            if src["order_id"]:
                self._placement_open(src["order_id"], src["party"], src["ver"], to_cell,
                                     tick, src["content_kind"])
            self._event(tick, from_cell, "RELOCATED_OUT", src["order_id"], src["party"],
                        src["ver"], actor, ref=to_cell,
                        detail={"kind": src["content_kind"], "note": note})
            self._event(tick, to_cell, "RELOCATED_IN", src["order_id"], src["party"],
                        src["ver"], actor, ref=from_cell,
                        detail={"kind": src["content_kind"], "note": note})
            return {"from": from_cell, "to": to_cell, "tick": tick,
                    "order_id": src["order_id"], "kind": src["content_kind"]}

    def return_packet(self, cell_id: str, tick: int, actor: str,
                      note: Optional[str] = None) -> Dict[str, Any]:
        """退回 a packet to its owner; leaves its own operation record."""
        with self._tx():
            c = self._raw_cell(cell_id)
            if c["state"] != OCCUPIED:
                raise WarehouseError("NOT_OCCUPIED", f"cell {cell_id} holds nothing")
            if c["protected_until"] is not None and tick < c["protected_until"]:
                raise WarehouseError("CELL_PROTECTED",
                                     "nobody may move this item before its protection ends")
            self.conn.execute(
                "UPDATE cells SET state=?, content_kind=NULL, order_id=NULL, party=NULL, "
                "ver=NULL, protected_until=NULL, touched_tick=? WHERE cell_id=?",
                (EMPTY, tick, cell_id),
            )
            self._placements_close(cell_id, tick, "RETURNED")
            self._event(tick, cell_id, "RETURNED", c["order_id"], c["party"], c["ver"],
                        actor, detail={"kind": c["content_kind"], "note": note})
            return {"cell_id": cell_id, "tick": tick,
                    "order_id": c["order_id"], "kind": c["content_kind"]}

    # -- disposition / audit -------------------------------------------------

    def _order_cells(self, order_id: str) -> List[str]:
        """The real cells a case's packets have actually occupied.  Sourced from
        the placement log (never the '-' desk-event sentinel)."""
        rows = self.conn.execute(
            "SELECT DISTINCT cell_id FROM placements WHERE order_id=? ORDER BY 1",
            (order_id,),
        ).fetchall()
        return [r["cell_id"] for r in rows]

    def _order_clearances(self, cell_id: str, order_id: str) -> List[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM clearances WHERE cell_id=? AND order_id=? AND state=? "
            "ORDER BY id", (cell_id, order_id, CLEARED),
        ).fetchall()

    def disposition(self, order_id: str, tick: int,
                    admin_signoff: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        """Administrator's reconciliation for one case: which cells truly came
        back empty, and which merely hold an item whose claim right expired.

        ``admin_signoff`` ({'by','ref'}) optionally appends an inventory
        sign-off to the reconciliation report itself (not the cells)."""
        order = self.vault._order(order_id)  # raises NO_ORDER if unknown
        retained_until = order["retained_until"]
        right_live = order["state"] == "EFFECTIVE" and (
            retained_until is None or tick <= retained_until)
        cells = []
        returned: List[str] = []
        currently_reusable: List[str] = []
        for cid in self._order_cells(order_id):
            c = self.cell(cid)
            returned_rows = self._order_clearances(cid, order_id)
            did_return = bool(returned_rows)
            clr = self._valid_clearance(cid)
            now_reusable = c["state"] == EMPTY and clr is not None
            if did_return:
                returned.append(cid)
                status = "EMPTY_CLEARED"
            elif c["state"] in (OCCUPIED, PENDING_CLEAR) and c["order_id"] == order_id:
                status = "RETAINED" if right_live else "STALE_OCCUPIED"
            else:
                status = "INDETERMINATE"
            if now_reusable:
                currently_reusable.append(cid)
            cells.append({
                "cell_id": cid, "status": status,
                "returned_empty": did_return,
                "currently_reusable": now_reusable,
                "state": c["state"], "width": c["width"],
                "party": c["party"], "ver": c["ver"],
                "clearance_ref": (returned_rows[-1]["signoff_ref"]
                                  if returned_rows else (clr["signoff_ref"] if clr else None)),
                "reason": (None if did_return else
                           ("claim right expired, not yet handed over" if not right_live
                            and c["order_id"] == order_id else
                            "retention still running" if right_live
                            and c["order_id"] == order_id else "cell reassigned")),
            })
        report = {
            "order_id": order_id, "state": order["state"],
            "retained_until": retained_until, "right_live": right_live,
            "tick": tick, "cells": cells,
            "returned_empty_cells": returned,
            "reusable_cells": currently_reusable,
            # administrator may claim the cabinet is clear only when every cell
            # that belonged to this case has genuinely come back empty.
            "may_say_cabinet_empty": bool(cells) and len(returned) == len(cells),
        }
        if admin_signoff:
            report["admin_signoff"] = admin_signoff
        return report

    def reconcile(self, order_id: str, tick: int, signoff_by: str,
                  signoff_ref: str) -> Dict[str, Any]:
        """Admin reconciliation: apply a physical clearance to every cell of the
        case that is still held, then report what truly returned vs. merely
        expired.  Old contract / opens remain queryable separately."""
        with self._tx():
            for cid in self._order_cells(order_id):
                c = self._raw_cell(cid)
                if c["state"] in (OCCUPIED, PENDING_CLEAR) and c["order_id"] == order_id:
                    self._clear_in_tx(cid, tick, signoff_by, signoff_ref,
                                      order_id=order_id, actor=signoff_by)
            return self.disposition(order_id, tick,
                                    admin_signoff={"by": signoff_by, "ref": signoff_ref})

    def can_accept_new(self, cell_id: str) -> Tuple[bool, Optional[str]]:
        """Whether a cell may open to a new single/pair (empty + wide + signed
        clearance)."""
        return self.reusable(cell_id)

    def cell_history(self, cell_id: str) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM cell_events WHERE cell_id=? ORDER BY id", (cell_id,)
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            if d["detail"] is not None:
                d["detail"] = json.loads(d["detail"])
            out.append(d)
        return out

    def clearances(self, cell_id: str) -> List[Dict[str, Any]]:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM clearances WHERE cell_id=? ORDER BY id", (cell_id,)).fetchall()]

    def trace_cell(self, cell_id: str) -> Dict[str, Any]:
        return {"cell": self.cell(cell_id),
                "clearances": self.clearances(cell_id),
                "events": self.cell_history(cell_id)}


class IntakeDesk:
    """Receiving desk (接货岗): capacity, pair windows, single acceptance,
    receipts and staff shifts.  One acceptance system serves an uncontested
    case and the day's visitors alike."""

    def __init__(self, warehouse: Warehouse):
        self.wh = warehouse
        self.vault = warehouse.vault
        self.conn = warehouse.conn

    # -- shift scheduling ----------------------------------------------------

    def schedule_shift(self, shift_id: str, staff: str,
                       tick_start: int, tick_end: int) -> Dict[str, Any]:
        if tick_end < tick_start:
            raise WarehouseError("BAD_SHIFT", "shift end precedes start")
        with self.wh._tx():
            self.conn.execute(
                "INSERT INTO shifts(shift_id,staff,tick_start,tick_end) VALUES(?,?,?,?)",
                (shift_id, staff, tick_start, tick_end),
            )
            self.wh._event(tick_start, "-", "SHIFT_SCHEDULED", actor=staff,
                           ref=shift_id,
                           detail={"start": tick_start, "end": tick_end})
            return {"shift_id": shift_id, "staff": staff,
                    "start": tick_start, "end": tick_end}

    def shifts(self) -> List[Dict[str, Any]]:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM shifts ORDER BY tick_start").fetchall()]

    def shift_at(self, tick: int) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM shifts WHERE tick_start<=? AND tick_end>? "
            "ORDER BY tick_start DESC LIMIT 1", (tick, tick)).fetchone()
        return dict(row) if row else None

    # -- presence ------------------------------------------------------------

    def mark_present(self, party: str, tick: int, note: Optional[str] = None) -> Dict[str, Any]:
        with self.wh._tx():
            self.conn.execute(
                "INSERT INTO presence(party,event,tick,detail) VALUES(?,?,?,?)",
                (party, "ARRIVED", tick,
                 canonical_json({"note": note}).decode() if note else None),
            )
            return {"party": party, "event": "ARRIVED", "tick": tick}

    def mark_absent(self, party: str, tick: int, note: Optional[str] = None) -> Dict[str, Any]:
        with self.wh._tx():
            self.conn.execute(
                "INSERT INTO presence(party,event,tick,detail) VALUES(?,?,?,?)",
                (party, "LEFT", tick,
                 canonical_json({"note": note}).decode() if note else None),
            )
            return {"party": party, "event": "LEFT", "tick": tick}

    def is_present(self, party: str, tick: int) -> bool:
        """Present if the most recent presence event at/before ``tick`` is an
        arrival (and no later departure)."""
        row = self.conn.execute(
            "SELECT event FROM presence WHERE party=? AND tick<=? ORDER BY tick DESC, id DESC "
            "LIMIT 1", (party, tick)).fetchone()
        return bool(row and row["event"] == "ARRIVED")

    def presence_history(self, party: str) -> List[Dict[str, Any]]:
        out = []
        for r in self.conn.execute("SELECT * FROM presence WHERE party=? ORDER BY id",
                                   (party,)).fetchall():
            d = dict(r)
            if d["detail"]:
                d["detail"] = json.loads(d["detail"])
            out.append(d)
        return out

    # -- reservations / receipts --------------------------------------------

    def _next_receipt_no(self, order_id: str, party: str) -> str:
        n = self.conn.execute(
            "SELECT COUNT(*) AS c FROM receipts WHERE order_id=? AND party=?",
            (order_id, party)).fetchone()["c"]
        return f"{order_id}-{party}-R{n + 1}"

    def book_single(self, order_id: str, party: str, cell_id: str, tick: int,
                    protected_until: Optional[int] = None) -> Dict[str, Any]:
        """Reserve one genuinely empty wide cell for a single item.  Validation
        happens now, and again at delivery -- so voiding the field receipt
        makes a merely-booked cell unusable."""
        with self.wh._tx():
            self.wh._require_reusable([cell_id])
            cur = self.conn.execute(
                "INSERT INTO reservations(order_id,kind,tick_start,tick_end,state,cells,"
                "parties,created_tick,detail) VALUES(?,?,?,?,?,?,?,?,?)",
                (order_id, SINGLE, tick, tick, HELD, canonical_json([cell_id]).decode(),
                 canonical_json([party]).decode(), tick,
                 canonical_json({"protected_until": protected_until}).decode()),
            )
            rid = cur.lastrowid
            self.wh._event(tick, cell_id, "BOOKED", order_id, party, None,
                           detail={"reservation": rid})
            return {"reservation_id": rid, "kind": SINGLE, "state": HELD,
                    "cell_id": cell_id, "order_id": order_id, "party": party}

    def deliver_single(self, reservation_id: int, tick: int,
                       ver: Optional[int] = None,
                       receipt_no: Optional[str] = None) -> Dict[str, Any]:
        """Deliver a booked single into its reserved cell and issue a receipt
        number.  Re-validates the field clearance at delivery time."""
        with self.wh._tx():
            r = self.conn.execute("SELECT * FROM reservations WHERE id=?",
                                  (reservation_id,)).fetchone()
            if r is None:
                raise WarehouseError("NO_RESERVATION", str(reservation_id))
            if r["state"] != HELD:
                raise WarehouseError("RESERVATION_NOT_HELD", r["state"])
            cells = json.loads(r["cells"])
            self.wh._require_reusable(cells)
            cell_id = cells[0]
            party = json.loads(r["parties"])[0]
            prot = (json.loads(r["detail"]) if r["detail"] else {}).get("protected_until")
            rno = receipt_no or self._next_receipt_no(r["order_id"], party)
            self.conn.execute(
                "UPDATE cells SET state=?, content_kind=?, order_id=?, party=?, ver=?, "
                "protected_until=?, touched_tick=? WHERE cell_id=?",
                (OCCUPIED, REAL, r["order_id"], party, ver, prot, tick, cell_id),
            )
            self.wh._placement_open(r["order_id"], party, ver, cell_id, tick, REAL)
            self.conn.execute(
                "INSERT INTO receipts(receipt_no,order_id,party,cell_id,issued_tick,kind,"
                "state,protected_until) VALUES(?,?,?,?,?,?,?,?)",
                (rno, r["order_id"], party, cell_id, tick, SINGLE, FULFILLED, prot),
            )
            self.conn.execute("UPDATE reservations SET state=? WHERE id=?",
                              (FULFILLED, reservation_id))
            self.wh._event(tick, cell_id, "DELIVERED", r["order_id"], party, ver,
                           ref=rno, detail={"reservation": reservation_id})
            return {"receipt_no": rno, "order_id": r["order_id"], "party": party,
                    "cell_id": cell_id, "kind": SINGLE, "state": FULFILLED,
                    "protected_until": prot}

    def accept_single(self, order_id: str, party: str, cell_id: str, tick: int,
                      protected_until: Optional[int] = None,
                      ver: Optional[int] = None,
                      receipt_no: Optional[str] = None) -> Dict[str, Any]:
        """Convenience: book and deliver in one step (the first real transaction)."""
        r = self.book_single(order_id, party, cell_id, tick, protected_until)
        return self.deliver_single(r["reservation_id"], tick, ver, receipt_no)

    def request_pair_window(self, order_id: str, parties: List[str],
                            tick_start: int, tick_end: int, tick: int,
                            n_cells: int = 2) -> Dict[str, Any]:
        """成对时窗预留: reserve a time window for both parties, not specific
        cells.  Cells are allocated when the pair actually shows up."""
        with self.wh._tx():
            cur = self.conn.execute(
                "INSERT INTO reservations(order_id,kind,tick_start,tick_end,state,"
                "cells,parties,created_tick,detail) VALUES(?,?,?,?,?,?,?,?,?)",
                (order_id, PAIR_WINDOW, tick_start, tick_end, HELD, None,
                 canonical_json(parties).decode(), tick,
                 canonical_json({"n_cells": n_cells}).decode()),
            )
            rid = cur.lastrowid
            return {"reservation_id": rid, "kind": PAIR_WINDOW, "state": HELD,
                    "order_id": order_id, "parties": parties,
                    "tick_start": tick_start, "tick_end": tick_end,
                    "n_cells": n_cells}

    def _pair_reservation(self, order_id: str) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM reservations WHERE order_id=? AND kind=? AND state=? "
            "ORDER BY id DESC LIMIT 1", (order_id, PAIR_WINDOW, HELD)).fetchone()

    def try_fulfill_pair(self, order_id: str, tick: int,
                         versions: Optional[Dict[str, Optional[int]]] = None,
                         receipt_nos: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        """At the pair's arrival tick, allocate two genuinely-empty wide cells.

        If fewer than two are available, the appointment is *deferred* (kept
        resumable) rather than silently dropped."""
        with self.wh._tx():
            r = self._pair_reservation(order_id)
            if r is None:
                raise WarehouseError("NO_PAIR_WINDOW", order_id)
            if not (r["tick_start"] <= tick <= r["tick_end"]):
                self.conn.execute("UPDATE reservations SET state=? WHERE id=?",
                                  (LAPSED, r["id"]))
                return {"fulfilled": False, "reason": "OUTSIDE_WINDOW",
                        "reservation_id": r["id"], "state": LAPSED}
            parties = json.loads(r["parties"])
            need = (json.loads(r["detail"]) if r["detail"] else {}).get("n_cells", 2)
            missing = [p for p in parties if not self.is_present(p, tick)]
            if missing:
                raise WarehouseError("PARTY_NOT_PRESENT",
                                     "a pair contract needs both parties at the "
                                     f"cabinet; missing {missing}")
            avail = self.wh.available_wide()
            if len(avail) < need:
                self.conn.execute("UPDATE reservations SET state=? WHERE id=?",
                                  (DEFERRED, r["id"]))
                self.wh._event(tick, "-", "PAIR_DEFERRED", order_id,
                               detail={"available": avail, "needed": need,
                                       "reservation": r["id"]})
                return {"fulfilled": False, "reason": "INSUFFICIENT_WIDE_CELLS",
                        "reservation_id": r["id"], "state": DEFERRED,
                        "available": avail, "needed": need,
                        "parties": parties}
            chosen = avail[:need]
            versions = versions or {}
            receipt_nos = receipt_nos or {}
            issued = []
            for cell_id, party in zip(chosen, parties):
                ver = versions.get(party)
                rno = receipt_nos.get(party) or self._next_receipt_no(order_id, party)
                self.conn.execute(
                    "UPDATE cells SET state=?, content_kind=?, order_id=?, party=?, ver=?, "
                    "protected_until=NULL, touched_tick=? WHERE cell_id=?",
                    (OCCUPIED, REAL, order_id, party, ver, tick, cell_id),
                )
                self.wh._placement_open(order_id, party, ver, cell_id, tick, REAL)
                self.conn.execute(
                    "INSERT INTO receipts(receipt_no,order_id,party,cell_id,issued_tick,kind,"
                    "state,protected_until) VALUES(?,?,?,?,?,?,?,?)",
                    (rno, order_id, party, cell_id, tick, PAIR, FULFILLED, None),
                )
                self.wh._event(tick, cell_id, "DELIVERED", order_id, party, ver,
                               ref=rno, detail={"reservation": r["id"], "kind": PAIR})
                issued.append({"receipt_no": rno, "party": party, "cell_id": cell_id})
            self.conn.execute("UPDATE reservations SET state=? WHERE id=?",
                              (FULFILLED, r["id"]))
            self.wh._event(tick, "-", "PAIR_FULFILLED", order_id,
                           detail={"cells": chosen, "receipts": [i["receipt_no"] for i in issued]})
            return {"fulfilled": True, "reservation_id": r["id"], "state": FULFILLED,
                    "cells": chosen, "receipts": issued, "parties": parties}

    def rebook_pair(self, order_id: str, party: str, tick_start: int,
                    tick_end: int, tick: int) -> Dict[str, Any]:
        """Resume a deferred appointment -- only with the absent party themselves
        physically at the desk (乙 must re-agree; the desk cannot reschedule
        on 乙's behalf)."""
        with self.wh._tx():
            if not self.is_present(party, tick):
                raise WarehouseError("PARTY_NOT_PRESENT",
                                     "a deferred appointment can only be rebooked "
                                     "with the party themselves")
            r = self._pair_reservation(order_id)
            if r is None:
                # recover the most recent deferred one
                r = self.conn.execute(
                    "SELECT * FROM reservations WHERE order_id=? AND kind=? AND state=? "
                    "ORDER BY id DESC LIMIT 1", (order_id, PAIR_WINDOW, DEFERRED)).fetchone()
            if r is None:
                raise WarehouseError("NO_RESERVATION", order_id)
            parties = json.loads(r["parties"])
            if party not in parties:
                raise WarehouseError("NOT_A_PARTY", f"{party} is not on this pair")
            if tick_start < tick:
                raise WarehouseError("BAD_WINDOW", "cannot rebook into the past")
            self.conn.execute(
                "UPDATE reservations SET state=?, tick_start=?, tick_end=? WHERE id=?",
                (HELD, tick_start, tick_end, r["id"]),
            )
            self.wh._event(tick, "-", "PAIR_REBOOKED", order_id, party,
                           detail={"reservation": r["id"], "start": tick_start,
                                   "end": tick_end})
            return {"reservation_id": r["id"], "state": HELD,
                    "tick_start": tick_start, "tick_end": tick_end, "rebooked_by": party}

    # -- reporting -----------------------------------------------------------

    def receipt(self, receipt_no: str) -> Dict[str, Any]:
        row = self.conn.execute("SELECT * FROM receipts WHERE receipt_no=?",
                                (receipt_no,)).fetchone()
        if row is None:
            raise WarehouseError("NO_RECEIPT", receipt_no)
        return dict(row)

    def receipts(self) -> List[Dict[str, Any]]:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM receipts ORDER BY issued_tick, receipt_no").fetchall()]

    def reservations(self) -> List[Dict[str, Any]]:
        out = []
        for r in self.conn.execute("SELECT * FROM reservations ORDER BY id").fetchall():
            d = dict(r)
            d["cells"] = json.loads(d["cells"]) if d["cells"] else []
            d["parties"] = json.loads(d["parties"]) if d["parties"] else []
            if d["detail"]:
                d["detail"] = json.loads(d["detail"])
            out.append(d)
        return out

    def summary(self, tick: int) -> Dict[str, Any]:
        """What was actually received, who can still deliver a pair under the
        original appointment, and what is blocked by old cases / deferred."""
        received = []
        for rc in self.receipts():
            if rc["state"] == FULFILLED and rc["issued_tick"] <= tick:
                received.append(rc)
        pending = []
        delayed = []
        for r in self.reservations():
            if r["kind"] != PAIR_WINDOW:
                if r["state"] in (DEFERRED, LAPSED):
                    delayed.append(r)
                continue
            avail = self.wh.available_wide()
            need = r["detail"].get("n_cells", 2) if r["detail"] else 2
            entry = {"reservation_id": r["id"], "order_id": r["order_id"],
                     "parties": r["parties"], "state": r["state"],
                     "needed": need, "available_wide": avail,
                     "can_deliver_pair": r["state"] == HELD and len(avail) >= need}
            pending.append(entry)
            if r["state"] in (DEFERRED, LAPSED):
                delayed.append(entry)
        blocked = []
        for c in self.wh.cells():
            if c["state"] in (OCCUPIED, PENDING_CLEAR) and c["order_id"]:
                order = None
                try:
                    order = self.vault._order(c["order_id"])
                except Exception:
                    pass
                blocked.append({
                    "cell_id": c["cell_id"], "order_id": c["order_id"],
                    "state": c["state"], "party": c["party"], "ver": c["ver"],
                    "order_state": order["state"] if order else None,
                    "reason": "old case still occupies the cell"
                    if order and order["state"] in ("EXPIRED", "EFFECTIVE")
                    else "cell holds a packet",
                })
        return {
            "as_of_tick": tick,
            "shift": self.shift_at(tick),
            "received": [{"receipt_no": r["receipt_no"], "order_id": r["order_id"],
                          "party": r["party"], "cell_id": r["cell_id"],
                          "kind": r["kind"], "issued_tick": r["issued_tick"]}
                         for r in received],
            "pair_appointments": pending,
            "blocked_by_old_cases": blocked,
            "delayed": delayed,
        }

    def trace_receipt(self, receipt_no: str) -> Dict[str, Any]:
        rc = self.receipt(receipt_no)
        cell_id = rc["cell_id"]
        out = {"receipt": rc}
        if cell_id:
            out["cell"] = self.wh.trace_cell(cell_id)
        return out

    def trace(self, cell_id: Optional[str] = None,
              receipt_no: Optional[str] = None) -> Dict[str, Any]:
        """Re-view a destination by cell number and/or receipt number."""
        out: Dict[str, Any] = {}
        if cell_id is not None:
            out["cell"] = self.wh.trace_cell(cell_id)
        if receipt_no is not None:
            out["receipt"] = self.trace_receipt(receipt_no)
        if not out:
            raise WarehouseError("NOTHING_TO_TRACE", "give a cell_id or receipt_no")
        return out
