import sqlite3
import unittest

from service.domain import capacity, offers, territory, workflow


SERVICE_DATE = "2026-12-15"
TERRITORY = {"region": "port", "revision": 1, "districts": ["pier", "park"]}
MENU = {"offer_id": "harbor", "revision": 1, "supplier": "quince", "name": "Hot Lunch",
        "region": "port", "districts": ["pier", "park"], "diets": ["vegan", "halal"],
        "price_cents": 1800, "delivery_cents": 500, "minimum": 20, "maximum": 250,
        "notice_days": 2, "start": "2026-12-01", "end": "2026-12-31"}
ROOM = {"offer_id": "harbor", "served_on": SERVICE_DATE, "revision": 1, "total": 100}
QUOTE = {"region": "port", "district": "pier", "served_on": SERVICE_DATE,
         "ordered_on": "2026-12-12", "servings": 60, "budget_cents": 150000,
         "diets": ["halal"]}
BOOKING = {**QUOTE, "offer_id": "harbor", "booking_id": "hold-a",
           "expected_offer_revision": 1, "expected_capacity_revision": 1}


def connection():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    workflow.configure(db)
    return db


class Workspace(unittest.TestCase):
    def setUp(self):
        self.db = connection()
        self.addCleanup(self.db.close)
        territory.publish(self.db, TERRITORY)
        offers.publish(self.db, MENU)
        capacity.publish(self.db, ROOM)


class TerritoryTests(Workspace):
    def test_revision_history_stays_intact_after_coverage_change(self):
        territory.publish(self.db, {**TERRITORY, "revision": 2, "districts": ["park"]})
        self.assertEqual(territory.history(self.db, TERRITORY)["revisions"],
                         [{"revision": 1, "districts": ["park", "pier"]}, {"revision": 2, "districts": ["park"]}])

    def test_identical_revision_is_idempotent_after_reordering_districts(self):
        self.assertEqual(territory.publish(self.db, {**TERRITORY, "districts": ["park", "pier"]})["revision"], 1)

    def test_cannot_skip_territory_revision(self):
        with self.assertRaisesRegex(ValueError, "increment"):
            territory.publish(self.db, {**TERRITORY, "revision": 3})

    def test_boolean_is_not_a_serving_count(self):
        with self.assertRaisesRegex(ValueError, "servings"):
            territory.QuoteRequest.parse({**QUOTE, "servings": True})

    def test_reversed_delivery_date_fails(self):
        with self.assertRaisesRegex(ValueError, "90 days"):
            territory.QuoteRequest.parse({**QUOTE, "ordered_on": "2026-12-16"})

    def test_duplicate_territory_codes_fail(self):
        with self.assertRaisesRegex(ValueError, "duplicate"):
            territory.publish(self.db, {"region": "other", "revision": 1, "districts": ["pier", "pier"]})

    def test_quote_dates_include_same_day_and_maximum_horizon(self):
        samples = [
            ("2026-12-15", 0),
            ("2026-09-16", 90),
        ]
        for quoted_at, days in samples:
            with self.subTest(quoted_at=quoted_at):
                result = territory.QuoteRequest.parse({**QUOTE, "ordered_on": quoted_at})
                self.assertEqual(result.notice_days, days)
        with self.assertRaisesRegex(ValueError, "90 days"):
            territory.QuoteRequest.parse({**QUOTE, "ordered_on": "2026-09-15"})

    def test_calendar_parser_rejects_compact_iso_and_week_dates(self):
        malformed = ("20261215", "2026-W51-2", "2026-12-5", "2026-02-29")
        for value in malformed:
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "ISO calendar"):
                territory.QuoteRequest.parse({**QUOTE, "served_on": value})

    def test_invalid_region_publication_leaves_no_history(self):
        for revision, districts in ((2, ["other"]), (1, [])):
            with self.subTest(revision=revision), self.assertRaises(ValueError):
                territory.publish(self.db, {"region": "interior", "revision": revision, "districts": districts})
        with self.assertRaisesRegex(ValueError, "unknown delivery"):
            territory.history(self.db, {"region": "interior"})
        self.assertEqual(territory.read(self.db, "port")["revision"], 1)

    def test_request_normalizes_case_and_sets_without_changing_query_limit(self):
        normalized = territory.QuoteRequest.parse({**QUOTE, "name_query": " HOT Lunch  ", "limit": 1,
                                                   "diets": ["vegan", "halal"]})
        self.assertEqual(normalized.name_query, "hot lunch")
        self.assertEqual(normalized.limit, 1)
        self.assertEqual(normalized.diets, ("halal", "vegan"))

    def test_codes_and_serving_ranges_reject_almost_valid_values(self):
        candidates = [
            ("region", "PORT"), ("district", "pier "), ("servings", 0), ("limit", 101),
            ("budget_cents", 1.2), ("diets", ["vegan"] * 13), ("name_query", "a" * 101),
        ]
        for field, value in candidates:
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, field):
                territory.QuoteRequest.parse({**QUOTE, field: value})
