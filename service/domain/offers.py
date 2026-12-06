"""Validate immutable quotation terms and publish the current menu revision."""

import json
from dataclasses import asdict, dataclass

from .territory import codes, day, integer, key, read as read_territory, text


@dataclass(frozen=True)
class Offer:
    offer_id: str
    revision: int
    supplier: str
    name: str
    region: str
    districts: tuple[str, ...]
    diets: tuple[str, ...]
    price_cents: int
    delivery_cents: int
    minimum: int
    maximum: int
    notice_days: int
    start: str
    end: str
    active: bool

    @classmethod
    def parse(cls, data):
        start = day(data.get("start"), "start")
        end = day(data.get("end"), "end")
        if (end - start).days < 0:
            raise ValueError("offer end precedes its start")
        minimum = integer(data.get("minimum"), "minimum", 1, 20000)
        maximum = integer(data.get("maximum"), "maximum", minimum, 20000)
        active = data.get("active", True)
        if type(active) is not bool:
            raise ValueError("active must be a boolean")
        return cls(
            key(data.get("offer_id"), "offer_id"), integer(data.get("revision"), "revision", 1),
            key(data.get("supplier"), "supplier"), text(data.get("name"), "name"),
            key(data.get("region"), "region"), codes(data.get("districts"), "districts"),
            codes(data.get("diets", []), "diets", 12),
            integer(data.get("price_cents"), "price_cents", 1, 100000),
            integer(data.get("delivery_cents", 0), "delivery_cents", 0, 100000),
            minimum, maximum, integer(data.get("notice_days", 0), "notice_days", 0, 30),
            start.isoformat(), end.isoformat(), active,
        )

    @classmethod
    def from_payload(cls, payload):
        values = json.loads(payload)
        values["districts"] = tuple(values["districts"])
        values["diets"] = tuple(values["diets"])
        return cls(**values)

    def wire(self):
        payload = asdict(self)
        payload["districts"] = list(self.districts)
        payload["diets"] = list(self.diets)
        return payload

    def quote(self, servings):
        return self.price_cents * servings + self.delivery_cents


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS catering_offer_revisions(
            offer_id TEXT NOT NULL,
            revision INTEGER NOT NULL,
            payload TEXT NOT NULL,
            PRIMARY KEY(offer_id, revision)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS catering_live_offers(
            offer_id TEXT PRIMARY KEY,
            region TEXT NOT NULL REFERENCES catering_territories(region),
            revision INTEGER NOT NULL,
            FOREIGN KEY(offer_id, revision) REFERENCES catering_offer_revisions(offer_id, revision)
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS catering_offer_region ON catering_live_offers(region)")


def get(db, data):
    offer_id = key(data.get("offer_id"), "offer_id")
    revision = data.get("revision")
    if revision is None:
        row = db.execute("""
            SELECT v.payload FROM catering_live_offers o JOIN catering_offer_revisions v
            ON o.offer_id = v.offer_id AND o.revision = v.revision WHERE o.offer_id = ?
        """, (offer_id,)).fetchone()
    else:
        revision = integer(revision, "revision", 1)
        row = db.execute("SELECT payload FROM catering_offer_revisions WHERE offer_id = ? AND revision = ?",
                         (offer_id, revision)).fetchone()
    if row is None:
        raise ValueError(f"unknown offer revision: {offer_id}")
    return Offer.from_payload(row["payload"]).wire()


def publish(db, data):
    item = Offer.parse(data)
    packed = json.dumps(item.wire(), sort_keys=True, separators=(",", ":"))
    live = db.execute("SELECT * FROM catering_live_offers WHERE offer_id = ?", (item.offer_id,)).fetchone()
    if live and live["revision"] == item.revision:
        if get(db, {"offer_id": item.offer_id}) != item.wire():
            raise ValueError("offer revision conflicts with published terms")
        return item.wire()
    expected = live["revision"] + 1 if live else 1
    if expected != item.revision:
        raise ValueError("offer revision must follow the previous revision")
    if live and live["region"] != item.region:
        raise ValueError("offer region cannot change across revisions")
    current = read_territory(db, item.region)
    if not item.districts or not set(item.districts).issubset(current["districts"]):
        raise ValueError("all offer districts must exist in its current region")
    db.execute("INSERT INTO catering_offer_revisions VALUES(?, ?, ?)", (item.offer_id, item.revision, packed))
    db.execute("""
        INSERT INTO catering_live_offers VALUES(?, ?, ?)
        ON CONFLICT(offer_id) DO UPDATE SET revision=excluded.revision
    """, (item.offer_id, item.region, item.revision))
    return item.wire()


def by_region(db, region):
    results = db.execute("""
        SELECT versions.payload
        FROM catering_live_offers live JOIN catering_offer_revisions versions
        ON live.offer_id = versions.offer_id AND live.revision = versions.revision
        WHERE live.region = ? ORDER BY live.offer_id
    """, (region,))
    return [Offer.from_payload(row["payload"]) for row in results]

def revisions(db, data):
    offer_id = key(data.get("offer_id"), "offer_id")
    latest = get(db, {"offer_id": offer_id})
    rows = db.execute("""
        SELECT payload FROM catering_offer_revisions WHERE offer_id = ? ORDER BY revision
    """, (offer_id,))
    return {"offer_id": offer_id, "current_revision": latest["revision"],
            "versions": [Offer.from_payload(row["payload"]).wire() for row in rows]}
