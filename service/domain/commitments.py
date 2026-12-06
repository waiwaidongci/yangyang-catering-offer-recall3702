"""Create idempotent quote holds with live fulfillment checks and an audit trail."""

import json

from . import recall
from .territory import QuoteRequest, day, integer, key


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS catering_hold_requests(
            booking_id TEXT PRIMARY KEY REFERENCES catering_commitments(booking_id),
            request TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS catering_hold_audit(
            sequence INTEGER PRIMARY KEY,
            booking_id TEXT NOT NULL REFERENCES catering_commitments(booking_id),
            action TEXT NOT NULL CHECK(action IN ('hold','release'))
        )
    """)
    db.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS catering_hold_actions
        ON catering_hold_audit(booking_id, action)
    """)


def snapshot(request, offer_id, offer_revision, capacity_revision):
    return json.dumps({
        "region": request.region,
        "district": request.district,
        "servings": request.servings,
        "served_on": request.served_on,
        "ordered_on": request.ordered_on,
        "budget_cents": request.budget_cents,
        "diets": request.diets,
        "name_query": request.name_query,
        "offer_id": offer_id,
        "expected_offer_revision": offer_revision,
        "expected_capacity_revision": capacity_revision,
    }, sort_keys=True, separators=(",", ":"))


def lookup(db, booking_id):
    return db.execute("""
        SELECT h.*, req.request FROM catering_commitments h
        JOIN catering_hold_requests req ON req.booking_id = h.booking_id
        WHERE h.booking_id = ?
    """, (booking_id,)).fetchone()


def view(row):
    keys = ("booking_id", "offer_id", "served_on", "servings", "status", "offer_revision", "quote_cents")
    return {key: row[key] for key in keys}


def get(db, data):
    booking_id = key(data.get("booking_id"), "booking_id")
    row = lookup(db, booking_id)
    if row is None:
        raise ValueError("unknown booking id")
    return view(row)


def hold(db, data):
    request = QuoteRequest.parse(data)
    booking_id = key(data.get("booking_id"), "booking_id")
    offer_id = key(data.get("offer_id"), "offer_id")
    revision = integer(data.get("expected_offer_revision"), "expected_offer_revision", 1)
    capacity_revision = integer(data.get("expected_capacity_revision"), "expected_capacity_revision", 1)
    serialized = snapshot(request, offer_id, revision, capacity_revision)
    before = lookup(db, booking_id)
    if before is not None:
        if before["request"] != serialized:
            raise ValueError("booking id already belongs to another quote request")
        return view(before)
    offer, match = recall.evaluate_offer(db, data)
    if offer.revision != revision:
        raise ValueError("offer revision changed; repeat recall before booking")
    if not match.eligible():
        raise ValueError(f"offer no longer qualifies: {match.reason}")
    if match.capacity["revision"] != capacity_revision:
        raise ValueError("capacity revision changed; repeat recall before booking")
    inserted = db.execute("""
        INSERT INTO catering_commitments(booking_id, offer_id, served_on, servings, status,
                                          offer_revision, quote_cents)
        SELECT ?, ?, ?, ?, 'held', ?, ?
        FROM catering_daily_capacity t
        WHERE t.offer_id = ? AND t.served_on = ? AND t.revision = ? AND t.blocked = 0
        AND t.total - COALESCE((SELECT SUM(servings) FROM catering_commitments
                    WHERE offer_id = t.offer_id AND served_on = t.served_on AND status = 'held'), 0) >= ?
    """, (booking_id, offer_id, request.served_on, request.servings, offer.revision, match.quote_cents,
          offer_id, request.served_on, capacity_revision, request.servings))
    if inserted.rowcount != 1:
        raise ValueError("fulfillment changed during booking; repeat recall")
    db.execute("INSERT INTO catering_hold_requests VALUES(?, ?)", (booking_id, serialized))
    db.execute("INSERT INTO catering_hold_audit(booking_id, action) VALUES(?, 'hold')", (booking_id,))
    return get(db, data)


def release(db, data):
    before = get(db, data)
    if before["status"] == "released":
        return before
    updated = db.execute("""
        UPDATE catering_commitments SET status = 'released'
        WHERE booking_id = ? AND status = 'held'
    """, (before["booking_id"],))
    if updated.rowcount:
        db.execute("INSERT INTO catering_hold_audit(booking_id, action) VALUES(?, 'release')", (before["booking_id"],))
    return get(db, data)


def activity(db, data):
    result = get(db, data)
    rows = db.execute("""
        SELECT action FROM catering_hold_audit WHERE booking_id = ? ORDER BY sequence
    """, (result["booking_id"],))
    return {**result, "actions": [row["action"] for row in rows]}

def daily_holds(db, data):
    offer_id = key(data.get("offer_id"), "offer_id")
    served_on = day(data.get("served_on"), "served_on").isoformat()
    limit = integer(data.get("limit", 50), "limit", 1, 250)
    status = data.get("status", "held")
    if status not in ("held", "released"):
        raise ValueError("status must be held or released")
    rows = db.execute("""
        SELECT * FROM catering_commitments WHERE offer_id = ? AND served_on = ? AND status = ?
        ORDER BY booking_id LIMIT ?
    """, (offer_id, served_on, status, limit)).fetchall()
    tally = db.execute("""
        SELECT COUNT(*) AS count, COALESCE(SUM(servings),0) AS servings
        FROM catering_commitments WHERE offer_id = ? AND served_on = ? AND status = ?
    """, (offer_id, served_on, status)).fetchone()
    return {"offer_id": offer_id, "served_on": served_on, "status": status, "total": tally["count"],
            "total_servings": tally["servings"], "items": [view(row) for row in rows],
            "has_more": tally["count"] > len(rows),
            "limit": limit}
