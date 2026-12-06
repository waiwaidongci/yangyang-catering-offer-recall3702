from service.domain import offers, territory

from tests.test_territory import MENU, TERRITORY, Workspace


class OfferTests(Workspace):
    def test_total_includes_delivery(self):
        self.assertEqual(offers.Offer.parse(MENU).quote(60), 108500)

    def test_offer_exposes_previous_terms_after_reprice(self):
        offers.publish(self.db, {**MENU, "revision": 2, "price_cents": 2000})
        self.assertEqual(offers.get(self.db, {"offer_id": "harbor", "revision": 1})["price_cents"], 1800)
        self.assertEqual(offers.revisions(self.db, MENU)["current_revision"], 2)

    def test_same_offer_version_cannot_change_terms(self):
        with self.assertRaisesRegex(ValueError, "conflicts"):
            offers.publish(self.db, {**MENU, "price_cents": 1900})

    def test_offer_district_must_exist(self):
        with self.assertRaisesRegex(ValueError, "all offer districts"):
            offers.publish(self.db, {**MENU, "revision": 2, "districts": ["unserved"]})

    def test_menu_guarantees_sane_size_range(self):
        with self.assertRaisesRegex(ValueError, "maximum"):
            offers.publish(self.db, {**MENU, "minimum": 400})

    def test_offer_start_end_validated(self):
        with self.assertRaisesRegex(ValueError, "precedes"):
            offers.publish(self.db, {**MENU, "end": "2026-11-01"})

    def test_offer_cannot_move_to_another_region(self):
        territory.publish(self.db, {"region": "hill", "revision": 1, "districts": ["park"]})
        with self.assertRaisesRegex(ValueError, "region cannot change"):
            offers.publish(self.db, {**MENU, "region": "hill", "revision": 2, "districts": ["park"]})
        self.assertEqual(offers.by_region(self.db, "hill"), [])
        self.assertEqual(offers.get(self.db, MENU)["region"], "port")

    def test_offer_snapshot_remains_idempotent_after_coverage_shrinks(self):
        territory.publish(self.db, {**TERRITORY, "revision": 2, "districts": ["park"]})
        same = offers.publish(self.db, {**MENU, "districts": ["park", "pier"], "diets": ["halal", "vegan"]})
        self.assertEqual(same["revision"], 1)
        self.assertEqual(same["districts"], ["park", "pier"])
        self.assertEqual(len(offers.revisions(self.db, MENU)["versions"]), 1)

    def test_failed_revision_does_not_corrupt_previous_terms(self):
        with self.assertRaisesRegex(ValueError, "must follow"):
            offers.publish(self.db, {**MENU, "revision": 3})
        self.assertEqual(offers.get(self.db, {"offer_id": "harbor"})["revision"], 1)
        with self.assertRaisesRegex(ValueError, "unknown offer revision"):
            offers.get(self.db, {"offer_id": "harbor", "revision": 3})

    def test_offer_availability_terms_and_fee_boundaries_are_validated(self):
        for field, value in (("price_cents", 0), ("delivery_cents", -1), ("notice_days", 31),
                             ("active", 1), ("diets", ["vegan", "vegan"])):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, field):
                offers.Offer.parse({**MENU, field: value})

    def test_every_immutable_field_survives_payload_round_trip(self):
        offers.publish(self.db, {**MENU, "revision": 2, "diets": [], "active": False,
                                 "delivery_cents": 0, "name": "  School Lunch  "})
        current = offers.get(self.db, {"offer_id": "harbor"})
        self.assertEqual((current["active"], current["name"], current["diets"]), (False, "School Lunch", []))
        self.assertEqual(offers.Offer.parse(current).quote(20), MENU["price_cents"] * 20)
        self.assertEqual(offers.get(self.db, MENU)["name"], "Hot Lunch")
