"""Version delivery territories and validate quote-request boundaries."""

import json
import re
from datetime import date
from dataclasses import dataclass


KEY = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
MAX_DISTRICTS = 32


def key(value, name):
    if not isinstance(value, str) or not KEY.fullmatch(value):
        raise ValueError(f"{name} must be a lowercase code of at most 48 characters")
    return value


def text(value, name, maximum=160):
    if not isinstance(value, str):
        raise ValueError(f"{name} must be text")
    result = value.strip()
    if not result or len(result) > maximum:
        raise ValueError(f"{name} must contain 1 to {maximum} characters")
    return result


def integer(value, name, minimum=0, maximum=1000000):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer from {minimum} to {maximum}")
    return value


def day(value, name):
    if not isinstance(value, str):
        raise ValueError(f"{name} must be an ISO calendar date")
    try:
        result = date.fromisoformat(value)
    except ValueError as error:
        raise ValueError(f"{name} must be an ISO calendar date") from error
    if result.isoformat() != value:
        raise ValueError(f"{name} must be an ISO calendar date")
    return result


def codes(values, name, maximum=MAX_DISTRICTS):
    if not isinstance(values, list) or len(values) > maximum:
        raise ValueError(f"{name} must be a list of at most {maximum} codes")
    cleaned = [key(value, name) for value in values]
    if len(cleaned) != len(set(cleaned)):
        raise ValueError(f"{name} contains duplicate codes")
    return tuple(sorted(cleaned))


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS catering_territories(
            region TEXT PRIMARY KEY,
            revision INTEGER NOT NULL CHECK(revision > 0),
            districts TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS catering_territory_history(
            region TEXT NOT NULL REFERENCES catering_territories(region),
            revision INTEGER NOT NULL,
            districts TEXT NOT NULL,
            PRIMARY KEY(region, revision)
        )
    """)


def read(db, region):
    row = db.execute(
        "SELECT * FROM catering_territories WHERE region = ?", (region,),
    ).fetchone()
    if row is None:
        raise ValueError(f"unknown delivery region: {region}")
    return {"region": row["region"], "revision": row["revision"], "districts": json.loads(row["districts"])}


def publish(db, data):
    region = key(data.get("region"), "region")
    revision = integer(data.get("revision"), "revision", 1)
    districts = codes(data.get("districts"), "districts")
    if not districts:
        raise ValueError("delivery territory must have at least one district")
    encoded = json.dumps(districts, separators=(",", ":"))
    previous = db.execute("SELECT * FROM catering_territories WHERE region = ?", (region,)).fetchone()
    if previous:
        if previous["revision"] == revision and previous["districts"] == encoded:
            return read(db, region)
        if revision != previous["revision"] + 1:
            raise ValueError("territory revision must increment by one")
        db.execute("UPDATE catering_territories SET revision = ?, districts = ? WHERE region = ?",
                   (revision, encoded, region))
    else:
        if revision != 1:
            raise ValueError("first territory revision must be one")
        db.execute("INSERT INTO catering_territories VALUES(?, ?, ?)", (region, revision, encoded))
    db.execute("INSERT INTO catering_territory_history VALUES(?, ?, ?)", (region, revision, encoded))
    return read(db, region)


def history(db, data):
    region = key(data.get("region"), "region")
    read(db, region)
    entries = db.execute("""
        SELECT revision, districts FROM catering_territory_history
        WHERE region = ? ORDER BY revision
    """, (region,))
    return {"region": region, "revisions": [
        {"revision": row["revision"], "districts": json.loads(row["districts"])} for row in entries
    ]}


@dataclass(frozen=True)
class QuoteRequest:
    region: str
    district: str
    served_on: str
    ordered_on: str
    servings: int
    budget_cents: int
    diets: tuple[str, ...]
    limit: int
    name_query: str
    notice_days: int

    @classmethod
    def parse(cls, data):
        served = day(data.get("served_on"), "served_on")
        ordered = day(data.get("ordered_on"), "ordered_on")
        days = (served - ordered).days
        if not 0 <= days <= 90:
            raise ValueError("delivery date must be within 90 days after the quote")
        query = data.get("name_query", "")
        if not isinstance(query, str) or len(query) > 100:
            raise ValueError("name_query must contain at most 100 characters")
        return cls(
            key(data.get("region"), "region"), key(data.get("district"), "district"),
            served.isoformat(), ordered.isoformat(),
            integer(data.get("servings"), "servings", 1, 20000),
            integer(data.get("budget_cents"), "budget_cents", 1, 100000000),
            codes(data.get("diets", []), "diets", 12),
            integer(data.get("limit", 12), "limit", 1, 100), query.strip().casefold(), days,
        )
