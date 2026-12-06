"""Persist offer-specific fulfillment capacity and protect committed meal counts."""

from . import offers
from .territory import day, integer, key


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS catering_daily_capacity(
            offer_id TEXT NOT NULL REFERENCES catering_live_offers(offer_id),
            served_on TEXT NOT NULL,
            revision INTEGER NOT NULL CHECK(revision > 0),
            total INTEGER NOT NULL CHECK(total >= 0),
            blocked INTEGER NOT NULL CHECK(blocked IN (0,1)),
            PRIMARY KEY(offer_id, served_on)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS catering_capacity_history(
            offer_id TEXT NOT NULL,
            served_on TEXT NOT NULL,
            revision INTEGER NOT NULL,
            total INTEGER NOT NULL,
            blocked INTEGER NOT NULL,
            PRIMARY KEY(offer_id, served_on, revision),
            FOREIGN KEY(offer_id, served_on) REFERENCES catering_daily_capacity(offer_id, served_on)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS catering_commitments(
            booking_id TEXT PRIMARY KEY,
            offer_id TEXT NOT NULL,
            served_on TEXT NOT NULL,
            servings INTEGER NOT NULL CHECK(servings > 0),
            status TEXT NOT NULL CHECK(status IN ('held','released')),
            offer_revision INTEGER NOT NULL,
            quote_cents INTEGER NOT NULL,
            FOREIGN KEY(offer_id, served_on) REFERENCES catering_daily_capacity(offer_id, served_on),
            FOREIGN KEY(offer_id, offer_revision) REFERENCES catering_offer_revisions(offer_id, revision)
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS catering_capacity_commitments
        ON catering_commitments(offer_id, served_on, status)
    """)


def view(row, used):
    return {
        "offer_id": row["offer_id"], "served_on": row["served_on"], "revision": row["revision"],
        "total": row["total"], "reserved": used, "blocked": bool(row["blocked"]),
        "available": max(0, row["total"] - used) if not row["blocked"] else 0,
    }


def used(db, offer_id, served_on):
    row = db.execute("""
        SELECT COALESCE(SUM(servings),0) AS reserved FROM catering_commitments
        WHERE offer_id = ? AND served_on = ? AND status = 'held'
    """, (offer_id, served_on)).fetchone()
    return row["reserved"]


def inspect(db, offer_id, served_on):
    row = db.execute("SELECT * FROM catering_daily_capacity WHERE offer_id = ? AND served_on = ?",
                     (offer_id, served_on)).fetchone()
    if row is None:
        return None
    return view(row, used(db, offer_id, served_on))


def get(db, data):
    offer_id = key(data.get("offer_id"), "offer_id")
    served_on = day(data.get("served_on"), "served_on").isoformat()
    result = inspect(db, offer_id, served_on)
    if result is None:
        raise ValueError("no capacity snapshot for this offer and delivery date")
    return result


def publish(db, data):
    offer_id = key(data.get("offer_id"), "offer_id")
    served_on = day(data.get("served_on"), "served_on").isoformat()
    revision = integer(data.get("revision"), "revision", 1)
    total = integer(data.get("total"), "total", 0, 20000)
    blocked = data.get("blocked", False)
    if type(blocked) is not bool:
        raise ValueError("blocked must be a boolean")
    offers.get(db, {"offer_id": offer_id})
    before = inspect(db, offer_id, served_on)
    if before and revision == before["revision"]:
        if total != before["total"] or blocked != before["blocked"]:
            raise ValueError("capacity revision conflicts with published snapshot")
        return before
    expected = before["revision"] + 1 if before else 1
    if revision != expected:
        raise ValueError("capacity snapshots must be consecutive")
    if before and total < before["reserved"]:
        raise ValueError("capacity cannot be reduced below held servings")
    db.execute("""
        INSERT INTO catering_daily_capacity VALUES(?, ?, ?, ?, ?)
        ON CONFLICT(offer_id, served_on) DO UPDATE
        SET revision=excluded.revision, total=excluded.total, blocked=excluded.blocked
    """, (offer_id, served_on, revision, total, int(blocked)))
    db.execute("INSERT INTO catering_capacity_history VALUES(?, ?, ?, ?, ?)",
               (offer_id, served_on, revision, total, int(blocked)))
    return inspect(db, offer_id, served_on)


def for_date(db, region, served_on):
    rows = db.execute("""
        SELECT available.*, COALESCE(SUM(held.servings), 0) AS reserved
        FROM catering_daily_capacity available
        JOIN catering_live_offers offers ON offers.offer_id = available.offer_id
        LEFT JOIN catering_commitments held ON held.offer_id = available.offer_id
            AND held.served_on = available.served_on AND held.status = 'held'
        WHERE offers.region = ? AND available.served_on = ?
        GROUP BY available.offer_id, available.served_on
    """, (region, served_on))
    return {row["offer_id"]: view(row, row["reserved"]) for row in rows}


def history(db, data):
    current = get(db, data)
    rows = db.execute("""
        SELECT revision, total, blocked FROM catering_capacity_history
        WHERE offer_id = ? AND served_on = ? ORDER BY revision
    """, (current["offer_id"], current["served_on"]))
    return {**current, "snapshots": [
        {"revision": row["revision"], "total": row["total"], "blocked": bool(row["blocked"])}
        for row in rows
    ]}

def coverage(db, data):
    region = key(data.get("region"), "region")
    served_on = day(data.get("served_on"), "served_on").isoformat()
    snapshots = for_date(db, region, served_on)
    return {"region": region, "served_on": served_on,
            "tracked_offers": len(snapshots), "blocked_offers": sum(row["blocked"] for row in snapshots.values()),
            "available_servings": sum(row["available"] for row in snapshots.values()),
            "items": list(map(snapshots.get, sorted(snapshots)))}
