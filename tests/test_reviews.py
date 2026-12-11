"""Handover ledger lifecycle and persisted review ticket batches."""
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from service.application import Application
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure
from service.errors import ServiceError

P95_LOOKUP_BUDGET_MS = 200


class ReviewWorkbench(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "reviews.sqlite3"
        self.app = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS)

    def sheet(self, sheet_id, tank, shift_no, observed, limit=8, at=None):
        return self.app.dispatch("record-patrol-sheet", {
            "sheet_id": sheet_id, "tank": tank, "shift_no": shift_no,
            "observed": observed, "limit": limit,
            "recorded_at": at if at is not None else 1000 + shift_no,
        })[0]

    def open_case_on(self, tank):
        first = self.sheet(f"{tank}-s1", tank, 1, 10)
        second = self.sheet(f"{tank}-s2", tank, 2, 10)
        self.assertEqual(first["ledger_events"], ["suspect_opened"])
        self.assertEqual(second["ledger_events"], ["review_transfer"])
        return second["open_case_no"]


class HandoverLedgerTests(ReviewWorkbench):
    def test_two_consecutive_over_limit_shifts_open_one_review_case(self):
        case_no = self.open_case_on("T1")
        self.assertEqual(case_no, "RC-0001")
        found = self.app.dispatch("find-handover-case", {"tank": "T1", "shift_no": 2})[0]
        self.assertEqual(found["review_case_no"], "RC-0001")
        self.assertEqual(found["status"], "open")

    def test_hundred_shifts_one_sheet_each_keep_single_open_case(self):
        case_no = self.open_case_on("T1")
        for shift in range(3, 101):
            result = self.sheet(f"T1-s{shift}", "T1", shift, 10)
            self.assertEqual(result["open_case_no"], case_no)
            self.assertEqual(result["review_case_no"], case_no)
        for shift in (2, 37, 100):
            found = self.app.dispatch("find-handover-case",
                                      {"tank": "T1", "shift_no": shift})[0]
            self.assertEqual(found["review_case_no"], case_no)

    def test_returning_to_limit_closes_and_later_breach_opens_new_number(self):
        first = self.open_case_on("T1")
        closing = self.sheet("T1-back", "T1", 50, 8)
        self.assertEqual(closing["ledger_events"], ["review_closed"])
        self.assertIsNone(closing["open_case_no"])
        self.sheet("T1-again1", "T1", 51, 10)
        reopened = self.sheet("T1-again2", "T1", 52, 10)
        self.assertEqual(reopened["open_case_no"], "RC-0002")
        self.assertNotEqual(first, reopened["open_case_no"])
        old = self.app.dispatch("find-handover-case", {"tank": "T1", "shift_no": 49})[0]
        self.assertEqual(old["review_case_no"], "RC-0001")
        self.assertEqual(old["status"], "closed")

    def test_single_suspect_without_confirmation_never_becomes_review_case(self):
        self.sheet("T2-s1", "T2", 1, 9)
        clean = self.sheet("T2-s2", "T2", 2, 8)
        self.assertEqual(clean["ledger_events"], ["within_limit"])
        found = self.app.dispatch("find-handover-case", {"tank": "T2", "shift_no": 1})[0]
        self.assertEqual(found["status"], "suspect")
        self.assertIsNone(found["review_case_no"])
        self.assertEqual(self.app.dispatch("list-open-review-cases", {})[0]["open_cases"], [])

    def test_sheets_must_arrive_in_shift_order_and_are_idempotent(self):
        self.sheet("T3-s1", "T3", 1, 10)
        with self.assertRaises(ServiceError) as failed:
            self.sheet("T3-old", "T3", 1, 10)
        self.assertEqual(failed.exception.code, "shift_order")
        first = self.sheet("T3-s2", "T3", 2, 10)
        replay = self.sheet("T3-s2", "T3", 2, 10)
        self.assertEqual(first, replay)

    def test_unknown_tank_shift_returns_404(self):
        with self.assertRaises(ServiceError) as failed:
            self.app.dispatch("find-handover-case", {"tank": "nope", "shift_no": 1})
        self.assertEqual(failed.exception.code, "handover_unknown")


SLOTS = [{"slot": "am", "capacity": 1}, {"slot": "pm", "capacity": 1}]


def roster_jia_yi():
    return [
        {"person": "jia", "can_tanks": ["TA", "TB"], "available_slots": ["am", "pm"],
         "ticket_preferences": ["tank_choice", "flex"]},
        {"person": "yi", "can_tanks": ["TA", "TB"], "available_slots": ["am", "pm"],
         "ticket_preferences": ["slot_choice", "flex"]},
    ]


class BatchIssueTests(ReviewWorkbench):
    def _two_cases(self):
        return [self.open_case_on("TA"), self.open_case_on("TB")]

    def _open(self, cases, roster, slots=None):
        return self.app.dispatch("open-review-batch", {
            "created_at": 5000,
            "cases": [{"case_no": case_no} for case_no in cases],
            "slots": slots or SLOTS, "roster": roster,
        })[0]

    def test_batch_prints_one_ticket_per_case_keeping_tank_choice_right(self):
        cases = self._two_cases()
        batch = self._open(cases, roster_jia_yi())
        self.assertEqual(batch["state"], "issued")
        types = {ticket["person"]: ticket["ticket_type"] for ticket in batch["tickets"]}
        self.assertEqual(types, {"jia": "tank_choice", "yi": "flex"})
        jia = next(ticket for ticket in batch["tickets"] if ticket["person"] == "jia")
        self.assertEqual(set(jia["options"]), set(cases))

    def test_batch_cannot_issue_when_no_ticket_shape_covers_cases(self):
        cases = self._two_cases()
        roster = [
            {"person": "jia", "can_tanks": ["TA"], "available_slots": ["am"],
             "ticket_preferences": ["tank_choice", "flex"]},
            {"person": "yi", "can_tanks": ["TA"], "available_slots": ["am"],
             "ticket_preferences": ["slot_choice", "flex"]},
        ]
        result = self._open(cases, roster, slots=[{"slot": "am", "capacity": 2}])
        self.assertEqual(result["status"], "cannot_issue")
        self.assertEqual(result["reason"], "no_robust_bundle")
        # 发不了就不留任何批号或票。
        self.assertEqual(self.app.dispatch("list-open-review-cases", {})[0]
                         ["open_cases"][0]["case_no"], cases[0])

    def test_closed_case_cannot_enter_batch(self):
        cases = self._two_cases()
        self.sheet("TA-close", "TA", 3, 8)
        with self.assertRaises(ServiceError) as failed:
            self._open(cases, roster_jia_yi())
        self.assertEqual(failed.exception.code, "case_closed")

    def test_roster_size_must_match_cases(self):
        cases = self._two_cases()
        with self.assertRaises(ServiceError) as failed:
            self._open(cases, roster_jia_yi()[:1])
        self.assertEqual(failed.exception.status, 422)

    def test_roster_cannot_name_slots_or_tanks_absent_from_batch(self):
        cases = self._two_cases()
        roster = [
            {"person": "jia", "can_tanks": ["TA", "TB"], "available_slots": ["am", "pm"],
             "ticket_preferences": ["tank_choice", "flex"]},
            {"person": "yi", "can_tanks": ["TA", "TB"], "available_slots": ["am", "pm"],
             "ticket_preferences": ["slot_choice", "flex"]},
        ]
        with self.assertRaises(ServiceError) as failed:
            self._open(cases, roster, slots=[{"slot": "am", "capacity": 2}])
        self.assertEqual(failed.exception.status, 422)
        self.assertIn("available_slots", str(failed.exception))


class RedemptionTests(ReviewWorkbench):
    def setUp(self):
        super().setUp()
        self.cases = [self.open_case_on("TA"), self.open_case_on("TB")]
        self.batch = self.app.dispatch("open-review-batch", {
            "created_at": 5000, "cases": [{"case_no": c} for c in self.cases],
            "slots": SLOTS, "roster": roster_jia_yi(),
        })[0]
        self.tickets = {t["person"]: t for t in self.batch["tickets"]}

    def redeem(self, person, **choice):
        return self.app.dispatch("redeem-review-ticket",
                                 {"ticket_no": self.tickets[person]["ticket_no"], **choice})[0]

    def test_every_printed_tank_option_is_redeemable_and_office_fills_rest(self):
        for pick in self.cases:
            app, tickets, cases = self._fresh_batch()
            jia = app.dispatch("redeem-review-ticket",
                               {"ticket_no": tickets["jia"]["ticket_no"],
                                "chosen_case": pick})[0]
            yi = app.dispatch("redeem-review-ticket",
                              {"ticket_no": tickets["yi"]["ticket_no"]})[0]
            self.assertEqual({jia["assigned_case"], yi["assigned_case"]}, set(cases))
            self.assertEqual({jia["assigned_slot"], yi["assigned_slot"]}, {"am", "pm"})

    def _fresh_batch(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / "fresh.sqlite3",
                          configure, ACTIONS, REPLAY_ACTIONS)
        cases = []
        for tank in ("TA", "TB"):
            app.dispatch("record-patrol-sheet", {"sheet_id": f"{tank}-1", "tank": tank,
                         "shift_no": 1, "observed": 10, "recorded_at": 1001})
            second = app.dispatch("record-patrol-sheet", {"sheet_id": f"{tank}-2", "tank": tank,
                                  "shift_no": 2, "observed": 10, "recorded_at": 1002})[0]
            cases.append(second["open_case_no"])
        batch = app.dispatch("open-review-batch", {
            "created_at": 5000, "cases": [{"case_no": c} for c in cases],
            "slots": SLOTS, "roster": roster_jia_yi(),
        })[0]
        return app, {t["person"]: t for t in batch["tickets"]}, cases

    def test_flex_reports_only_after_self_choice_tickets_redeem(self):
        with self.assertRaises(ServiceError) as failed:
            self.redeem("yi")
        self.assertEqual(failed.exception.code, "flex_waiting")

    def test_retry_returns_first_result_without_double_booking(self):
        first = self.redeem("jia", chosen_case=self.cases[0])
        again = self.redeem("jia", chosen_case=self.cases[0])
        self.assertEqual(first, again)
        with self.app.storage.connection() as db:
            count = db.execute(
                "SELECT count(*) FROM review_tickets WHERE state='redeemed'").fetchone()[0]
        self.assertEqual(count, 1)

    def test_choice_outside_ticket_is_rejected(self):
        with self.assertRaises(ServiceError) as failed:
            self.redeem("jia", chosen_case="RC-9999")
        self.assertEqual(failed.exception.code, "option_unavailable")

    def test_promised_options_remain_visible_on_signed_ticket(self):
        signed = self.redeem("jia", chosen_case=self.cases[0])
        detail = self.app.dispatch("inspect-review-ticket",
                                   {"ticket_no": signed["ticket_no"]})[0]
        self.assertEqual(detail["promised_options"], self.cases)
        self.assertEqual(detail["assigned_case"], self.cases[0])


class AmendmentTests(ReviewWorkbench):
    def _three_case_batch(self):
        cases = [self.open_case_on(tank) for tank in ("TA", "TB", "TC")]
        roster = [
            {"person": "ann", "can_tanks": ["TA"], "available_slots": ["am", "pm"],
             "ticket_preferences": ["tank_choice", "flex"]},
            {"person": "ben", "can_tanks": ["TB"], "available_slots": ["am"],
             "ticket_preferences": ["slot_choice", "flex"]},
            {"person": "cy", "can_tanks": ["TC"], "available_slots": ["am", "pm"],
             "ticket_preferences": ["flex"]},
        ]
        slots = [{"slot": "am", "capacity": 2}, {"slot": "pm", "capacity": 1}]
        batch = self.app.dispatch("open-review-batch", {
            "created_at": 5000, "cases": [{"case_no": c} for c in cases],
            "slots": slots, "roster": roster,
        })[0]
        return cases, roster, slots, batch

    def test_correction_keeps_signed_ticket_and_reissues_unsigned_ones(self):
        cases, roster, slots, batch = self._three_case_batch()
        ann = next(t for t in batch["tickets"] if t["person"] == "ann")
        signed = self.app.dispatch("redeem-review-ticket",
                                   {"ticket_no": ann["ticket_no"], "chosen_case": cases[0]})[0]
        amended = [dict(roster[0]),
                   {**roster[1], "available_slots": ["pm"]},
                   dict(roster[2])]
        result = self.app.dispatch("amend-review-batch",
                                   {"batch_no": batch["batch_no"], "roster": amended})[0]
        self.assertEqual(result["state"], "issued")
        kept = next(t for t in result["tickets"] if t["person"] == "ann")
        self.assertEqual(kept["state"], "redeemed")
        self.assertEqual((kept["assigned_case"], kept["assigned_slot"]),
                         (signed["assigned_case"], signed["assigned_slot"]))
        ben = next(t for t in result["tickets"] if t["person"] == "ben")
        cy = next(t for t in result["tickets"] if t["person"] == "cy")
        self.assertEqual(ben["options"], ["pm"])
        ben_result = self.app.dispatch("redeem-review-ticket",
                                       {"ticket_no": ben["ticket_no"], "chosen_slot": "pm"})[0]
        cy_result = self.app.dispatch("redeem-review-ticket",
                                      {"ticket_no": cy["ticket_no"]})[0]
        self.assertEqual({ben_result["assigned_case"], cy_result["assigned_case"]},
                         set(cases[1:]))

    def test_unbridgeable_correction_halts_batch_and_records_gap(self):
        cases, roster, slots, batch = self._three_case_batch()
        ann = next(t for t in batch["tickets"] if t["person"] == "ann")
        self.app.dispatch("redeem-review-ticket",
                          {"ticket_no": ann["ticket_no"], "chosen_case": cases[0]})
        broken = [dict(roster[0]),
                  {**roster[1], "available_slots": ["pm"]},
                  {**roster[2], "available_slots": ["pm"]}]
        result = self.app.dispatch("amend-review-batch",
                                   {"batch_no": batch["batch_no"], "roster": broken})[0]
        self.assertEqual(result["state"], "halted")
        self.assertIn("unsigned_people", result["gap"])
        self.assertEqual(result["gap"]["redeemed_tickets"], [ann["ticket_no"]])
        ben = next(t for t in result["tickets"] if t["person"] == "ben")
        with self.assertRaises(ServiceError) as failed:
            self.app.dispatch("redeem-review-ticket",
                              {"ticket_no": ben["ticket_no"], "chosen_slot": "pm"})
        self.assertEqual(failed.exception.code, "batch_halted")
        # 缺口里按已签票号仍能查到当时承诺与已兑安排。
        detail = self.app.dispatch("inspect-review-ticket",
                                   {"ticket_no": ann["ticket_no"]})[0]
        self.assertEqual(detail["promised_options"], [cases[0]])
        self.assertEqual(detail["assigned_case"], cases[0])

    def test_signed_person_availability_cannot_be_corrected(self):
        cases, roster, slots, batch = self._three_case_batch()
        ann = next(t for t in batch["tickets"] if t["person"] == "ann")
        self.app.dispatch("redeem-review-ticket",
                          {"ticket_no": ann["ticket_no"], "chosen_case": cases[0]})
        tampered = [{**roster[0], "available_slots": ["pm"]}, dict(roster[1]), dict(roster[2])]
        result = self.app.dispatch("amend-review-batch",
                                   {"batch_no": batch["batch_no"], "roster": tampered})[0]
        kept = next(t for t in result["tickets"] if t["person"] == "ann")
        self.assertEqual(kept["state"], "redeemed")
        stored = self.app.dispatch("inspect-review-batch",
                                   {"batch_no": batch["batch_no"]})[0]
        ann_row = next(row for row in stored["roster"] if row["person"] == "ann")
        self.assertEqual(ann_row["available_slots"], ["am", "pm"])


class LookupPerformanceTests(ReviewWorkbench):
    def test_per_shift_case_lookup_stays_under_p95_budget(self):
        tanks = [f"T{k}" for k in range(5)]
        shifts = 120
        for shift in range(1, shifts + 1):
            observed = 8 if shift == 60 else 10  # 中途结案再开，制造多案号
            for tank in tanks:
                self.sheet(f"{tank}-{shift}", tank, shift, observed)
        timings = []
        for shift in range(1, shifts + 1):
            start = time.perf_counter()
            self.app.dispatch("find-handover-case", {"tank": tanks[0], "shift_no": shift})
            timings.append((time.perf_counter() - start) * 1000)
        timings.sort()
        p95 = timings[round(0.95 * len(timings)) - 1]
        self.assertLess(p95, P95_LOOKUP_BUDGET_MS)


if __name__ == "__main__":
    unittest.main()
