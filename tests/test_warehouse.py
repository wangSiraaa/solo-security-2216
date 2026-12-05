"""Tests for the physical cabinet layer (cells, clearance, receiving desk).

Run with:  python3 -m unittest discover -s tests -v
"""

import os
import shutil
import tempfile
import unittest

from fair_exchange.physical import replay_output as physical_replay
from fair_exchange.session import Session
from fair_exchange.vault import EARLY, EFFECTIVE
from fair_exchange.warehouse import WarehouseError


class WarehouseBase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="wh-test-")
        self.s = Session(self.root)
        self.s.add_party("jia")
        self.s.add_party("yi")
        self.w = self.s.warehouse
        self.d = self.s.intake
        for cid in ("A", "B", "C", "D"):
            self.w.add_cell(cid, "WIDE", 0)
        self.w.add_cell("E", "NARROW", 0)

    def tearDown(self):
        self.s.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def make_reusable(self, cid):
        self.w.place(cid, "seed-" + cid, "vol", 1, "DRILL", 0, actor="alice")
        self.w.clear(cid, 1, "admin", "SIGNOFF-" + cid,
                     order_id="seed-" + cid, actor="admin")

    def expired_old_case(self, order_id="old", cell_a="A", cell_b="B", open_at=None):
        self.s.open_case(order_id, "jia", "yi", retention_ticks=10, tick=0)
        ra = self.s.deposit(order_id, "jia", b"JIA original", 1)
        rb = self.s.deposit(order_id, "yi", b"YI original", 1)
        self.s.vault.set_policy(order_id, EARLY, 2)
        self.s.delegate(order_id, "jia", 2)
        self.s.delegate(order_id, "yi", 2)
        assert self.s.status(order_id)["state"] == EFFECTIVE
        self.w.place(cell_a, order_id, "jia", ra["ver"], "REAL", 1)
        self.w.place(cell_b, order_id, "yi", rb["ver"], "REAL", 1)
        if open_at is not None:
            self.s.claim_and_open(order_id, "jia", open_at)
        ru = self.s.status(order_id)["retained_until"]
        self.s.advance(order_id, ru + 1)
        return ru


class TestExpiryIsNotClearance(WarehouseBase):
    def test_expired_but_occupied_cell_blocks_new_single(self):
        ru = self.expired_old_case("old", "A", "B")
        disp = self.w.disposition("old", ru + 1)
        statuses = {c["cell_id"]: c["status"] for c in disp["cells"]}
        self.assertEqual(statuses["A"], "STALE_OCCUPIED")
        self.assertFalse(disp["may_say_cabinet_empty"])
        ok, why = self.w.reusable("A")
        self.assertFalse(ok)
        self.assertEqual(why, "NOT_EMPTY")

    def test_disposition_returns_empty_after_real_clearance(self):
        ru = self.expired_old_case("old", "A", "B")
        self.w.mark_pending_clear("A", ru + 2, actor="alice", order_id="old")
        self.w.clear("A", ru + 2, "admin", "SIG2", order_id="old", actor="admin")
        after_first = self.w.disposition("old", ru + 2)
        self.assertEqual(after_first["returned_empty_cells"], ["A"])
        self.assertFalse(after_first["may_say_cabinet_empty"],
                         "B is still occupied, so the cabinet is not clear")
        self.assertEqual(
            [c["cell_id"] for c in after_first["cells"] if c["status"] == "STALE_OCCUPIED"],
            ["B"])
        self.w.clear("B", ru + 4, "admin", "SIG4", order_id="old", actor="admin")
        after_second = self.w.disposition("old", ru + 4)
        self.assertEqual(sorted(after_second["returned_empty_cells"]), ["A", "B"])
        self.assertTrue(after_second["may_say_cabinet_empty"])

    def test_clear_requires_signoff(self):
        self.w.place("A", "o", "jia", 1, "REAL", 0)
        with self.assertRaises(WarehouseError) as cm:
            self.w.clear("A", 1, "", "", order_id="o")
        self.assertEqual(cm.exception.code, "NO_SIGNOFF")

    def test_reconcile_applies_clearance_and_keeps_opens_queryable(self):
        ru = self.expired_old_case("old", "A", "B", open_at=3)
        opens_before = self.s.vault.opens("old")
        self.assertTrue(opens_before)
        rep = self.w.reconcile("old", ru + 2, "admin", "INV-OLD")
        self.assertEqual(sorted(rep["returned_empty_cells"]), ["A", "B"])
        self.assertTrue(rep["may_say_cabinet_empty"])
        # old contract and opens still queryable
        self.assertEqual(len(self.s.vault.opens("old")), len(opens_before))
        self.assertEqual(self.s.status("old")["state"], "EXPIRED")


class TestCellsAndMoves(WarehouseBase):
    def test_narrow_cell_is_empty_but_not_reusable(self):
        self.make_reusable("A")
        self.w.set_width("A", "NARROW", 2)
        self.assertEqual(self.w.cell("A")["state"], "EMPTY")
        ok, why = self.w.reusable("A")
        self.assertFalse(ok)
        self.assertEqual(why, "NARROW_CELL")

    def test_relocate_keeps_operation_record(self):
        self.w.place("A", "drill", "vol", 1, "DRILL", 1, actor="alice")
        res = self.w.relocate("A", "C", 2, "alice", note="drill move")
        self.assertEqual(res["from"], "A")
        self.assertEqual(res["to"], "C")
        ev = [e["event"] for e in self.w.cell_history("A")]
        self.assertEqual(ev, ["ADDED", "PLACED", "RELOCATED_OUT"])
        self.assertIn("RELOCATED_IN", [e["event"] for e in self.w.cell_history("C")])
        self.assertEqual(self.w.cell("C")["content_kind"], "DRILL")

    def test_return_packet_leaves_its_own_record(self):
        self.w.place("A", "drill", "vol", 1, "DRILL", 1, actor="alice")
        res = self.w.return_packet("A", 2, "alice", note="returned")
        self.assertEqual(res["kind"], "DRILL")
        self.assertIn("RETURNED", [e["event"] for e in self.w.cell_history("A")])
        self.assertEqual(self.w.cell("A")["state"], "EMPTY")


class TestReceiptVoidAndNarrow(WarehouseBase):
    def test_voiding_receipt_cancels_a_booked_cell(self):
        self.make_reusable("A")
        bk = self.d.book_single("n1", "jia", "A", 2)
        self.assertEqual(bk["state"], "HELD")
        out = self.w.invalidate_clearance("A", 3, "receipt torn")
        self.assertIn(bk["reservation_id"], out["cancelled_reservations"])
        with self.assertRaises(WarehouseError) as cm:
            self.d.deliver_single(bk["reservation_id"], 4)
        self.assertEqual(cm.exception.code, "RESERVATION_NOT_HELD")

    def test_restore_receipt_then_narrow_blocks_pair(self):
        self.make_reusable("A")
        self.w.invalidate_clearance("A", 3, "receipt torn")
        # restore the field receipt; cell can accept again
        self.w.restore_clearance("A", 4, "admin", "SIGNOFF-A2")
        self.assertTrue(self.w.reusable("A")[0])
        # now make it narrow: still empty, but a pair contract cannot be done
        self.w.set_width("A", "NARROW", 5)
        self.assertEqual(self.w.cell("A")["state"], "EMPTY")
        self.assertFalse(self.w.reusable("A")[0])
        pw = self.d.request_pair_window("np", ["jia", "yi"], 6, 20, 6, n_cells=2)
        self.d.mark_present("jia", 6)
        self.d.mark_present("yi", 6)
        fill = self.d.try_fulfill_pair("np", 7)
        self.assertFalse(fill["fulfilled"])
        self.assertEqual(fill["reason"], "INSUFFICIENT_WIDE_CELLS")
        self.assertNotIn("A", fill["available"])
        self.assertEqual(fill["state"], "DEFERRED")


class TestReceivingDesk(WarehouseBase):
    def test_first_intake_really_books_two_cells_and_issues_receipts(self):
        self.make_reusable("A")
        self.make_reusable("B")
        pw = self.d.request_pair_window("new1", ["jia", "yi"], 5, 20, 5, n_cells=2)
        self.d.mark_present("jia", 5)
        self.d.mark_present("yi", 5)
        ful = self.d.try_fulfill_pair("new1", 5, versions={"jia": 1, "yi": 2},
                                      receipt_nos={"jia": "NEW1-JIA", "yi": "NEW1-YI"})
        self.assertTrue(ful["fulfilled"])
        self.assertEqual(sorted(ful["cells"]), ["A", "B"])
        self.assertEqual(sorted(r["receipt_no"] for r in ful["receipts"]),
                         ["NEW1-JIA", "NEW1-YI"])
        # both cells now occupied by this case
        self.assertEqual(self.w.cell("A")["order_id"], "new1")
        self.assertEqual(self.w.cell("B")["order_id"], "new1")
        self.assertEqual(self.s.case_cells("new1"), {"jia": "A", "yi": "B"})
        # each receipt resolves to its cell
        rc = self.d.receipt("NEW1-YI")
        self.assertEqual(rc["cell_id"], "B")
        self.assertEqual(rc["state"], "FULFILLED")

    def test_protected_single_cannot_move_before_beat5(self):
        self.make_reusable("A")
        rec = self.d.accept_single("n4", "jia", "A", 2, protected_until=5, ver=1,
                                   receipt_no="N4-JIA")
        self.assertEqual(rec["receipt_no"], "N4-JIA")
        with self.assertRaises(WarehouseError) as cm:
            self.w.relocate("A", "C", 3, "alice")
        self.assertEqual(cm.exception.code, "CELL_PROTECTED")
        # after the protection window the move is ordinary
        moved = self.w.relocate("A", "C", 6, "alice")
        self.assertEqual(moved["to"], "C")

    def test_pair_deferred_when_wide_cells_short_and_resumable(self):
        self.make_reusable("A")  # only one wide cell
        pw = self.d.request_pair_window("pnew", ["jia", "yi"], 4, 6, 1, n_cells=2)
        self.d.mark_present("jia", 4)
        self.d.mark_present("yi", 4)
        first = self.d.try_fulfill_pair("pnew", 4)
        self.assertFalse(first["fulfilled"])
        self.assertEqual(first["state"], "DEFERRED")
        # 乙 leaves; rescheduling needs 乙 in person
        self.d.mark_absent("yi", 4)
        with self.assertRaises(WarehouseError) as cm:
            self.d.rebook_pair("pnew", "yi", 8, 12, 6)
        self.assertEqual(cm.exception.code, "PARTY_NOT_PRESENT")
        self.d.mark_present("yi", 9)
        rb = self.d.rebook_pair("pnew", "yi", 9, 12, 9)
        self.assertEqual(rb["state"], "HELD")
        self.assertEqual(rb["tick_start"], 9)

    def test_pair_fulfillment_needs_both_present(self):
        self.make_reusable("A")
        self.make_reusable("B")
        self.d.request_pair_window("pp", ["jia", "yi"], 3, 9, 3, n_cells=2)
        self.d.mark_present("jia", 3)  # only 甲 at the cabinet
        with self.assertRaises(WarehouseError) as cm:
            self.d.try_fulfill_pair("pp", 4)
        self.assertEqual(cm.exception.code, "PARTY_NOT_PRESENT")

    def test_shift_lookup(self):
        self.d.schedule_shift("D", "alice", 0, 100)
        self.assertEqual(self.d.shift_at(50)["staff"], "alice")
        self.assertIsNone(self.d.shift_at(100))

    def test_booked_cell_is_held_out_of_pool(self):
        self.make_reusable("A")
        self.make_reusable("B")
        bk = self.d.book_single("n9", "jia", "A", 2)
        # A is booked; it must not be offered to a pair allocation
        self.assertNotIn("A", self.w.available_wide())
        self.assertIn("B", self.w.available_wide())
        pw = self.d.request_pair_window("pp", ["jia", "yi"], 3, 9, 3, n_cells=2)
        self.d.mark_present("jia", 3)
        self.d.mark_present("yi", 3)
        fill = self.d.try_fulfill_pair("pp", 4)
        self.assertFalse(fill["fulfilled"])
        self.assertEqual(fill["state"], "DEFERRED")
        # delivering the booked single is still possible
        rec = self.d.deliver_single(bk["reservation_id"], 5, ver=1)
        self.assertEqual(rec["cell_id"], "A")

    def test_single_accept_on_expired_old_cell_refused(self):
        # an old case merely expired but never cleared; its cell cannot open
        self.expired_old_case("old", "A", "B")
        with self.assertRaises(WarehouseError) as cm:
            self.d.book_single("n5", "jia", "A", 20)
        self.assertEqual(cm.exception.code, "NOT_EMPTY")

    def test_summary_reports_received_pair_and_blocked(self):
        self.make_reusable("A")
        self.make_reusable("B")
        pw = self.d.request_pair_window("new1", ["jia", "yi"], 5, 20, 5, n_cells=2)
        self.d.mark_present("jia", 5)
        self.d.mark_present("yi", 5)
        self.d.try_fulfill_pair("new1", 5)
        summ = self.d.summary(6)
        self.assertTrue(any(r["receipt_no"].startswith("new1-") for r in summ["received"]))
        appt = [a for a in summ["pair_appointments"] if a["order_id"] == "new1"][0]
        self.assertFalse(appt["can_deliver_pair"], "no wide cells remain")
        self.assertTrue(summ["blocked_by_old_cases"])


class TestTrace(WarehouseBase):
    def test_trace_by_cell_and_receipt_shows_two_destinations(self):
        self.make_reusable("A")
        rec = self.d.accept_single("n1", "jia", "A", 2, ver=1, receipt_no="N1-A")
        t_cell = self.s.trace(cell_id="A")
        self.assertEqual(t_cell["warehouse"]["cell"]["cell"]["cell_id"], "A")
        self.assertEqual(t_cell["warehouse"]["cell"]["cell"]["order_id"], "n1")
        self.assertIn("DELIVERED", [e["event"] for e in t_cell["warehouse"]["cell"]["events"]])
        t_rc = self.s.trace(receipt_no="N1-A")
        self.assertEqual(t_rc["warehouse"]["receipt"]["receipt"]["receipt_no"], "N1-A")
        self.assertEqual(t_rc["warehouse"]["receipt"]["receipt"]["cell_id"], "A")


class TestPhysicalReplay(unittest.TestCase):
    def test_replay_output_properties(self):
        out = physical_replay(tempfile.mkdtemp(prefix="phys-replay-"))
        o = out["1_old_expiry_not_clearance"]
        self.assertEqual(o["old_claim_right_after_expiry"], "REJECTED:NOT_EFFECTIVE")
        self.assertFalse(o["may_say_cabinet_empty"])
        self.assertEqual(set(c["cell_id"] for c in o["cells_after_expiry"]), {"A", "B"})
        self.assertTrue(all(not c["returned_empty"] for c in o["cells_after_expiry"]))
        self.assertEqual(o["old_opens_still_queryable"], 1)

        c = out["2_clearance_stagger"]
        self.assertEqual(c["returned_after_first_clear"], ["A"])
        self.assertFalse(c["may_say_cabinet_empty_after_first"])
        self.assertEqual(sorted(c["returned_after_second_clear"]), ["A", "B"])
        self.assertTrue(c["may_say_cabinet_empty_after_second"])

        f = out["4_first_intake"]
        self.assertTrue(f["fulfilled"])
        self.assertEqual(sorted(f["receipts"]), ["NEW1-JIA", "NEW1-YI"])

        v = out["5_receipt_void_and_narrow"]
        self.assertEqual(v["reservation_after_void"], "CANCELLED")
        self.assertEqual(v["deliver_after_void"], "RESERVATION_NOT_HELD")
        self.assertTrue(v["restored_reusable"])
        self.assertTrue(v["narrow_cell_empty"])
        self.assertFalse(v["narrow_cell_reusable"])
        self.assertFalse(v["pair_fulfilled"])

        s6 = out["6_staggered_single"]
        self.assertEqual(s6["move_before_beat5"], "CELL_PROTECTED")

        y = out["7_yi_pair_appointment"]
        self.assertTrue(y["resumable_not_cancelled"])
        self.assertFalse(y["yi_present_at_6_after_leaving"])
        self.assertEqual(y["rebook_while_absent"], "PARTY_NOT_PRESENT")

        a = out["8_cabinet_after_intake"]
        self.assertTrue(a["fresh_pair_fulfilled"])
        self.assertFalse(a["expired_old_cell_reusable"])
        self.assertEqual(a["expired_old_disposition"], {"C": "STALE_OCCUPIED",
                                                        "D": "STALE_OCCUPIED"})
        self.assertEqual(a["trace_by_cell"]["cell"], "A")
        self.assertEqual(a["trace_by_cell"]["order"], "fresh")
        self.assertEqual(a["trace_by_receipt"]["cell"], "B")
        self.assertEqual(a["trace_by_receipt"]["order"], "fresh")


if __name__ == "__main__":
    unittest.main()
