"""Anomaly handover book and review ticket batches for tank patrols.

A tank holds at most ``limit`` fish. A single over-limit patrol sheet is recorded
as a suspected anomaly; the next sheet for the same tank is the confirming shift:
the suspected case closes and a review case opens. While over-limit sheets keep
arriving, even one per shift on a fresh patrol form, the same review case number
stays open and every issued ticket still points at it. A sheet back within the
limit closes the review case, and a later over-limit spell opens a new number.

Review tickets are printed per batch by the foreman. The robust bundle logic
lives in :mod:`service.domain.review_tickets`; this module owns storage, the
split sign-off flow and the correction rules.
"""
import json

from ..codec import encode
from ..errors import ServiceError
from . import inventory as inputs
from . import review_tickets as rt

DEFAULT_LIMIT = 8

# Handover ledger entry kinds
KIND_SUSPECT = "suspect_opened"
KIND_TRANSFER = "review_transfer"
KIND_CLOSED = "review_closed"
KIND_NORMAL = "within_limit"

# Batch / ticket states
BATCH_ISSUED = "issued"
BATCH_HALTED = "halted"
TICKET_PENDING = "pending"
TICKET_REDEEMED = "redeemed"


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS patrol_sheets (
            sheet_id TEXT PRIMARY KEY, tank TEXT NOT NULL, shift_no INTEGER NOT NULL,
            observed INTEGER NOT NULL, limit_count INTEGER NOT NULL, over_limit INTEGER NOT NULL,
            recorded_at INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS patrol_tank_shift ON patrol_sheets(tank, shift_no)
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS handover_entries (
            entry_no INTEGER PRIMARY KEY AUTOINCREMENT,
            tank TEXT NOT NULL, shift_no INTEGER NOT NULL, sheet_id TEXT NOT NULL,
            entry_kind TEXT NOT NULL, review_case_no TEXT, suspect_no TEXT,
            suspect_consumed INTEGER NOT NULL DEFAULT 0, observed INTEGER NOT NULL,
            limit_count INTEGER NOT NULL, at INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS handover_tank_shift ON handover_entries(tank, shift_no)
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS handover_case ON handover_entries(review_case_no)
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS review_cases (
            case_no TEXT PRIMARY KEY, tank TEXT NOT NULL,
            opened_shift INTEGER NOT NULL, closed_shift INTEGER,
            status TEXT NOT NULL, opened_suspect_no TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS review_cases_tank ON review_cases(tank, opened_shift)
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS review_batches (
            batch_no TEXT PRIMARY KEY, created_at INTEGER NOT NULL, state TEXT NOT NULL,
            cases TEXT NOT NULL, slots TEXT NOT NULL, roster TEXT NOT NULL,
            preferences TEXT NOT NULL, gap TEXT
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS review_tickets (
            ticket_no TEXT PRIMARY KEY, batch_no TEXT NOT NULL, seq INTEGER NOT NULL,
            person TEXT NOT NULL, ticket_type TEXT NOT NULL, options TEXT NOT NULL,
            state TEXT NOT NULL, chosen_case TEXT, chosen_slot TEXT,
            assigned_case TEXT, assigned_slot TEXT,
            UNIQUE(batch_no, seq), UNIQUE(batch_no, person)
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS review_tickets_batch ON review_tickets(batch_no, ticket_no)
    """)


# --------------------------------------------------------------------------- #
# Patrol sheets and the handover book
# --------------------------------------------------------------------------- #

def _latest_sheet(db, tank):
    return db.execute(
        "SELECT * FROM patrol_sheets WHERE tank=? ORDER BY shift_no DESC LIMIT 1", (tank,)
    ).fetchone()


def _open_case(db, tank):
    return db.execute(
        "SELECT * FROM review_cases WHERE tank=? AND status='open' ORDER BY opened_shift DESC LIMIT 1",
        (tank,),
    ).fetchone()


def _pending_suspect(db, tank):
    return db.execute("""
        SELECT * FROM handover_entries WHERE tank=? AND entry_kind=? AND suspect_consumed=0
        ORDER BY shift_no DESC LIMIT 1
    """, (tank, KIND_SUSPECT)).fetchone()


def _next_case_no(db):
    count = db.execute("SELECT count(*) FROM review_cases").fetchone()[0]
    return f"RC-{count + 1:04d}"


def _next_suspect_no(db):
    count = db.execute(
        "SELECT count(*) FROM handover_entries WHERE suspect_no IS NOT NULL"
    ).fetchone()[0]
    return f"SX-{count + 1:04d}"


def _next_batch_no(db):
    count = db.execute("SELECT count(*) FROM review_batches").fetchone()[0]
    return f"RB-{count + 1:04d}"


def record_sheet(db, data):
    inputs.fields(data, ("sheet_id", "tank", "shift_no", "observed", "recorded_at"), ("limit",))
    sheet_id = inputs.token(data["sheet_id"], "sheet_id")
    tank = inputs.token(data["tank"], "tank")
    shift_no = inputs.number(data["shift_no"], "shift_no", 1, 2**62)
    observed = inputs.number(data["observed"], "observed", 0, 1_000_000)
    limit = inputs.number(data.get("limit", DEFAULT_LIMIT), "limit", 1, 1_000_000)
    at = inputs.timestamp(data["recorded_at"], "recorded_at")
    previous = db.execute("SELECT * FROM patrol_sheets WHERE sheet_id=?", (sheet_id,)).fetchone()
    if previous:
        if (previous["tank"], previous["shift_no"], previous["observed"], previous["limit_count"]) != (
            tank, shift_no, observed, limit
        ):
            raise ServiceError(409, "sheet_conflict", "Sheet identifier already names different patrol data")
        entry = db.execute(
            "SELECT entry_kind FROM handover_entries WHERE tank=? AND shift_no=?",
            (previous["tank"], previous["shift_no"])).fetchone()
        return _sheet_response(db, previous, [entry["entry_kind"]] if entry else [])
    last = _latest_sheet(db, tank)
    if last and shift_no <= last["shift_no"]:
        raise ServiceError(409, "shift_order", "Patrol shifts for a tank must arrive in order")
    over_limit = observed > limit
    db.execute("INSERT INTO patrol_sheets VALUES (?, ?, ?, ?, ?, ?, ?)",
               (sheet_id, tank, shift_no, observed, limit, int(over_limit), at))
    events = []
    if over_limit:
        open_case = _open_case(db, tank)
        if open_case is not None:
            # The review case stays open across every over-limit shift, even when
            # each shift arrives on a fresh patrol form.
            db.execute("""
                INSERT INTO handover_entries
                    (tank, shift_no, sheet_id, entry_kind, review_case_no, suspect_no,
                     observed, limit_count, at)
                VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?)
            """, (tank, shift_no, sheet_id, KIND_TRANSFER, open_case["case_no"],
                  observed, limit, at))
            events.append(KIND_TRANSFER)
            return _sheet_response(db, _latest_sheet(db, tank), events)
        suspect = _pending_suspect(db, tank)
        if suspect is None:
            suspect_no = _next_suspect_no(db)
            db.execute("""
                INSERT INTO handover_entries
                    (tank, shift_no, sheet_id, entry_kind, review_case_no, suspect_no,
                     suspect_consumed, observed, limit_count, at)
                VALUES (?, ?, ?, ?, NULL, ?, 0, ?, ?, ?)
            """, (tank, shift_no, sheet_id, KIND_SUSPECT, suspect_no, observed, limit, at))
            events.append(KIND_SUSPECT)
        else:
            # Second consecutive over-limit shift: close the suspected case, open
            # one review case. A fresh patrol form only swaps the ledger entry.
            case_no = _next_case_no(db)
            db.execute(
                "UPDATE handover_entries SET suspect_consumed=1 WHERE entry_no=?",
                (suspect["entry_no"],))
            db.execute("""
                INSERT INTO review_cases VALUES (?, ?, ?, NULL, 'open', ?)
            """, (case_no, tank, shift_no, suspect["suspect_no"]))
            db.execute("""
                INSERT INTO handover_entries
                    (tank, shift_no, sheet_id, entry_kind, review_case_no, suspect_no,
                     suspect_consumed, observed, limit_count, at)
                VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
            """, (tank, shift_no, sheet_id, KIND_TRANSFER, case_no,
                  suspect["suspect_no"], observed, limit, at))
            events.append(KIND_TRANSFER)
    else:
        open_case = _open_case(db, tank)
        if open_case is not None:
            db.execute(
                "UPDATE review_cases SET status='closed', closed_shift=? WHERE case_no=?",
                (shift_no, open_case["case_no"]),
            )
            db.execute("""
                INSERT INTO handover_entries
                    (tank, shift_no, sheet_id, entry_kind, review_case_no, suspect_no,
                     suspect_consumed, observed, limit_count, at)
                VALUES (?, ?, ?, ?, ?, NULL, 0, ?, ?, ?)
            """, (tank, shift_no, sheet_id, KIND_CLOSED, open_case["case_no"],
                  observed, limit, at))
            events.append(KIND_CLOSED)
        else:
            db.execute("""
                INSERT INTO handover_entries
                    (tank, shift_no, sheet_id, entry_kind, review_case_no, suspect_no,
                     suspect_consumed, observed, limit_count, at)
                VALUES (?, ?, ?, ?, NULL, NULL, 0, ?, ?, ?)
            """, (tank, shift_no, sheet_id, KIND_NORMAL, observed, limit, at))
            events.append(KIND_NORMAL)
    return _sheet_response(db, _latest_sheet(db, tank), events)


def _sheet_response(db, sheet, events=None):
    events = events or []
    entry = db.execute(
        "SELECT * FROM handover_entries WHERE tank=? AND shift_no=?",
        (sheet["tank"], sheet["shift_no"]),
    ).fetchone()
    case_no = entry["review_case_no"] if entry else None
    open_case = _open_case(db, sheet["tank"])
    return {
        "sheet_id": sheet["sheet_id"], "tank": sheet["tank"], "shift_no": sheet["shift_no"],
        "observed": sheet["observed"], "limit": sheet["limit_count"],
        "over_limit": bool(sheet["over_limit"]), "ledger_events": events,
        "review_case_no": case_no,
        "open_case_no": open_case["case_no"] if open_case else None,
    }


def find_case(db, data):
    inputs.fields(data, ("tank", "shift_no"),)
    tank = inputs.token(data["tank"], "tank")
    shift_no = inputs.number(data["shift_no"], "shift_no", 1, 2**62)
    entry = db.execute("""
        SELECT * FROM handover_entries WHERE tank=? AND shift_no<=?
        ORDER BY shift_no DESC, entry_no DESC LIMIT 1
    """, (tank, shift_no)).fetchone()
    if entry is None:
        raise ServiceError(404, "handover_unknown", "No patrol sheet covers that tank and shift")
    if entry["review_case_no"] is None:
        return {"tank": tank, "shift_no": shift_no, "review_case_no": None,
                "suspect_no": entry["suspect_no"], "entry_kind": entry["entry_kind"],
                "status": "suspect" if entry["suspect_no"] else "within_limit"}
    case = db.execute("SELECT * FROM review_cases WHERE case_no=?",
                      (entry["review_case_no"],)).fetchone()
    return {"tank": tank, "shift_no": shift_no, "review_case_no": case["case_no"],
            "suspect_no": None, "entry_kind": entry["entry_kind"],
            "status": case["status"], "opened_shift": case["opened_shift"],
            "closed_shift": case["closed_shift"]}


def list_open_cases(db, data):
    inputs.fields(data, (), ("tank", "limit"))
    limit = inputs.number(data.get("limit", 30), "limit", 1, 100)
    tank = inputs.token(data["tank"], "tank") if "tank" in data else None
    rows = db.execute("""
        SELECT * FROM review_cases WHERE status='open'
        AND (? IS NULL OR tank=?) ORDER BY opened_shift, case_no LIMIT ?
    """, (tank, tank, limit))
    return {"open_cases": [dict(row) for row in rows]}


def ledger_history(db, data):
    inputs.fields(data, ("tank",), ("limit",))
    tank = inputs.token(data["tank"], "tank")
    limit = inputs.number(data.get("limit", 30), "limit", 1, 200)
    rows = db.execute("""
        SELECT shift_no, sheet_id, entry_kind, review_case_no, suspect_no, observed, limit_count, at
        FROM handover_entries WHERE tank=? ORDER BY shift_no DESC, entry_no DESC LIMIT ?
    """, (tank, limit))
    return {"tank": tank, "entries": [dict(row) for row in rows]}


# --------------------------------------------------------------------------- #
# Review ticket batches
# --------------------------------------------------------------------------- #

def _identifiers(value, name, cap=40):
    """Validate identifier lists without normalising case.

    Tank and slot identifiers must compare exactly against ledger values, unlike
    the generic tag helper which lower-cases catalog groups.
    """
    if not isinstance(value, list) or not 1 <= len(value) <= cap:
        raise ValueError(f"{name} requires a list of at most {cap} identifiers")
    parsed = [inputs.token(entry, name) for entry in value]
    if len(set(parsed)) != len(parsed):
        raise ValueError(f"Duplicate {name}")
    return parsed


def _parse_roster(roster):
    people, can_case, can_slot, preferences = {}, {}, {}, {}
    for row in roster:
        person = inputs.token(row["person"], "person")
        if person in people:
            raise ValueError("Roster identifiers must be distinct")
        _identifiers(row["can_tanks"], "can_tanks")
        slots = _identifiers(row["available_slots"], "available_slots")
        wants = row["ticket_preferences"]
        if not isinstance(wants, list) or not wants or len(wants) > len(rt.TICKET_TYPES):
            raise ValueError("ticket_preferences needs a nonempty list of ticket types")
        if len(set(wants)) != len(wants) or any(kind not in rt.TICKET_TYPES for kind in wants):
            raise ValueError("ticket_preferences contains an unknown or repeated ticket type")
        people[person] = row
        can_case[person] = set()
        can_slot[person] = set(slots)
        preferences[person] = list(wants)
    return people, can_case, can_slot, preferences


def _load_batch(db, batch_no):
    row = db.execute("SELECT * FROM review_batches WHERE batch_no=?", (batch_no,)).fetchone()
    if row is None:
        raise ServiceError(404, "batch_unknown", "No review batch with this identifier")
    return row


def _batch_view(row):
    return {
        "batch_no": row["batch_no"], "state": row["state"], "created_at": row["created_at"],
        "cases": json.loads(row["cases"]), "slots": json.loads(row["slots"]),
        "roster": json.loads(row["roster"]),
        "preferences": json.loads(row["preferences"]),
        "gap": json.loads(row["gap"]) if row["gap"] else None,
    }


def _eligibility(view):
    people, can_case, can_slot, preferences = _parse_roster(view["roster"])
    tank_of_case = {item["case_no"]: item["tank"] for item in view["cases"]}
    for person in people:
        can_case[person] = {case_no for case_no, tank in tank_of_case.items()
                            if tank in set(people[person]["can_tanks"])}
    capacities = {item["slot"]: item["capacity"] for item in view["slots"]}
    return people, can_case, can_slot, preferences, capacities


def open_batch(db, data):
    inputs.fields(data, ("created_at", "cases", "slots", "roster"), ("option_count",))
    at = inputs.timestamp(data["created_at"], "created_at")
    option_count = inputs.number(data.get("option_count", 2), "option_count", 1, 6)
    if not isinstance(data["cases"], list) or not 1 <= len(data["cases"]) <= rt.MAX_BATCH:
        raise ValueError("A batch needs 1–10 open review cases")
    cases = []
    seen_cases = set()
    for item in data["cases"]:
        inputs.fields(item, ("case_no",))
        case_no = inputs.token(item["case_no"], "case_no")
        if case_no in seen_cases:
            raise ValueError("Batch cases must be distinct")
        seen_cases.add(case_no)
        row = db.execute("SELECT * FROM review_cases WHERE case_no=?", (case_no,)).fetchone()
        if row is None:
            raise ServiceError(404, "case_unknown", f"Review case {case_no} does not exist")
        if row["status"] != "open":
            raise ServiceError(409, "case_closed", f"Review case {case_no} is already closed")
        cases.append({"case_no": case_no, "tank": row["tank"]})
    if not isinstance(data["slots"], list) or not data["slots"]:
        raise ValueError("A batch needs at least one duty slot")
    slots, slot_seen = [], set()
    total_capacity = 0
    for item in data["slots"]:
        inputs.fields(item, ("slot", "capacity"))
        slot = inputs.token(item["slot"], "slot")
        if slot in slot_seen:
            raise ValueError("Slots must be distinct")
        slot_seen.add(slot)
        capacity = inputs.number(item["capacity"], "capacity", 1, rt.MAX_BATCH)
        total_capacity += capacity
        slots.append({"slot": slot, "capacity": capacity})
    if not isinstance(data["roster"], list) or len(data["roster"]) != len(cases):
        raise ValueError("One person on duty per open review case")
    people, can_case, can_slot, preferences = _parse_roster(data["roster"])
    if set(preferences) & set(seen_cases):
        raise ValueError("Person identifiers cannot reuse case numbers")
    tank_of_case = {item["case_no"]: item["tank"] for item in cases}
    declared_slots = {item["slot"] for item in slots}
    declared_tanks = set(tank_of_case.values())
    for person in people:
        unknown_tanks = set(people[person]["can_tanks"]) - declared_tanks
        unknown_slots = set(people[person]["available_slots"]) - declared_slots
        if unknown_tanks:
            raise ValueError(f"can_tanks names tanks absent from the batch cases: {sorted(unknown_tanks)}")
        if unknown_slots:
            raise ValueError(f"available_slots names slots absent from the batch: {sorted(unknown_slots)}")
        can_case[person] = {case_no for case_no, tank in tank_of_case.items()
                            if tank in set(people[person]["can_tanks"])}
    capacities = {item["slot"]: item["capacity"] for item in slots}
    if total_capacity < len(cases):
        return _cannot_issue(cases, slots, data["roster"], "slot_capacity")
    case_ids = [item["case_no"] for item in cases]
    slot_ids = [item["slot"] for item in slots]
    bundle = rt.issue_bundle(
        case_ids, slot_ids, sorted(preferences), can_case, can_slot, capacities,
        preferences, option_count=option_count,
    )
    if bundle is None:
        return _cannot_issue(cases, slots, data["roster"], "no_robust_bundle")
    batch_no = _next_batch_no(db)
    db.execute("""
        INSERT INTO review_batches
            (batch_no, created_at, state, cases, slots, roster, preferences, gap)
        VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
    """, (batch_no, at, BATCH_ISSUED, encode(cases), encode(slots),
          encode(data["roster"]), encode(preferences)))
    for seq, person in enumerate(sorted(bundle), 1):
        ticket_type, options = bundle[person]
        db.execute("""
            INSERT INTO review_tickets
                (ticket_no, batch_no, seq, person, ticket_type, options, state)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (f"{batch_no}-T{seq:02d}", batch_no, seq, person, ticket_type,
              encode(list(options)), TICKET_PENDING))
    return inspect_batch(db, {"batch_no": batch_no})


def _cannot_issue(cases, slots, roster, reason):
    return {"status": "cannot_issue", "reason": reason,
            "cases": cases, "slots": slots, "roster": roster}


def inspect_batch(db, data):
    inputs.fields(data, ("batch_no",))
    row = _load_batch(db, inputs.token(data["batch_no"], "batch_no"))
    view = _batch_view(row)
    tickets = db.execute(
        "SELECT * FROM review_tickets WHERE batch_no=? ORDER BY seq", (row["batch_no"],)
    )
    view["tickets"] = [_ticket_view(ticket) for ticket in tickets]
    view["status"] = row["state"]
    return view


def _ticket_view(row):
    return {
        "ticket_no": row["ticket_no"], "batch_no": row["batch_no"], "seq": row["seq"],
        "person": row["person"], "ticket_type": row["ticket_type"],
        "options": json.loads(row["options"]), "state": row["state"],
        "chosen_case": row["chosen_case"], "chosen_slot": row["chosen_slot"],
        "assigned_case": row["assigned_case"], "assigned_slot": row["assigned_slot"],
    }


def inspect_ticket(db, data):
    inputs.fields(data, ("ticket_no",))
    row = db.execute("SELECT * FROM review_tickets WHERE ticket_no=?",
                     (inputs.token(data["ticket_no"], "ticket_no"),)).fetchone()
    if row is None:
        raise ServiceError(404, "ticket_unknown", "No review ticket with this identifier")
    batch = _load_batch(db, row["batch_no"])
    return _ticket_view(row) | {
        "batch_state": batch["state"],
        "promised_options": json.loads(row["options"]),
    }


def redeem_ticket(db, data):
    inputs.fields(data, ("ticket_no",), ("chosen_case", "chosen_slot"))
    ticket_no = inputs.token(data["ticket_no"], "ticket_no")
    row = db.execute("SELECT * FROM review_tickets WHERE ticket_no=?", (ticket_no,)).fetchone()
    if row is None:
        raise ServiceError(404, "ticket_unknown", "No review ticket with this identifier")
    if row["state"] == TICKET_REDEEMED:
        # A retry of the same redemption returns the first result and never takes
        # a second seat.
        return _ticket_view(row)
    batch = _load_batch(db, row["batch_no"])
    if batch["state"] != BATCH_ISSUED:
        raise ServiceError(409, "batch_halted", "This batch stopped at a sign-off gap")
    view = _batch_view(batch)
    people, can_case, can_slot, preferences, capacities = _eligibility(view)
    taken_cases = {item["assigned_case"] for item in db.execute(
        "SELECT assigned_case FROM review_tickets WHERE batch_no=? AND state=?",
        (batch["batch_no"], TICKET_REDEEMED)) if item["assigned_case"]}
    taken_slots = [item["assigned_slot"] for item in db.execute(
        "SELECT assigned_slot FROM review_tickets WHERE batch_no=? AND state=?",
        (batch["batch_no"], TICKET_REDEEMED)) if item["assigned_slot"]]
    options = json.loads(row["options"])
    assigned_case = assigned_slot = chosen_case = chosen_slot = None
    if row["ticket_type"] == rt.TANK_CHOICE:
        if "chosen_case" not in data:
            raise ValueError("A tank-choice ticket needs chosen_case")
        chosen_case = inputs.token(data["chosen_case"], "chosen_case")
        if chosen_case not in options:
            raise ServiceError(409, "option_unavailable", "The chosen case is not printed on this ticket")
        if chosen_case in taken_cases:
            # The robust bundle guarantees this never happens for an issued ticket.
            raise ServiceError(409, "option_unavailable", "The chosen case was already taken")
        assigned_case = chosen_case
        assigned_slot = _office_answer(
            db, batch, row, view, can_case, can_slot, capacities,
            chosen_case=assigned_case)
    elif row["ticket_type"] == rt.SLOT_CHOICE:
        if "chosen_slot" not in data:
            raise ValueError("A slot-choice ticket needs chosen_slot")
        chosen_slot = inputs.token(data["chosen_slot"], "chosen_slot")
        if chosen_slot not in options:
            raise ServiceError(409, "option_unavailable", "The chosen slot is not printed on this ticket")
        if taken_slots.count(chosen_slot) >= capacities[chosen_slot]:
            raise ServiceError(409, "option_unavailable", "The chosen slot already reached its seat limit")
        assigned_slot = chosen_slot
        assigned_case = _office_answer(
            db, batch, row, view, can_case, can_slot, capacities,
            chosen_slot=assigned_slot)
    else:
        if "chosen_case" in data or "chosen_slot" in data:
            raise ValueError("A flex ticket leaves both case and slot to the duty office")
        assigned_case, assigned_slot = _flex_assignment(
            db, batch, row, view, can_case, can_slot, capacities)
    db.execute("""
        UPDATE review_tickets SET state=?, chosen_case=?, chosen_slot=?,
            assigned_case=?, assigned_slot=? WHERE ticket_no=?
    """, (TICKET_REDEEMED, chosen_case, chosen_slot, assigned_case, assigned_slot, ticket_no))
    return _ticket_view(db.execute("SELECT * FROM review_tickets WHERE ticket_no=?",
                                   (ticket_no,)).fetchone())


def _remaining_tickets(db, batch_no, current_ticket):
    return {
        item["person"]: (item["ticket_type"], tuple(json.loads(item["options"])))
        for item in db.execute(
            "SELECT person, ticket_type, options FROM review_tickets "
            "WHERE batch_no=? AND ticket_no<>? AND state=?",
            (batch_no, current_ticket["ticket_no"], TICKET_PENDING))
    }


def _office_answer(db, batch, row, view, can_case, can_slot, capacities,
                   chosen_case=None, chosen_slot=None):
    """Fix the office half of a self-choice pick while keeping every later ticket
    redeemable. The answer is deterministic: smallest legal target that survives."""
    person = row["person"]
    remaining = _remaining_tickets(db, batch["batch_no"], row)
    redeemed_rows = db.execute(
        "SELECT person, assigned_case, assigned_slot FROM review_tickets "
        "WHERE batch_no=? AND state=?", (batch["batch_no"], TICKET_REDEEMED)).fetchall()
    redeemed_cases = {item["person"]: item["assigned_case"] for item in redeemed_rows}
    redeemed_slots = {item["person"]: item["assigned_slot"] for item in redeemed_rows}
    if chosen_case is not None:
        redeemed_cases[person] = chosen_case
        for slot in sorted(capacities):
            if slot not in can_slot[person]:
                continue
            trial_slots = redeemed_slots | {person: slot}
            if rt.robust(remaining, [item["case_no"] for item in view["cases"]],
                         [item["slot"] for item in view["slots"]],
                         sorted(set(remaining) | set(redeemed_cases)),
                         can_case, can_slot, capacities, redeemed_cases, trial_slots):
                return slot
        raise ServiceError(409, "no_office_slot", "No slot keeps the remaining tickets redeemable")
    redeemed_slots[person] = chosen_slot
    open_cases = [item["case_no"] for item in view["cases"]
                  if item["case_no"] not in set(redeemed_cases.values())]
    for case in sorted(open_cases):
        if case not in can_case[person]:
            continue
        trial_cases = redeemed_cases | {person: case}
        if rt.robust(remaining, [item["case_no"] for item in view["cases"]],
                     [item["slot"] for item in view["slots"]],
                     sorted(set(remaining) | set(trial_cases)),
                     can_case, can_slot, capacities, trial_cases, redeemed_slots):
            return case
    raise ServiceError(409, "no_office_case", "No case keeps the remaining tickets redeemable")


def _flex_assignment(db, batch, row, view, can_case, can_slot, capacities):
    # Flex reports only after all self-choice tickets are redeemed.
    pending_choice = db.execute(
        "SELECT count(*) FROM review_tickets WHERE batch_no=? AND state=? AND ticket_type<>?",
        (batch["batch_no"], TICKET_PENDING, rt.FLEX)).fetchone()[0]
    if pending_choice:
        raise ServiceError(409, "flex_waiting", "Flex tickets report only after self-choice tickets redeem")
    redeemed = db.execute(
        "SELECT person, assigned_case, assigned_slot FROM review_tickets "
        "WHERE batch_no=? AND state=?",
        (batch["batch_no"], TICKET_REDEEMED)).fetchall()
    fixed_cases = {item["person"]: item["assigned_case"] for item in redeemed}
    fixed_slots = {item["person"]: item["assigned_slot"] for item in redeemed}
    all_flex = [item["person"] for item in db.execute(
        "SELECT person FROM review_tickets WHERE batch_no=? AND ticket_type=? ORDER BY seq",
        (batch["batch_no"], rt.FLEX))]
    remaining_flex = [person for person in all_flex if person not in fixed_cases]
    remaining_cases = [item["case_no"] for item in view["cases"]
                       if item["case_no"] not in set(fixed_cases.values())]
    # Every earlier redemption (choice or flex) keeps occupying its seat.
    remaining_capacity = dict(capacities)
    for slot in fixed_slots.values():
        remaining_capacity[slot] -= 1
    result = rt.deterministic_completion(
        remaining_cases, [item["slot"] for item in view["slots"]], remaining_capacity,
        can_case, can_slot, remaining_flex, {}, {})
    if result is None:
        raise ServiceError(409, "completion_failed", "The remaining flex tickets cannot cover the batch")
    case_by_person, slot_by_person = result
    return case_by_person[row["person"]], slot_by_person[row["person"]]


def amend_batch(db, data):
    inputs.fields(data, ("batch_no", "roster"),)
    batch_no = inputs.token(data["batch_no"], "batch_no")
    batch = _load_batch(db, batch_no)
    if batch["state"] != BATCH_ISSUED:
        raise ServiceError(409, "batch_halted", "A halted batch cannot be amended")
    view = _batch_view(batch)
    if not isinstance(data["roster"], list) or len(data["roster"]) != len(view["roster"]):
        raise ValueError("Corrections restate the full roster, one entry per original person")
    updated, signed_people = {}, set()
    for ticket in db.execute("SELECT person FROM review_tickets WHERE batch_no=? AND state=?",
                             (batch_no, TICKET_REDEEMED)):
        signed_people.add(ticket["person"])
    original = {row["person"]: row for row in view["roster"]}
    for row in data["roster"]:
        person = inputs.token(row["person"], "person")
        if person not in original:
            raise ValueError("Corrections cannot add or remove people")
        if person in signed_people:
            # Signed people keep their original availability and seats exactly.
            updated[person] = original[person]
        else:
            inputs.fields(row, ("person", "can_tanks", "available_slots", "ticket_preferences"))
            updated[person] = row
    ordered = [updated[row["person"]] for row in view["roster"]]
    people, can_case, can_slot, preferences = _parse_roster(ordered)
    tank_of_case = {item["case_no"]: item["tank"] for item in view["cases"]}
    declared_slots = {item["slot"] for item in view["slots"]}
    declared_tanks = set(tank_of_case.values())
    for person in people:
        unknown_tanks = set(people[person]["can_tanks"]) - declared_tanks
        unknown_slots = set(people[person]["available_slots"]) - declared_slots
        if unknown_tanks:
            raise ValueError(f"can_tanks names tanks absent from the batch cases: {sorted(unknown_tanks)}")
        if unknown_slots:
            raise ValueError(f"available_slots names slots absent from the batch: {sorted(unknown_slots)}")
        can_case[person] = {case_no for case_no, tank in tank_of_case.items()
                            if tank in set(people[person]["can_tanks"])}
    capacities = {item["slot"]: item["capacity"] for item in view["slots"]}
    redeemed = db.execute(
        "SELECT person, assigned_case, assigned_slot FROM review_tickets "
        "WHERE batch_no=? AND state=?",
        (batch_no, TICKET_REDEEMED)).fetchall()
    redeemed_cases = {item["person"]: item["assigned_case"] for item in redeemed}
    redeemed_slots = {item["person"]: item["assigned_slot"] for item in redeemed}
    unsigned = [person for person in sorted(preferences) if person not in redeemed_cases]
    open_cases = [item["case_no"] for item in view["cases"]
                  if item["case_no"] not in set(redeemed_cases.values())]
    bundle = rt.issue_bundle(
        open_cases, [item["slot"] for item in view["slots"]], unsigned,
        can_case, can_slot, capacities, preferences,
        redeemed_cases=redeemed_cases, redeemed_slots=redeemed_slots,
        option_count=max((len(json.loads(ticket["options"])) for ticket in db.execute(
            "SELECT options FROM review_tickets WHERE batch_no=?", (batch_no,))), default=2),
    )
    if bundle is None:
        gap = {
            "unsigned_people": unsigned,
            "open_cases": open_cases,
            "redeemed_tickets": [ticket["ticket_no"] for ticket in db.execute(
                "SELECT ticket_no FROM review_tickets WHERE batch_no=? AND state=? ORDER BY seq",
                (batch_no, TICKET_REDEEMED))],
            "reason": "no_robust_continuation",
        }
        db.execute("UPDATE review_batches SET state=?, roster=?, gap=? WHERE batch_no=?",
                   (BATCH_HALTED, encode(ordered), encode(gap), batch_no))
        return inspect_batch(db, {"batch_no": batch_no})
    db.execute("UPDATE review_batches SET roster=?, preferences=? WHERE batch_no=?",
               (encode(ordered), encode(preferences), batch_no))
    # Replace only unsigned tickets; signed rows stay untouched with their seats.
    db.execute("DELETE FROM review_tickets WHERE batch_no=? AND state=?",
               (batch_no, TICKET_PENDING))
    start = db.execute("SELECT coalesce(max(seq),0) FROM review_tickets WHERE batch_no=?",
                       (batch_no,)).fetchone()[0]
    for offset, person in enumerate(sorted(bundle), 1):
        ticket_type, options = bundle[person]
        seq = start + offset
        db.execute("""
            INSERT INTO review_tickets
                (ticket_no, batch_no, seq, person, ticket_type, options, state)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (f"{batch_no}-T{seq:02d}", batch_no, seq, person, ticket_type,
              encode(list(options)), TICKET_PENDING))
    return inspect_batch(db, {"batch_no": batch_no})


ACTIONS = {
    "record-patrol-sheet": record_sheet,
    "find-handover-case": find_case,
    "list-open-review-cases": list_open_cases,
    "handover-ledger-history": ledger_history,
    "open-review-batch": open_batch,
    "inspect-review-batch": inspect_batch,
    "inspect-review-ticket": inspect_ticket,
    "redeem-review-ticket": redeem_ticket,
    "amend-review-batch": amend_batch,
}
