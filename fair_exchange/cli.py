"""Small command-line entry points for the restartable local vault.

Everything is file-backed under ``--root``:

    python -m fair_exchange.cli init    --root W --parties jia,yi
    python -m fair_exchange.cli order    --root W --order o --a jia --b yi --retention 30 --tick 0
    python -m fair_exchange.cli deposit  --root W --order o --party jia --text-file f --tick 1
    python -m fair_exchange.cli delegate --root W --order o --party jia --tick 2
    python -m fair_exchange.cli confirm  --root W --order o --party jia --tick 3
    python -m fair_exchange.cli policy   --root W --order o --policy HOLD_FOR_CONFIRMATION --hold 10 --tick 2
    python -m fair_exchange.cli withdraw --root W --order o --party yi --tick 4
    python -m fair_exchange.cli advance  --root W --order o --tick N
    python -m fair_exchange.cli open     --root W --order o --party jia --tick 5
    python -m fair_exchange.cli status   --root W --order o
    python -m fair_exchange.cli ledger   --root W --order o
    python -m fair_exchange.cli scenario

Each invocation opens the same SQLite cabinet, does one step, and exits -- so
stopping and resuming between calls is ordinary.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from .scenarios import replay_output
from .session import Session


def _print(obj: Any) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False, default=str))


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="fair_exchange.cli")
    p.add_argument("--root", default=None,
                   help="working directory for the vault (before the subcommand)")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, **kw):
        sp = sub.add_parser(name)
        # also accept --root after the subcommand for convenience
        sp.add_argument("--root", default=argparse.SUPPRESS)
        for k, v in kw.items():
            opt = "--" + k.replace("_", "-")
            sp.add_argument(opt, dest=k, **v)
        sp.set_defaults(func=fn)

    add("init", cmd_init, parties={"required": True},
        bits={"type": int, "default": 1024})
    add("order", cmd_order, order={"required": True}, a={"required": True},
        b={"required": True}, retention={"type": int, "required": True},
        tick={"type": int, "required": True})
    add("deposit", cmd_deposit, order={"required": True}, party={"required": True},
        text_file={"required": True}, tick={"type": int, "required": True})
    add("withdraw", cmd_withdraw, order={"required": True}, party={"required": True},
        tick={"type": int, "required": True}, ver={"type": int, "default": None})
    add("delegate", cmd_delegate, order={"required": True}, party={"required": True},
        tick={"type": int, "required": True})
    add("confirm", cmd_confirm, order={"required": True}, party={"required": True},
        tick={"type": int, "required": True})
    add("revoke", cmd_revoke, order={"required": True}, party={"required": True},
        tick={"type": int, "required": True})
    add("policy", cmd_policy, order={"required": True}, policy={"required": True},
        hold={"type": int, "default": 0}, expiry={"default": "ABORT"},
        tick={"type": int, "required": True})
    add("advance", cmd_advance, order={"required": True}, tick={"type": int, "required": True})
    add("open", cmd_open, order={"required": True}, party={"required": True},
        tick={"type": int, "required": True})
    add("status", cmd_status, order={"required": True})
    add("ledger", cmd_ledger, order={"required": True})
    add("opens", cmd_opens, order={"required": True})
    add("scenario", cmd_scenario)

    # -- physical cabinet / receiving desk ----------------------------------
    add("cell-add", cmd_cell_add, cell={"required": True},
        width={"default": "WIDE"}, tick={"type": int, "default": 0})
    add("cell-width", cmd_cell_width, cell={"required": True},
        width={"required": True}, tick={"type": int, "required": True})
    add("cell-list", cmd_cell_list)
    add("place", cmd_place, cell={"required": True}, order={"required": True},
        party={"required": True}, ver={"type": int, "default": None},
        kind={"default": "REAL"}, tick={"type": int, "required": True},
        protect={"type": int, "default": None}, actor={"default": None})
    add("pending-clear", cmd_pending_clear, cell={"required": True},
        tick={"type": int, "required": True}, order={"default": None},
        actor={"default": None})
    add("clear", cmd_clear, cell={"required": True}, tick={"type": int, "required": True},
        signoff_by={"required": True}, signoff_ref={"required": True},
        order={"default": None}, actor={"default": None})
    add("reconcile", cmd_reconcile, order={"required": True},
        tick={"type": int, "required": True}, signoff_by={"required": True},
        signoff_ref={"required": True})
    add("disposition", cmd_disposition, order={"required": True},
        tick={"type": int, "required": True})
    add("cell-void", cmd_cell_void, cell={"required": True},
        tick={"type": int, "required": True}, reason={"default": "receipt changed"})
    add("cell-restore", cmd_cell_restore, cell={"required": True},
        tick={"type": int, "required": True}, signoff_by={"required": True},
        signoff_ref={"required": True})
    add("relocate", cmd_relocate, src={"required": True}, dst={"required": True},
        tick={"type": int, "required": True}, actor={"required": True},
        note={"default": None})
    add("return-packet", cmd_return_packet, cell={"required": True},
        tick={"type": int, "required": True}, actor={"required": True},
        note={"default": None})
    add("handover", cmd_handover, cell={"required": True}, tick={"type": int, "required": True},
        from_actor={"required": True}, to_actor={"required": True},
        note={"default": None})
    add("shift", cmd_shift, shift_id={"required": True}, staff={"required": True},
        start={"type": int, "required": True}, end={"type": int, "required": True})
    add("present", cmd_present, party={"required": True}, tick={"type": int, "required": True})
    add("absent", cmd_absent, party={"required": True}, tick={"type": int, "required": True})
    add("book-single", cmd_book_single, order={"required": True}, party={"required": True},
        cell={"required": True}, tick={"type": int, "required": True},
        protect={"type": int, "default": None})
    add("deliver-single", cmd_deliver_single, reservation={"type": int, "required": True},
        tick={"type": int, "required": True}, ver={"type": int, "default": None},
        receipt_no={"default": None})
    add("pair-window", cmd_pair_window, order={"required": True}, parties={"required": True},
        start={"type": int, "required": True}, end={"type": int, "required": True},
        tick={"type": int, "required": True}, cells={"type": int, "default": 2})
    add("pair-fulfill", cmd_pair_fulfill, order={"required": True},
        tick={"type": int, "required": True})
    add("rebook", cmd_rebook, order={"required": True}, party={"required": True},
        start={"type": int, "required": True}, end={"type": int, "required": True},
        tick={"type": int, "required": True})
    add("receipt", cmd_receipt, receipt_no={"required": True})
    add("desk-summary", cmd_desk_summary, tick={"type": int, "required": True})
    add("trace", cmd_trace, cell={"default": None}, receipt_no={"default": None})

    args = p.parse_args(argv)
    if args.cmd == "scenario":
        return args.func(args)
    if not getattr(args, "root", None):
        p.error("--root is required")
    root = args.root
    from .vault import VaultError
    try:
        with Session(root) as s:
            return args.func(s, args)
    except VaultError as e:
        _print({"error": e.code, "message": str(e)})
        return 2


def cmd_init(s: Session, a):
    for name in a.parties.split(","):
        name = name.strip()
        if name:
            s.add_party(name, a.bits)
    _print({"parties": s.parties()})
    return 0


def cmd_order(s: Session, a):
    s.open_order(a.order, a.a, a.b, a.retention, a.tick)
    _print(s.status(a.order))
    return 0


def cmd_deposit(s: Session, a):
    with open(a.text_file, "rb") as f:
        data = f.read()
    _print(s.deposit(a.order, a.party, data, a.tick))
    return 0


def cmd_withdraw(s: Session, a):
    s.withdraw(a.order, a.party, a.tick, a.ver)
    _print({"withdrawn": True})
    return 0


def cmd_delegate(s: Session, a):
    s.delegate(a.order, a.party, a.tick)
    _print({"delegated": True, "party": a.party})
    return 0


def cmd_confirm(s: Session, a):
    s.confirm(a.order, a.party, a.tick)
    _print({"confirmed": True, "party": a.party})
    return 0


def cmd_revoke(s: Session, a):
    _st, va, vb = s._current_pair(a.order)
    revoked = s.vault.revoke_auth(a.order, a.party, "DELEGATION",
                                  va["id"], vb["id"], a.tick)
    _print({"revoked": revoked})
    return 0


def cmd_policy(s: Session, a):
    s.set_policy(a.order, a.policy, a.tick, hold_ticks=a.hold, expiry_action=a.expiry)
    _print(s.status(a.order))
    return 0


def cmd_advance(s: Session, a):
    _print(s.advance(a.order, a.tick))
    return 0


def cmd_open(s: Session, a):
    rec = s.claim_and_open(a.order, a.party, a.tick)
    rec["plaintext"] = rec["plaintext"].decode(errors="replace")
    _print(rec)
    return 0


def cmd_status(s: Session, a):
    _print(s.status(a.order))
    return 0


def cmd_ledger(s: Session, a):
    _print(s.ledger(a.order))
    return 0


def cmd_opens(s: Session, a):
    _print(s.vault.opens(a.order))
    return 0


def cmd_scenario(a):
    _print(replay_output())
    return 0


# -- physical cabinet / receiving desk handlers -----------------------------

def cmd_cell_add(s: Session, a):
    _print(s.warehouse.add_cell(a.cell, a.width, a.tick))
    return 0


def cmd_cell_width(s: Session, a):
    _print(s.warehouse.set_width(a.cell, a.width, a.tick))
    return 0


def cmd_cell_list(s: Session, a):
    _print({"cells": s.warehouse.cells(), "available_wide": s.warehouse.available_wide()})
    return 0


def cmd_place(s: Session, a):
    _print(s.warehouse.place(a.cell, a.order, a.party, a.ver, a.kind, a.tick,
                             protected_until=a.protect, actor=a.actor))
    return 0


def cmd_pending_clear(s: Session, a):
    _print(s.warehouse.mark_pending_clear(a.cell, a.tick, actor=a.actor, order_id=a.order))
    return 0


def cmd_clear(s: Session, a):
    _print(s.warehouse.clear(a.cell, a.tick, a.signoff_by, a.signoff_ref,
                             order_id=a.order, actor=a.actor))
    return 0


def cmd_reconcile(s: Session, a):
    _print(s.warehouse.reconcile(a.order, a.tick, a.signoff_by, a.signoff_ref))
    return 0


def cmd_disposition(s: Session, a):
    _print(s.warehouse.disposition(a.order, a.tick))
    return 0


def cmd_cell_void(s: Session, a):
    _print(s.warehouse.invalidate_clearance(a.cell, a.tick, a.reason))
    return 0


def cmd_cell_restore(s: Session, a):
    _print(s.warehouse.restore_clearance(a.cell, a.tick, a.signoff_by, a.signoff_ref))
    return 0


def cmd_relocate(s: Session, a):
    _print(s.warehouse.relocate(a.src, a.dst, a.tick, a.actor, a.note))
    return 0


def cmd_return_packet(s: Session, a):
    _print(s.warehouse.return_packet(a.cell, a.tick, a.actor, a.note))
    return 0


def cmd_handover(s: Session, a):
    _print(s.warehouse.handover(a.cell, a.tick, a.from_actor, a.to_actor, a.note))
    return 0


def cmd_shift(s: Session, a):
    _print(s.intake.schedule_shift(a.shift_id, a.staff, a.start, a.end))
    return 0


def cmd_present(s: Session, a):
    _print(s.intake.mark_present(a.party, a.tick))
    return 0


def cmd_absent(s: Session, a):
    _print(s.intake.mark_absent(a.party, a.tick))
    return 0


def cmd_book_single(s: Session, a):
    _print(s.intake.book_single(a.order, a.party, a.cell, a.tick, a.protect))
    return 0


def cmd_deliver_single(s: Session, a):
    _print(s.intake.deliver_single(a.reservation, a.tick, a.ver, a.receipt_no))
    return 0


def cmd_pair_window(s: Session, a):
    parties = [p.strip() for p in a.parties.split(",") if p.strip()]
    _print(s.intake.request_pair_window(a.order, parties, a.start, a.end, a.tick,
                                        n_cells=a.cells))
    return 0


def cmd_pair_fulfill(s: Session, a):
    _print(s.intake.try_fulfill_pair(a.order, a.tick))
    return 0


def cmd_rebook(s: Session, a):
    _print(s.intake.rebook_pair(a.order, a.party, a.start, a.end, a.tick))
    return 0


def cmd_receipt(s: Session, a):
    _print(s.intake.receipt(a.receipt_no))
    return 0


def cmd_desk_summary(s: Session, a):
    _print(s.intake.summary(a.tick))
    return 0


def cmd_trace(s: Session, a):
    _print(s.trace(cell_id=a.cell, receipt_no=a.receipt_no))
    return 0


if __name__ == "__main__":
    sys.exit(main())
