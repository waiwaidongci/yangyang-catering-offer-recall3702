from service.domain import capacity, commitments, offers, territory

from tests.test_territory import BOOKING, MENU, QUOTE, ROOM, TERRITORY, Workspace


class CapacityTests(Workspace):
    def test_new_capacity_fills_one_delivery_date_only(self):
        self.assertEqual(capacity.get(self.db, ROOM)["available"], 100)
        self.assertIsNone(capacity.inspect(self.db, "harbor", "2026-12-16"))

    def test_block_then_restore_keeps_capacity_history(self):
        capacity.publish(self.db, {**ROOM, "revision": 2, "blocked": True})
        self.assertEqual(capacity.get(self.db, ROOM)["available"], 0)
        capacity.publish(self.db, {**ROOM, "revision": 3, "total": 120})
        self.assertEqual([r["blocked"] for r in capacity.history(self.db, ROOM)["snapshots"]], [False, True, False])

    def test_cannot_reduce_below_existing_holds(self):
        commitments.hold(self.db, BOOKING)
        with self.assertRaisesRegex(ValueError, "below held"):
            capacity.publish(self.db, {**ROOM, "revision": 2, "total": 59})

    def test_same_revision_cannot_change_blocked_state(self):
        with self.assertRaisesRegex(ValueError, "conflicts"):
            capacity.publish(self.db, {**ROOM, "blocked": True})

    def test_coverage_reports_uncommitted_capacity(self):
        commitments.hold(self.db, BOOKING)
        data = capacity.coverage(self.db, QUOTE)
        self.assertEqual((data["tracked_offers"], data["available_servings"]), (1, 40))

    def test_first_capacity_revision_must_be_one(self):
        with self.assertRaisesRegex(ValueError, "consecutive"):
            capacity.publish(self.db, {**ROOM, "served_on": "2026-12-16", "revision": 2})

    def test_blocked_capacity_retains_holds_and_reopens_after_release(self):
        commitments.hold(self.db, BOOKING)
        paused = capacity.publish(self.db, {**ROOM, "revision": 2, "blocked": True})
        self.assertEqual((paused["reserved"], paused["available"]), (60, 0))
        commitments.release(self.db, BOOKING)
        self.assertEqual(capacity.get(self.db, ROOM)["available"], 0)
        resumed = capacity.publish(self.db, {**ROOM, "revision": 3, "total": 42})
        self.assertEqual((resumed["reserved"], resumed["available"]), (0, 42))

    def test_identical_live_snapshot_recalculates_reservations(self):
        self.assertEqual(capacity.publish(self.db, ROOM)["available"], 100)
        commitments.hold(self.db, BOOKING)
        current = capacity.publish(self.db, ROOM)
        self.assertEqual(current["available"], 40)
        self.assertEqual(len(capacity.history(self.db, ROOM)["snapshots"]), 1)

    def test_compound_key_separates_supplier_date_and_offer(self):
        other_day = {**ROOM, "served_on": "2026-12-16", "total": 15}
        capacity.publish(self.db, other_day)
        offers.publish(self.db, {**MENU, "offer_id": "orchard"})
        capacity.publish(self.db, {**ROOM, "offer_id": "orchard", "total": 32, "blocked": True})
        rows = capacity.for_date(self.db, "port", ROOM["served_on"])
        self.assertEqual(set(rows), {"harbor", "orchard"})
        self.assertEqual(rows["orchard"]["available"], 0)
        self.assertEqual(capacity.get(self.db, other_day)["available"], 15)

    def test_region_coverage_includes_only_its_published_operational_rows(self):
        territory.publish(self.db, {**TERRITORY, "region": "inland"})
        offers.publish(self.db, {**MENU, "region": "inland", "offer_id": "inland-kitchen"})
        capacity.publish(self.db, {**ROOM, "offer_id": "inland-kitchen", "total": 35})
        capacity.publish(self.db, {**ROOM, "revision": 2, "blocked": True})
        report = capacity.coverage(self.db, QUOTE)
        self.assertEqual((report["tracked_offers"], report["blocked_offers"], report["available_servings"]), (1, 1, 0))
        self.assertEqual(report["items"][0]["offer_id"], "harbor")

    def test_invalid_capacity_request_does_not_create_snapshot(self):
        for extra in ({"total": True}, {"total": -1}, {"blocked": 0}, {"offer_id": "unknown"}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                capacity.publish(self.db, {**ROOM, "served_on": "2026-12-16", **extra})
        self.assertEqual(capacity.for_date(self.db, "port", "2026-12-16"), {})
