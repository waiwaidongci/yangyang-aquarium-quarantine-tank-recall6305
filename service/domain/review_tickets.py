"""Pure matching logic for review tickets.

The foreman hands out one ticket per open review case. Three ticket shapes exist:

* ``tank_choice`` – the holder picks one of the listed cases on arrival; the duty
  office then fixes a slot for the chosen case.
* ``slot_choice`` – the holder picks one of the listed slots on arrival; the duty
  office then fixes a case.
* ``flex`` – the holder reports after every self-choice ticket is redeemed and the
  office names both a case and a slot.

A printed ticket bundle must be redeemable for **every** arrival order and every
pick made on a self-choice ticket. The adversarial game in :func:`robust` captures
that guarantee, while :func:`issue_bundle` searches for the deterministic bundle
that keeps the most self-choice rights, breaking ties in a fixed order so the
handover book itself decides who keeps the slack.

Nothing in this module touches the database.
"""
from itertools import combinations

FLEX = "flex"
TANK_CHOICE = "tank_choice"
SLOT_CHOICE = "slot_choice"
TICKET_TYPES = (FLEX, TANK_CHOICE, SLOT_CHOICE)
MAX_BATCH = 10


def bipartite_complete(people, targets, eligible):
    """Return a person -> target perfect matching or None."""
    people = tuple(sorted(people))
    order = sorted(people, key=lambda person: (len(eligible[person]), person))
    chosen = {}
    taken = set()

    def search(offset):
        if offset == len(order):
            return True
        person = order[offset]
        for target in sorted(eligible[person]):
            if target in taken:
                continue
            chosen[person] = target
            taken.add(target)
            if search(offset + 1):
                return True
            taken.discard(target)
        chosen.pop(person, None)
        return False

    return chosen if search(0) else None


def slot_assignment_feasible(people, slots, slot_capacity, can_slot, fixed_slots=None):
    """Can every person receive one slot while per-slot capacities hold?"""
    remaining = dict(slot_capacity)
    fixed_slots = fixed_slots or {}
    for slot in fixed_slots.values():
        remaining[slot] -= 1
        if remaining[slot] < 0:
            return False
    pending = [person for person in sorted(people) if person not in fixed_slots]
    order = sorted(pending, key=lambda person: (len(can_slot[person]), person))

    def search(offset):
        if offset == len(order):
            return True
        person = order[offset]
        for slot in sorted(slots, key=lambda name: (remaining[name], name)):
            if remaining[slot] == 0 or slot not in can_slot[person]:
                continue
            remaining[slot] -= 1
            if search(offset + 1):
                return True
            remaining[slot] += 1
        return False

    return search(0)


def robust(tickets, cases, slots, people, can_case, can_slot, slot_capacity,
           redeemed_cases=None, redeemed_slots=None, memo=None):
    """True if every self-choice redemption sequence still leads to full coverage.

    ``tickets`` maps a person to ``(type, options)``; flex options are ignored.
    ``redeemed_cases`` / ``redeemed_slots`` seed already-fixed assignments from
    separately signed tickets: their holders and targets leave the open sets
    before the game starts, and their seats stay occupied. A shared ``memo``
    dictionary lets repeated checks over the same eligibility world reuse work.
    """
    redeemed_cases = dict(redeemed_cases or {})
    redeemed_slots = dict(redeemed_slots or {})
    if set(redeemed_cases) != set(redeemed_slots):
        return False
    slots = tuple(sorted(slots))
    capacity = dict(slot_capacity)
    open_cases = set(cases) - set(redeemed_cases.values())
    for slot in redeemed_slots.values():
        capacity[slot] -= 1
        if capacity[slot] < 0:
            return False
    open_people = frozenset(people) - set(redeemed_cases)
    memo = {} if memo is None else memo

    def leaf_ok(pending, cases_left, caps):
        # Only flex holders remain: the office must be able to complete both dims.
        return (
            bipartite_complete(sorted(pending), cases_left, can_case) is not None
            and slot_assignment_feasible(sorted(pending), slots, caps, can_slot)
        )

    def win(pending, cases_left, caps):
        key = (tuple(sorted(pending)), tuple(sorted(cases_left)),
               tuple(caps[slot] for slot in slots))
        if key in memo:
            return memo[key]
        choosers = sorted(person for person in pending if tickets[person][0] != FLEX)
        if not choosers:
            memo[key] = leaf_ok(pending, cases_left, caps)
            return memo[key]
        # No arrival order between self-choice tickets: the adversary picks who
        # comes next, so every remaining chooser must survive in every position.
        for person in choosers:
            ticket_type, options = tickets[person]
            rest = frozenset(pending) - {person}
            if ticket_type == TANK_CHOICE:
                # Every option printed on the ticket must still be open when the
                # holder arrives: an option consumed by an earlier office answer
                # would make the printed ticket unredeemable as printed.
                if any(case not in cases_left for case in options):
                    memo[key] = False
                    return False
                for case in options:
                    # Office answers with a slot; one slot keeping the remainder
                    # winnable is enough.
                    answered = False
                    for slot in slots:
                        if caps[slot] == 0 or slot not in can_slot[person]:
                            continue
                        caps_next = dict(caps)
                        caps_next[slot] -= 1
                        if win(rest, cases_left - {case}, caps_next):
                            answered = True
                            break
                    if not answered:
                        memo[key] = False
                        return False
            else:
                # Every printed slot must still hold a free seat on arrival.
                if any(caps[slot] == 0 for slot in options):
                    memo[key] = False
                    return False
                for slot in options:
                    caps_next = dict(caps)
                    caps_next[slot] -= 1
                    # Office answers with a case whose remainder stays winnable.
                    answered = False
                    for case in sorted(cases_left):
                        if case not in can_case[person]:
                            continue
                        if win(rest, cases_left - {case}, caps_next):
                            answered = True
                            break
                    if not answered:
                        memo[key] = False
                        return False
        memo[key] = True
        return True

    return win(open_people, open_cases, capacity)


def deterministic_completion(cases, slots, slot_capacity, can_case, can_slot,
                             flex_people, fixed_cases, fixed_slots):
    """Office assignment for flex holders after all self-choice picks are fixed.

    Flex people report one by one; each receives the lexicographically smallest
    case/slot pair under which everyone still pending can be covered.
    """
    slots = tuple(sorted(slots))
    result_cases = dict(fixed_cases)
    result_slots = dict(fixed_slots)
    remaining_cases = set(cases) - set(result_cases.values())
    capacity = dict(slot_capacity)
    # Seats already occupied by signed tickets stay occupied.
    for slot in fixed_slots.values():
        capacity[slot] -= 1
        if capacity[slot] < 0:
            return None
    for person in sorted(flex_people):
        placed = False
        for case in sorted(remaining_cases):
            if case not in can_case[person]:
                continue
            for slot in slots:
                if capacity[slot] == 0 or slot not in can_slot[person]:
                    continue
                pending = [other for other in sorted(flex_people)
                           if other not in result_cases and other != person]
                trial_cases = result_cases | {person: case}
                if bipartite_complete(pending, remaining_cases - {case}, can_case) is None:
                    continue
                # capacity already counts fixed and earlier seats; reserve this
                # trial slot before checking the still-pending people.
                trial_capacity = dict(capacity)
                trial_capacity[slot] -= 1
                if not slot_assignment_feasible(pending, slots, trial_capacity, can_slot):
                    continue
                result_cases, result_slots = trial_cases, result_slots | {person: slot}
                remaining_cases.discard(case)
                capacity = trial_capacity
                placed = True
                break
            if placed:
                break
        if not placed:
            return None
    return result_cases, result_slots


def _option_subsets(options, wanted):
    for subset in combinations(sorted(options), wanted):
        yield tuple(subset)


def issue_bundle(cases, slots, people, can_case, can_slot, slot_capacity, preferences,
                 redeemed_cases=None, redeemed_slots=None, option_count=2):
    """Deterministically build the robust ticket bundle, or return None.

    ``preferences[person]`` is the ordered list of acceptable ticket types, most
    wanted first. Self-choice tickets carry the requested number of selectable
    options (fewer only when eligibility does not offer that many).

    The search tries each person's earliest listed preference first, so the result
    maximises self-choice rights in a fixed order: nobody who could hold a
    self-choice ticket of a type they asked for is put on flex while every other
    printed choice stays intact. Flex-only feasibility is the floor: when no
    robust bundle covers every case, the batch cannot be issued at all.
    """
    cases, slots = set(cases), tuple(sorted(slots))
    people = tuple(sorted(people))
    if not (len(people) == len(cases) and 0 < len(people) <= MAX_BATCH):
        return None
    if any(person not in can_case or person not in can_slot for person in people):
        return None
    if any(not can_case[person] or not can_slot[person] for person in people):
        return None
    if any(slot_capacity[slot] <= 0 for slot in slots):
        return None
    seed_cases, seed_slots = redeemed_cases or {}, redeemed_slots or {}
    if not robust({person: (FLEX, ()) for person in people}, cases, slots, people,
                  can_case, can_slot, slot_capacity, seed_cases, seed_slots):
        return None

    def viable(tickets):
        # Everyone without a printed choice yet is treated as flex; the partial
        # bundle is viable exactly when the fixed choices stay jointly robust.
        full = {person: tickets.get(person, (FLEX, ())) for person in people}
        return robust(full, cases, slots, people,
                      can_case, can_slot, slot_capacity, seed_cases, seed_slots)

    def search(remaining, tickets):
        if not remaining:
            return dict(tickets)
        person = remaining[0]
        for ticket_type in preferences[person]:
            if ticket_type == FLEX:
                candidate = dict(tickets)
                candidate[person] = (FLEX, ())
                answer = search(remaining[1:], candidate)
                if answer is not None:
                    return answer
                continue
            pool = can_case[person] if ticket_type == TANK_CHOICE else can_slot[person]
            for subset in _option_subsets(pool, min(option_count, len(pool))):
                candidate = dict(tickets)
                candidate[person] = (ticket_type, subset)
                # One robustness check per distinct partial bundle; deeper
                # feasibility is decided when later people get their tickets.
                if not viable(candidate):
                    continue
                answer = search(remaining[1:], candidate)
                if answer is not None:
                    return answer
        return None

    return search(people, {})
