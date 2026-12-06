"""Carpool group-meal matching for one supplier, one day and one district.

A supplier runs a single fixed-fee vehicle trip on a delivery day. Open quote
requests compete for seats on that trip. A recommendation boards as many
requests as possible while every boarded request takes one whole menu whose
diet, district, window and remaining portions fit, and meal fee plus its share
of the vehicle fee stays within the request budget. Menus share their daily
portion pool across the requests on the same vehicle.

Vehicle fees are split to the cent; remainder cents are handed out one each to
the smallest request ids first. Locked requests keep their menu and vehicle
share forever, so a later recommendation only divides the remaining vehicle
fee among the requests still waiting.
"""

import json

from .territory import codes, day, integer, key, text

MAX_PENDING = 64
SEARCH_NODE_LIMIT = 200_000

REASONS = {
    "no-eligible-menu": "No active menu serves the district, date and all diet codes.",
    "above-budget": "Even the cheapest eligible menu plus the vehicle share exceeds the budget.",
    "capacity-short": "Eligible menus no longer hold enough shared portions on the delivery day.",
}


# --------------------------------------------------------------------------- #
# Persistence
# --------------------------------------------------------------------------- #

def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS pool_menu_revisions(
            menu_id TEXT NOT NULL,
            revision INTEGER NOT NULL CHECK(revision > 0),
            payload TEXT NOT NULL,
            PRIMARY KEY(menu_id, revision)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS pool_live_menus(
            menu_id TEXT PRIMARY KEY,
            supplier TEXT NOT NULL,
            revision INTEGER NOT NULL,
            FOREIGN KEY(menu_id, revision)
                REFERENCES pool_menu_revisions(menu_id, revision)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS pool_menu_stock(
            menu_id TEXT NOT NULL REFERENCES pool_live_menus(menu_id),
            served_on TEXT NOT NULL,
            revision INTEGER NOT NULL CHECK(revision > 0),
            total INTEGER NOT NULL CHECK(total >= 0),
            PRIMARY KEY(menu_id, served_on)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS pool_menu_stock_history(
            menu_id TEXT NOT NULL,
            served_on TEXT NOT NULL,
            revision INTEGER NOT NULL,
            total INTEGER NOT NULL,
            PRIMARY KEY(menu_id, served_on, revision)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS pool_trips(
            trip_id TEXT PRIMARY KEY,
            supplier TEXT NOT NULL,
            served_on TEXT NOT NULL,
            district TEXT NOT NULL,
            vehicle_fee_cents INTEGER NOT NULL CHECK(vehicle_fee_cents >= 0),
            revision INTEGER NOT NULL CHECK(revision > 0),
            UNIQUE(supplier, served_on, district)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS pool_inquiries(
            request_id TEXT PRIMARY KEY,
            trip_id TEXT NOT NULL REFERENCES pool_trips(trip_id),
            district TEXT NOT NULL,
            served_on TEXT NOT NULL,
            diets TEXT NOT NULL,
            servings INTEGER NOT NULL CHECK(servings > 0),
            budget_cents INTEGER NOT NULL CHECK(budget_cents >= 0),
            status TEXT NOT NULL CHECK(status IN ('open', 'locked'))
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS pool_locks(
            request_id TEXT PRIMARY KEY REFERENCES pool_inquiries(request_id),
            trip_id TEXT NOT NULL REFERENCES pool_trips(trip_id),
            menu_id TEXT NOT NULL,
            menu_revision INTEGER NOT NULL,
            stock_revision INTEGER NOT NULL,
            servings INTEGER NOT NULL CHECK(servings > 0),
            meal_cents INTEGER NOT NULL CHECK(meal_cents >= 0),
            vehicle_share_cents INTEGER NOT NULL CHECK(vehicle_share_cents >= 0),
            total_cents INTEGER NOT NULL CHECK(total_cents >= 0),
            quote_fingerprint TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS pool_lock_audit(
            sequence INTEGER PRIMARY KEY,
            request_id TEXT NOT NULL,
            action TEXT NOT NULL CHECK(action IN ('locked'))
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS pool_inquiry_trip ON pool_inquiries(trip_id, status)")


# --------------------------------------------------------------------------- #
# Small validation and parsing helpers
# --------------------------------------------------------------------------- #

class Menu:
    def __init__(self, payload):
        self.menu_id = payload["menu_id"]
        self.revision = payload["revision"]
        self.supplier = payload["supplier"]
        self.name = payload["name"]
        self.districts = tuple(payload["districts"])
        self.diets = tuple(payload["diets"])
        self.price_cents = payload["price_cents"]
        self.start = payload["start"]
        self.end = payload["end"]
        self.active = payload["active"]

    @classmethod
    def parse(cls, data):
        start = day(data.get("start"), "start")
        end = day(data.get("end"), "end")
        if end < start:
            raise ValueError("menu end precedes its start")
        active = data.get("active", True)
        if type(active) is not bool:
            raise ValueError("active must be a boolean")
        districts = codes(data.get("districts"), "districts")
        if not districts:
            raise ValueError("menu must serve at least one district")
        return cls({
            "menu_id": key(data.get("menu_id"), "menu_id"),
            "revision": integer(data.get("revision"), "revision", 1),
            "supplier": key(data.get("supplier"), "supplier"),
            "name": text(data.get("name"), "name"),
            "districts": list(districts),
            "diets": list(codes(data.get("diets", []), "diets", 12)),
            "price_cents": integer(data.get("price_cents"), "price_cents", 1, 100_000),
            "start": start.isoformat(),
            "end": end.isoformat(),
            "active": active,
        })

    def wire(self):
        return {
            "menu_id": self.menu_id, "revision": self.revision, "supplier": self.supplier,
            "name": self.name, "districts": list(self.districts), "diets": list(self.diets),
            "price_cents": self.price_cents, "start": self.start, "end": self.end,
            "active": self.active,
        }

    @classmethod
    def from_payload(cls, packed):
        return cls(json.loads(packed))


def split_fee(total_cents, ordered_ids):
    """Split a whole-cent fee across ids; remainder cents go to smallest ids."""
    count = len(ordered_ids)
    base, remainder = divmod(total_cents, count)
    return {request_id: base + (1 if index < remainder else 0)
            for index, request_id in enumerate(ordered_ids)}


def load_trip(db, data):
    trip_id = key(data.get("trip_id"), "trip_id")
    row = db.execute("SELECT * FROM pool_trips WHERE trip_id = ?", (trip_id,)).fetchone()
    if row is None:
        raise ValueError(f"unknown carpool trip: {trip_id}")
    return row


def menu_rows_for(db, supplier, served_on, district):
    rows = db.execute("""
        SELECT v.payload
        FROM pool_live_menus live JOIN pool_menu_revisions v
          ON live.menu_id = v.menu_id AND live.revision = v.revision
        WHERE live.supplier = ? ORDER BY v.menu_id
    """, (supplier,)).fetchall()
    menus = []
    for row in rows:
        menu = Menu.from_payload(row["payload"])
        if (menu.active and district in menu.districts and menu.start <= served_on <= menu.end):
            menus.append(menu)
    return menus


def stock_remaining(db, menu_id, served_on):
    row = db.execute("""
        SELECT s.revision AS revision, s.total AS total,
               COALESCE(SUM(l.servings), 0) AS used
        FROM pool_menu_stock s
        LEFT JOIN (
            pool_locks l JOIN pool_trips t ON t.trip_id = l.trip_id
        ) ON l.menu_id = s.menu_id AND t.served_on = s.served_on
        WHERE s.menu_id = ? AND s.served_on = ?
        GROUP BY s.menu_id, s.served_on
    """, (menu_id, served_on)).fetchone()
    if row is None:
        return None
    return {"revision": row["revision"], "total": row["total"],
            "used": row["used"], "available": row["total"] - row["used"]}


# --------------------------------------------------------------------------- #
# Supplier actions
# --------------------------------------------------------------------------- #

def publish_menu(db, data):
    menu = Menu.parse(data)
    packed = json.dumps(menu.wire(), sort_keys=True, separators=(",", ":"))
    live = db.execute("SELECT * FROM pool_live_menus WHERE menu_id = ?", (menu.menu_id,)).fetchone()
    if live and live["revision"] == menu.revision:
        current = get_menu(db, {"menu_id": menu.menu_id})
        if current != menu.wire():
            raise ValueError("menu revision conflicts with published terms")
        return current
    expected = live["revision"] + 1 if live else 1
    if expected != menu.revision:
        raise ValueError("menu revision must follow the previous revision")
    if live and live["supplier"] != menu.supplier:
        raise ValueError("menu supplier cannot change across revisions")
    db.execute("INSERT INTO pool_menu_revisions VALUES(?, ?, ?)",
               (menu.menu_id, menu.revision, packed))
    db.execute("""
        INSERT INTO pool_live_menus VALUES(?, ?, ?)
        ON CONFLICT(menu_id) DO UPDATE SET supplier=excluded.supplier, revision=excluded.revision
    """, (menu.menu_id, menu.supplier, menu.revision))
    return menu.wire()


def get_menu(db, data):
    menu_id = key(data.get("menu_id"), "menu_id")
    revision = data.get("revision")
    if revision is None:
        row = db.execute("""
            SELECT v.payload FROM pool_live_menus live JOIN pool_menu_revisions v
              ON live.menu_id = v.menu_id AND live.revision = v.revision
            WHERE live.menu_id = ?
        """, (menu_id,)).fetchone()
    else:
        revision = integer(revision, "revision", 1)
        row = db.execute(
            "SELECT payload FROM pool_menu_revisions WHERE menu_id = ? AND revision = ?",
            (menu_id, revision)).fetchone()
    if row is None:
        raise ValueError(f"unknown menu revision: {menu_id}")
    return Menu.from_payload(row["payload"]).wire()


def publish_stock(db, data):
    menu_id = key(data.get("menu_id"), "menu_id")
    served_on = day(data.get("served_on"), "served_on").isoformat()
    revision = integer(data.get("revision"), "revision", 1)
    total = integer(data.get("total"), "total", 0, 1_000_000)
    get_menu(db, {"menu_id": menu_id})
    before = db.execute(
        "SELECT * FROM pool_menu_stock WHERE menu_id = ? AND served_on = ?",
        (menu_id, served_on)).fetchone()
    used_row = db.execute("""
        SELECT COALESCE(SUM(l.servings), 0) AS used
        FROM pool_locks l JOIN pool_trips t ON t.trip_id = l.trip_id
        WHERE l.menu_id = ? AND t.served_on = ?
    """, (menu_id, served_on)).fetchone()
    used = used_row["used"]
    if before and before["revision"] == revision:
        if before["total"] != total:
            raise ValueError("stock revision conflicts with published portions")
        result = stock_remaining(db, menu_id, served_on)
        return {"menu_id": menu_id, "served_on": served_on, "revision": revision,
                "total": total, "used": result["used"], "available": result["available"]}
    expected = before["revision"] + 1 if before else 1
    if revision != expected:
        raise ValueError("stock snapshots must be consecutive")
    if total < used:
        raise ValueError("stock cannot be reduced below locked portions")
    db.execute("""
        INSERT INTO pool_menu_stock VALUES(?, ?, ?, ?)
        ON CONFLICT(menu_id, served_on)
        DO UPDATE SET revision=excluded.revision, total=excluded.total
    """, (menu_id, served_on, revision, total))
    db.execute("INSERT INTO pool_menu_stock_history VALUES(?, ?, ?, ?)",
               (menu_id, served_on, revision, total))
    result = stock_remaining(db, menu_id, served_on)
    return {"menu_id": menu_id, "served_on": served_on, "revision": revision,
            "total": total, "used": result["used"], "available": result["available"]}


def publish_trip(db, data):
    trip_id = key(data.get("trip_id"), "trip_id")
    supplier = key(data.get("supplier"), "supplier")
    served_on = day(data.get("served_on"), "served_on").isoformat()
    district = key(data.get("district"), "district")
    vehicle_fee = integer(data.get("vehicle_fee_cents"), "vehicle_fee_cents", 0, 100_000_000)
    revision = integer(data.get("revision"), "revision", 1)
    previous = db.execute("SELECT * FROM pool_trips WHERE trip_id = ?", (trip_id,)).fetchone()
    locked_fee = db.execute(
        "SELECT COALESCE(SUM(vehicle_share_cents), 0) AS cents FROM pool_locks WHERE trip_id = ?",
        (trip_id,)).fetchone()["cents"]
    if previous:
        if (previous["supplier"], previous["served_on"], previous["district"]) != (
                supplier, served_on, district):
            raise ValueError("trip supplier, date and district cannot change across revisions")
        if previous["revision"] == revision:
            if previous["vehicle_fee_cents"] != vehicle_fee:
                raise ValueError("trip revision conflicts with published vehicle fee")
        else:
            if revision != previous["revision"] + 1:
                raise ValueError("trip revision must follow the previous revision")
            if vehicle_fee < locked_fee:
                raise ValueError("vehicle fee cannot drop below the shares already locked")
    else:
        if revision != 1:
            raise ValueError("first trip revision must be one")
    collision = db.execute("""
        SELECT trip_id FROM pool_trips
        WHERE supplier = ? AND served_on = ? AND district = ? AND trip_id <> ?
    """, (supplier, served_on, district, trip_id)).fetchone()
    if collision is not None:
        raise ValueError("supplier already runs a carpool trip on this date and district")
    db.execute("""
        INSERT INTO pool_trips VALUES(?, ?, ?, ?, ?, ?)
        ON CONFLICT(trip_id) DO UPDATE SET vehicle_fee_cents=excluded.vehicle_fee_cents,
                                          revision=excluded.revision
    """, (trip_id, supplier, served_on, district, vehicle_fee, revision))
    return read_trip(db, {"trip_id": trip_id})


def read_trip(db, data):
    row = load_trip(db, data)
    locked = db.execute("""
        SELECT COUNT(*) AS count, COALESCE(SUM(vehicle_share_cents), 0) AS fee
        FROM pool_locks WHERE trip_id = ?
    """, (row["trip_id"],)).fetchone()
    open_count = db.execute(
        "SELECT COUNT(*) AS count FROM pool_inquiries WHERE trip_id = ? AND status = 'open'",
        (row["trip_id"],)).fetchone()["count"]
    return {
        "trip_id": row["trip_id"], "supplier": row["supplier"], "served_on": row["served_on"],
        "district": row["district"], "vehicle_fee_cents": row["vehicle_fee_cents"],
        "revision": row["revision"], "locked_orders": locked["count"],
        "locked_vehicle_cents": locked["fee"], "open_requests": open_count,
    }


# --------------------------------------------------------------------------- #
# Inquiries
# --------------------------------------------------------------------------- #

def register_inquiry(db, data):
    trip = load_trip(db, data)
    request_id = key(data.get("request_id"), "request_id")
    district = key(data.get("district"), "district")
    if district != trip["district"]:
        raise ValueError("inquiry district must match the carpool trip district")
    served_on = day(data.get("served_on"), "served_on").isoformat()
    if served_on != trip["served_on"]:
        raise ValueError("inquiry date must match the carpool trip date")
    servings = integer(data.get("servings"), "servings", 1, 20_000)
    budget = integer(data.get("budget_cents"), "budget_cents", 0, 100_000_000)
    diets = codes(data.get("diets", []), "diets", 12)
    packed_diets = json.dumps(list(diets), separators=(",", ":"))
    existing = db.execute("SELECT * FROM pool_inquiries WHERE request_id = ?",
                          (request_id,)).fetchone()
    if existing is not None:
        if existing["status"] == "locked":
            raise ValueError("request id is already locked and cannot be changed")
        if existing["trip_id"] != trip["trip_id"]:
            raise ValueError("request id already belongs to another carpool trip")
        db.execute("""
            UPDATE pool_inquiries SET district=?, served_on=?, diets=?, servings=?, budget_cents=?
            WHERE request_id=?
        """, (district, served_on, packed_diets, servings, budget, request_id))
    else:
        db.execute("""
            INSERT INTO pool_inquiries(request_id, trip_id, district, served_on, diets,
                                       servings, budget_cents, status)
            VALUES(?, ?, ?, ?, ?, ?, ?, 'open')
        """, (request_id, trip["trip_id"], district, served_on, packed_diets,
              servings, budget))
    return get_inquiry(db, {"request_id": request_id})


def get_inquiry(db, data):
    request_id = key(data.get("request_id"), "request_id")
    row = db.execute("SELECT * FROM pool_inquiries WHERE request_id = ?",
                     (request_id,)).fetchone()
    if row is None:
        raise ValueError(f"unknown carpool inquiry: {request_id}")
    return {
        "request_id": row["request_id"], "trip_id": row["trip_id"],
        "district": row["district"], "served_on": row["served_on"],
        "diets": json.loads(row["diets"]), "servings": row["servings"],
        "budget_cents": row["budget_cents"], "status": row["status"],
    }


def open_inquiries(db, trip_id):
    rows = db.execute("""
        SELECT * FROM pool_inquiries WHERE trip_id = ? AND status = 'open' ORDER BY request_id
    """, (trip_id,)).fetchall()
    return [{**dict(row), "diets": tuple(json.loads(row["diets"]))} for row in rows]


# --------------------------------------------------------------------------- #
# Recommendation: board the maximum number of waiting requests
# --------------------------------------------------------------------------- #

def _eligible_menus(db, trip, inquiry, stock):
    choices = []
    for menu in menu_rows_for(db, trip["supplier"], trip["served_on"], trip["district"]):
        if not set(inquiry["diets"]).issubset(menu.diets):
            continue
        remaining = stock.get(menu.menu_id)
        if remaining is None or remaining["available"] < inquiry["servings"]:
            continue
        choices.append(menu)
    choices.sort(key=lambda menu: (menu.price_cents, menu.menu_id))
    return choices


def _standalone_reason(inquiry, candidate_menus, stock, residual, vehicle_share):
    """Explain why a request could not board under the residual shared stock.

    `stock` describes published snapshots; `residual` is what is left after the
    requests chosen for the vehicle take their portions.
    """
    fitting_diet = [menu for menu in candidate_menus
                    if set(inquiry["diets"]).issubset(menu.diets)]
    if not fitting_diet:
        return "no-eligible-menu"
    cheapest = min(fitting_diet, key=lambda menu: (menu.price_cents, menu.menu_id))
    if cheapest.price_cents * inquiry["servings"] + vehicle_share > inquiry["budget_cents"]:
        return "above-budget"
    with_snapshot = [menu for menu in fitting_diet if menu.menu_id in stock]
    if not with_snapshot:
        return "no-eligible-menu"
    with_room = [menu for menu in with_snapshot if residual[menu.menu_id] >= inquiry["servings"]]
    if not with_room:
        return "capacity-short"
    return None


def recommend(db, data):
    trip = load_trip(db, data)
    inquiries = open_inquiries(db, trip["trip_id"])
    if len(inquiries) > MAX_PENDING:
        raise ValueError(f"at most {MAX_PENDING} open inquiries can be optimized at once")

    locked_rows = db.execute(
        "SELECT * FROM pool_locks WHERE trip_id = ? ORDER BY request_id", (trip["trip_id"],)).fetchall()
    locked_fee = sum(row["vehicle_share_cents"] for row in locked_rows)
    remaining_fee = trip["vehicle_fee_cents"] - locked_fee
    if remaining_fee < 0:
        raise ValueError("locked vehicle shares exceed the current vehicle fee")
    if not inquiries:
        return {
            "trip_id": trip["trip_id"], "supplier": trip["supplier"],
            "served_on": trip["served_on"], "district": trip["district"],
            "trip_revision": trip["revision"], "vehicle_fee_cents": trip["vehicle_fee_cents"],
            "locked_vehicle_cents": locked_fee, "remaining_vehicle_cents": remaining_fee,
            "boarded_count": 0, "open_count": 0,
            "quote_fingerprint": _fingerprint(trip, locked_rows, [], {}, []),
            "items": [],
        }
    ordered_ids = [inquiry["request_id"] for inquiry in inquiries]
    shares = split_fee(remaining_fee, ordered_ids)

    candidate_menus = menu_rows_for(db, trip["supplier"], trip["served_on"], trip["district"])
    stock = {}
    for menu in candidate_menus:
        remaining = stock_remaining(db, menu.menu_id, trip["served_on"])
        if remaining is not None:
            stock[menu.menu_id] = remaining

    choices_by_id = {}
    for inquiry in inquiries:
        choices_by_id[inquiry["request_id"]] = _eligible_menus(db, trip, inquiry, stock)

    best = {"count": -1, "assignment": None}
    nodes = 0

    def backtrack(index, capacity, assignment):
        nonlocal nodes
        nodes += 1
        if nodes > SEARCH_NODE_LIMIT:
            raise ValueError("carpool search is too large to optimize exactly")
        remaining = len(inquiries) - index
        # A branch can add at most `remaining` requests; stop when it cannot beat
        # the incumbent maximum even if every remaining request boarded.
        if len(assignment) + remaining < best["count"]:
            return
        if index == len(inquiries):
            if len(assignment) > best["count"]:
                best["count"] = len(assignment)
                best["assignment"] = dict(assignment)
            return
        inquiry = inquiries[index]
        request_id = inquiry["request_id"]
        share = shares[request_id]
        # Try boarding first so the first maximum found keeps the smallest ids.
        for menu in choices_by_id[request_id]:
            if capacity[menu.menu_id] < inquiry["servings"]:
                continue
            if menu.price_cents * inquiry["servings"] + share > inquiry["budget_cents"]:
                continue
            capacity[menu.menu_id] -= inquiry["servings"]
            assignment[request_id] = menu
            backtrack(index + 1, capacity, assignment)
            del assignment[request_id]
            capacity[menu.menu_id] += inquiry["servings"]
            if best["count"] == len(inquiries):
                return
        # Leave this request off the vehicle.
        backtrack(index + 1, capacity, assignment)

    capacity = {menu_id: info["available"] for menu_id, info in stock.items()}
    backtrack(0, capacity, {})

    assignment = best["assignment"] or {}
    # Residual portions after the boarded requests reserve their whole menus.
    residual = {menu_id: info["available"] for menu_id, info in stock.items()}
    for request_id, menu in assignment.items():
        inquiry = next(row for row in inquiries if row["request_id"] == request_id)
        residual[menu.menu_id] -= inquiry["servings"]

    items = []
    for inquiry in inquiries:
        request_id = inquiry["request_id"]
        share = shares[request_id]
        if request_id in assignment:
            menu = assignment[request_id]
            meal = menu.price_cents * inquiry["servings"]
            items.append({
                "request_id": request_id, "boarded": True, "menu_id": menu.menu_id,
                "menu_revision": menu.revision, "servings": inquiry["servings"],
                "meal_cents": meal, "vehicle_share_cents": share,
                "total_cents": meal + share, "budget_cents": inquiry["budget_cents"],
                "reason": None,
            })
        else:
            items.append({
                "request_id": request_id, "boarded": False, "menu_id": None,
                "menu_revision": None, "servings": inquiry["servings"],
                "meal_cents": None, "vehicle_share_cents": share,
                "total_cents": None, "budget_cents": inquiry["budget_cents"],
                "reason": _standalone_reason(inquiry, candidate_menus, stock, residual, share),
            })

    fingerprint = _fingerprint(trip, locked_rows, inquiries, stock, items)
    return {
        "trip_id": trip["trip_id"], "supplier": trip["supplier"],
        "served_on": trip["served_on"], "district": trip["district"],
        "trip_revision": trip["revision"], "vehicle_fee_cents": trip["vehicle_fee_cents"],
        "locked_vehicle_cents": locked_fee, "remaining_vehicle_cents": remaining_fee,
        "boarded_count": best["count"] if best["count"] >= 0 else 0,
        "open_count": len(inquiries), "quote_fingerprint": fingerprint,
        "items": items,
    }


def _fingerprint(trip, locked_rows, inquiries, stock, items):
    payload = {
        "trip_revision": trip["revision"],
        "vehicle_fee_cents": trip["vehicle_fee_cents"],
        "locked": [{"request_id": row["request_id"], "menu_id": row["menu_id"],
                    "stock_revision": row["stock_revision"],
                    "vehicle_share_cents": row["vehicle_share_cents"]} for row in locked_rows],
        "open": [{"request_id": row["request_id"], "diets": list(row["diets"]),
                  "servings": row["servings"], "budget_cents": row["budget_cents"]}
                 for row in inquiries],
        "stock": {menu_id: {"revision": info["revision"], "available": info["available"]}
                  for menu_id, info in sorted(stock.items())},
        "boarded": {item["request_id"]: {"menu_id": item["menu_id"],
                                         "vehicle_share_cents": item["vehicle_share_cents"]}
                    for item in items if item["boarded"]},
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


# --------------------------------------------------------------------------- #
# Locking and read-back
# --------------------------------------------------------------------------- #

def lock_order(db, data):
    trip = load_trip(db, data)
    request_id = key(data.get("request_id"), "request_id")
    menu_id = key(data.get("menu_id"), "menu_id")
    fingerprint = text(data.get("quote_fingerprint"), "quote_fingerprint", 65536)

    existing = db.execute("SELECT * FROM pool_locks WHERE request_id = ?",
                          (request_id,)).fetchone()
    if existing is not None:
        return _lock_view(db, existing, trip)

    inquiry_row = db.execute("SELECT * FROM pool_inquiries WHERE request_id = ?",
                             (request_id,)).fetchone()
    if inquiry_row is None:
        raise ValueError("unknown carpool inquiry; register it before locking")
    if inquiry_row["status"] != "open":
        raise ValueError("inquiry is not open for locking")
    if inquiry_row["trip_id"] != trip["trip_id"]:
        raise ValueError("inquiry belongs to a different carpool trip")

    current = recommend(db, {"trip_id": trip["trip_id"]})
    if current["quote_fingerprint"] != fingerprint:
        raise ValueError("quote is no longer valid; request a fresh carpool recommendation")
    chosen = next((item for item in current["items"]
                   if item["request_id"] == request_id and item["boarded"]), None)
    if chosen is None or chosen["menu_id"] != menu_id:
        raise ValueError("request is not boarded on this menu in the current recommendation")

    menu = Menu.from_payload(db.execute(
        "SELECT payload FROM pool_live_menus live JOIN pool_menu_revisions v "
        "ON live.menu_id=v.menu_id AND live.revision=v.revision WHERE live.menu_id=?",
        (menu_id,)).fetchone()["payload"])
    stock = stock_remaining(db, menu_id, trip["served_on"])
    if stock is None or stock["available"] < inquiry_row["servings"]:
        raise ValueError("shared menu portions ran out; request a fresh recommendation")

    meal = menu.price_cents * inquiry_row["servings"]
    share = chosen["vehicle_share_cents"]
    if meal + share > inquiry_row["budget_cents"]:
        raise ValueError("meal plus vehicle share exceeds the inquiry budget")

    guarded = db.execute("""
        SELECT 1 FROM pool_menu_stock
        WHERE menu_id = ? AND served_on = ?
          AND total - COALESCE((
                SELECT SUM(l.servings) FROM pool_locks l
                JOIN pool_trips t ON t.trip_id = l.trip_id
                WHERE l.menu_id = ? AND t.served_on = ?
              ), 0) >= ?
    """, (menu_id, trip["served_on"], menu_id, trip["served_on"],
          inquiry_row["servings"])).fetchone()
    if guarded is None:
        raise ValueError("shared menu portions ran out during locking; retry the recommendation")

    db.execute("""
        INSERT INTO pool_locks(request_id, trip_id, menu_id, menu_revision, stock_revision,
                               servings, meal_cents, vehicle_share_cents, total_cents,
                               quote_fingerprint)
        VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (request_id, trip["trip_id"], menu_id, menu.revision, stock["revision"],
          inquiry_row["servings"], meal, share, meal + share, fingerprint))
    db.execute("UPDATE pool_inquiries SET status = 'locked' WHERE request_id = ?", (request_id,))
    db.execute("INSERT INTO pool_lock_audit(request_id, action) VALUES(?, 'locked')", (request_id,))
    locked = db.execute("SELECT * FROM pool_locks WHERE request_id = ?",
                        (request_id,)).fetchone()
    return _lock_view(db, locked, trip)


def _lock_view(db, row, trip):
    return {
        "request_id": row["request_id"], "trip_id": row["trip_id"],
        "supplier": trip["supplier"], "served_on": trip["served_on"],
        "district": trip["district"], "menu_id": row["menu_id"],
        "menu_revision": row["menu_revision"], "stock_revision": row["stock_revision"],
        "servings": row["servings"], "meal_cents": row["meal_cents"],
        "vehicle_share_cents": row["vehicle_share_cents"], "total_cents": row["total_cents"],
        "status": "locked",
    }


def get_lock(db, data):
    request_id = key(data.get("request_id"), "request_id")
    row = db.execute("SELECT * FROM pool_locks WHERE request_id = ?",
                     (request_id,)).fetchone()
    if row is None:
        raise ValueError(f"no locked carpool order for request: {request_id}")
    trip = db.execute("SELECT * FROM pool_trips WHERE trip_id = ?",
                      (row["trip_id"],)).fetchone()
    return _lock_view(db, row, trip)


def read_carpool(db, data):
    """Read back every order sharing the vehicle: locked menus, fees and open requests."""
    trip = load_trip(db, data)
    locks = db.execute("""
        SELECT * FROM pool_locks WHERE trip_id = ? ORDER BY request_id
    """, (trip["trip_id"],)).fetchall()
    orders = [_lock_view(db, row, trip) for row in locks]
    locked_fee = sum(order["vehicle_share_cents"] for order in orders)
    open_rows = open_inquiries(db, trip["trip_id"])
    return {
        "trip_id": trip["trip_id"], "supplier": trip["supplier"],
        "served_on": trip["served_on"], "district": trip["district"],
        "trip_revision": trip["revision"], "vehicle_fee_cents": trip["vehicle_fee_cents"],
        "locked_vehicle_cents": locked_fee,
        "remaining_vehicle_cents": trip["vehicle_fee_cents"] - locked_fee,
        "locked_orders": orders,
        "open_request_ids": [row["request_id"] for row in open_rows],
    }
