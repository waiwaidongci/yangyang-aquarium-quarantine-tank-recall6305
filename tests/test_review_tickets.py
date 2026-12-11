"""Adversarial guarantees for the robust review-ticket bundle game."""
from itertools import product
import unittest

from service.domain import review_tickets as rt


def world(cases, slots, people, caps=None):
    caps = caps or {slot: 1 for slot in slots}
    can_case = {person: set(cases) for person in people}
    can_slot = {person: set(slots) for person in people}
    return can_case, can_slot, caps


class RobustGameTests(unittest.TestCase):
    def test_flex_only_bundle_is_robust(self):
        cases, slots, people = ["C1", "C2"], ["am", "pm"], ["a", "b"]
        can_case, can_slot, caps = world(cases, slots, people)
        tickets = {person: (rt.FLEX, ()) for person in people}
        self.assertTrue(rt.robust(tickets, cases, slots, people, can_case, can_slot, caps))

    def test_two_self_choice_tickets_over_two_cases_cannot_both_keep_options(self):
        # 甲乙两案两人，每人都想自选：票上印的每个选项到场时都必须还在，
        # 任意一人先选都会吃掉另一人票上的一个选项，故双自选不稳健。
        cases, slots, people = ["C1", "C2"], ["am", "pm"], ["jia", "yi"]
        can_case, can_slot, caps = world(cases, slots, people)
        tickets = {
            "jia": (rt.TANK_CHOICE, ("C1", "C2")),
            "yi": (rt.SLOT_CHOICE, ("am", "pm")),
        }
        self.assertFalse(rt.robust(tickets, cases, slots, people, can_case, can_slot, caps))

    def test_tank_choice_with_flex_partner_is_robust(self):
        cases, slots, people = ["C1", "C2"], ["am", "pm"], ["jia", "yi"]
        can_case, can_slot, caps = world(cases, slots, people)
        tickets = {"jia": (rt.TANK_CHOICE, ("C1", "C2")), "yi": (rt.FLEX, ())}
        self.assertTrue(rt.robust(tickets, cases, slots, people, can_case, can_slot, caps))

    def test_slot_choice_with_flex_partner_is_robust(self):
        cases, slots, people = ["C1", "C2"], ["am", "pm"], ["jia", "yi"]
        can_case, can_slot, caps = world(cases, slots, people)
        tickets = {"jia": (rt.FLEX, ()), "yi": (rt.SLOT_CHOICE, ("am", "pm"))}
        self.assertTrue(rt.robust(tickets, cases, slots, people, can_case, can_slot, caps))

    def test_printed_option_consumed_by_earlier_answer_breaks_guarantee(self):
        # 两张挑缸票共享同一个案号：先到者选走后，后到者票上的选项消失。
        cases, slots, people = ["C1", "C2"], ["am", "pm"], ["a", "b"]
        can_case, can_slot, caps = world(cases, slots, people)
        tickets = {
            "a": (rt.TANK_CHOICE, ("C1", "C2")),
            "b": (rt.TANK_CHOICE, ("C1",)),
        }
        self.assertFalse(rt.robust(tickets, cases, slots, people, can_case, can_slot, caps))

    def test_capacity_overflow_marks_flex_floor_infeasible(self):
        cases, slots, people = ["C1", "C2"], ["am"], ["a", "b"]
        can_case, can_slot, _ = world(cases, slots, people)
        caps = {"am": 1}
        tickets = {person: (rt.FLEX, ()) for person in people}
        self.assertFalse(rt.robust(tickets, cases, slots, people, can_case, can_slot, caps))

    def test_redeemed_seeds_hold_their_seats(self):
        cases, slots, people = ["C1", "C2", "C3"], ["am", "pm"], ["a", "b", "c"]
        can_case, can_slot, caps = world(cases, slots, people, {"am": 2, "pm": 1})
        tickets = {"b": (rt.FLEX, ()), "c": (rt.FLEX, ())}
        ok = rt.robust(tickets, cases, slots, people, can_case, can_slot, caps,
                       redeemed_cases={"a": "C1"}, redeemed_slots={"a": "am"})
        self.assertTrue(ok)
        # 同一时段名额被已签收者占满后，剩余的人无法再进。
        overflow = rt.robust(tickets, cases, slots, people, can_case, can_slot,
                             {"am": 1, "pm": 1},
                             redeemed_cases={"a": "C1"}, redeemed_slots={"a": "am"})
        self.assertFalse(overflow)

    def test_mismatched_redeemed_maps_rejected(self):
        cases, slots, people = ["C1"], ["am"], ["a"]
        can_case, can_slot, caps = world(cases, slots, people)
        self.assertFalse(rt.robust({}, cases, slots, people, can_case, can_slot, caps,
                                   redeemed_cases={"a": "C1"}, redeemed_slots={}))


class IssueBundleTests(unittest.TestCase):
    def _prefs(self, people, ordering):
        return {person: list(ordering) for person in people}

    def test_bundle_keeps_tank_choice_over_slot_choice_when_only_one_fits(self):
        cases, slots, people = ["C1", "C2"], ["am", "pm"], ["jia", "yi"]
        can_case, can_slot, caps = world(cases, slots, people)
        prefs = {
            "jia": [rt.TANK_CHOICE, rt.FLEX],
            "yi": [rt.SLOT_CHOICE, rt.FLEX],
        }
        bundle = rt.issue_bundle(cases, slots, people, can_case, can_slot, caps, prefs)
        self.assertEqual(bundle["jia"][0], rt.TANK_CHOICE)
        self.assertEqual(bundle["yi"][0], rt.FLEX)

    def test_bundle_leaves_slack_to_slot_choice_when_roster_order_names_it_first(self):
        cases, slots = ["C1", "C2"], ["am", "pm"]
        people = ["a-yi", "b-jia"]
        can_case, can_slot, caps = world(cases, slots, people)
        prefs = {
            "a-yi": [rt.SLOT_CHOICE, rt.FLEX],
            "b-jia": [rt.TANK_CHOICE, rt.FLEX],
        }
        bundle = rt.issue_bundle(cases, slots, people, can_case, can_slot, caps, prefs)
        self.assertEqual(bundle["a-yi"][0], rt.SLOT_CHOICE)
        self.assertEqual(bundle["b-jia"][0], rt.FLEX)

    def test_tank_choice_holder_is_not_paid_off_with_slot_choice(self):
        # 只报挑缸与机动的人，在拿不到挑缸时只能拿机动，不能被塞挑时段票。
        cases, slots, people = ["C1", "C2"], ["am", "pm"], ["a", "b"]
        can_case, can_slot, caps = world(cases, slots, people)
        prefs = {"a": [rt.TANK_CHOICE, rt.FLEX], "b": [rt.SLOT_CHOICE, rt.FLEX]}
        bundle = rt.issue_bundle(cases, slots, people, can_case, can_slot, caps, prefs)
        self.assertNotEqual(bundle["a"][0], rt.SLOT_CHOICE)

    def test_no_combination_covers_batch_returns_none(self):
        # 只有一个时段名额却有两案，任何票样组合都办不齐。
        cases, slots, people = ["C1", "C2"], ["am"], ["a", "b"]
        can_case, can_slot, _ = world(cases, slots, people)
        caps = {"am": 1}
        prefs = self._prefs(people, rt.TICKET_TYPES)
        self.assertIsNone(rt.issue_bundle(cases, slots, people, can_case, can_slot, caps, prefs))

    def test_eligibility_gap_returns_none(self):
        cases, slots, people = ["C1", "C2"], ["am", "pm"], ["a", "b"]
        can_case, can_slot, caps = world(cases, slots, people)
        can_case["a"] = {"C1"}
        can_case["b"] = {"C1"}  # 没人能办 C2
        prefs = self._prefs(people, rt.TICKET_TYPES)
        self.assertIsNone(rt.issue_bundle(cases, slots, people, can_case, can_slot, caps, prefs))

    def test_options_shrink_to_eligibility(self):
        cases, slots, people = ["C1", "C2", "C3"], ["am", "pm"], ["a", "b", "c"]
        can_case, can_slot, caps = world(cases, slots, people, {"am": 2, "pm": 1})
        can_case["a"] = {"C1"}
        prefs = {person: [rt.TANK_CHOICE, rt.SLOT_CHOICE, rt.FLEX] for person in people}
        bundle = rt.issue_bundle(cases, slots, people, can_case, can_slot, caps, prefs)
        self.assertEqual(bundle["a"], (rt.TANK_CHOICE, ("C1",)))

    def test_reject_batches_wrong_size(self):
        cases, slots, people = ["C1"], ["am"], ["a", "b"]
        can_case, can_slot, caps = world(cases, slots, people)
        prefs = self._prefs(people, rt.TICKET_TYPES)
        self.assertIsNone(rt.issue_bundle(cases, slots, people, can_case, can_slot, caps, prefs))


class CompletionTests(unittest.TestCase):
    def test_flex_completion_respects_fixed_seats_and_cases(self):
        cases, slots = ["C1", "C2"], ["am", "pm"]
        can_case = {"x": {"C1", "C2"}, "y": {"C1", "C2"}}
        can_slot = {"x": {"am", "pm"}, "y": {"am", "pm"}}
        caps = {"am": 1, "pm": 1}
        result = rt.deterministic_completion(
            cases, slots, caps, can_case, can_slot, ["y"],
            fixed_cases={"x": "C1"}, fixed_slots={"x": "am"})
        self.assertEqual(result, ({"x": "C1", "y": "C2"}, {"x": "am", "y": "pm"}))

    def test_oversubscribed_fixed_seat_fails(self):
        result = rt.deterministic_completion(
            ["C1"], ["am"], {"am": 1},
            {"x": {"C1"}}, {"x": {"am"}}, [],
            fixed_cases={"x": "C1"}, fixed_slots={"x": "am"})
        # 没有剩余的人时，固定映射本身仍作为结果返回（容量恰好满足）。
        self.assertIsNotNone(result)
        broken = rt.deterministic_completion(
            ["C1", "C2"], ["am"], {"am": 1},
            {"x": {"C1"}, "y": {"C2"}}, {"x": {"am"}, "y": {"am"}}, ["y"],
            fixed_cases={"x": "C1"}, fixed_slots={"x": "am"})
        self.assertIsNone(broken)


class BruteForceOracleTests(unittest.TestCase):
    def _brute_robust(self, tickets, cases, slots, people, can_case, can_slot, caps):
        """Exhaustive oracle: every chooser order, every printed pick, with the
        office free to choose any answer that still permits full completion."""
        choosers = [p for p in people if tickets[p][0] != rt.FLEX]
        flex = [p for p in people if tickets[p][0] == rt.FLEX]

        def completable(pending, cases_left, capacity):
            if len(pending) != len(cases_left):
                return False
            return (rt.bipartite_complete(sorted(pending), cases_left, can_case) is not None
                    and rt.slot_assignment_feasible(sorted(pending), sorted(slots),
                                                     capacity, can_slot))

        def survive(pending, cases_left, capacity):
            active_choosers = [p for p in pending if tickets[p][0] != rt.FLEX]
            if not active_choosers:
                return completable(pending, cases_left, capacity)
            for person in active_choosers:
                kind, options = tickets[person]
                rest = [p for p in pending if p != person]
                if kind == rt.TANK_CHOICE:
                    if any(o not in cases_left for o in options):
                        return False
                    for case in options:
                        if not any(
                            capacity[slot] > 0 and slot in can_slot[person]
                            and survive(rest, cases_left - {case},
                                        {**capacity, slot: capacity[slot] - 1})
                            for slot in slots
                        ):
                            return False
                else:
                    if any(capacity[slot] == 0 for slot in options):
                        return False
                    for slot in options:
                        next_caps = {**capacity, slot: capacity[slot] - 1}
                        if not any(
                            case in can_case[person]
                            and survive(rest, cases_left - {case}, next_caps)
                            for case in cases_left
                        ):
                            return False
            return True

        return survive(people, set(cases), dict(caps))

    def test_game_matches_exhaustive_oracle_on_small_worlds(self):
        cases = ["C1", "C2", "C3"]
        slots = ["am", "pm"]
        people = ["a", "b", "c"]
        caps_choices = [{"am": 2, "pm": 1}, {"am": 1, "pm": 2}]
        shapes = [rt.FLEX, rt.TANK_CHOICE, rt.SLOT_CHOICE]
        checked = 0
        for shape_combo in product(shapes, repeat=3):
            tickets = {}
            for person, shape in zip(people, shape_combo):
                if shape == rt.FLEX:
                    tickets[person] = (rt.FLEX, ())
                elif shape == rt.TANK_CHOICE:
                    tickets[person] = (rt.TANK_CHOICE, tuple(cases[:2]))
                else:
                    tickets[person] = (rt.SLOT_CHOICE, tuple(slots))
            for caps in caps_choices:
                can_case = {p: set(cases) for p in people}
                can_slot = {p: set(slots) for p in people}
                expected = self._brute_robust(tickets, cases, slots, people,
                                              can_case, can_slot, caps)
                actual = rt.robust(tickets, cases, slots, people,
                                   can_case, can_slot, caps)
                self.assertEqual(actual, expected, (tickets, caps))
                checked += 1
        self.assertGreater(checked, 40)


if __name__ == "__main__":
    unittest.main()
