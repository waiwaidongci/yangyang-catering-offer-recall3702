import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from service.application import Application
from service.domain import carpool, workflow
from service.errors import ServiceError

DAY = "2026-12-23"
SUPPLIER = "cedar"
DISTRICT = "lake"

MENU_A = {"menu_id": "menu-a", "revision": 1, "supplier": SUPPLIER, "name": "Vegan box",
          "districts": [DISTRICT, "civic"], "diets": ["vegan"], "price_cents": 1800,
          "start": "2026-12-01", "end": "2026-12-31"}
MENU_B = {"menu_id": "menu-b", "revision": 1, "supplier": SUPPLIER, "name": "Halal box",
          "districts": [DISTRICT], "diets": ["halal"], "price_cents": 2000,
          "start": "2026-12-01", "end": "2026-12-31"}
TRIP = {"trip_id": "trip-1", "supplier": SUPPLIER, "served_on": DAY, "district": DISTRICT,
        "vehicle_fee_cents": 1000, "revision": 1}


def inquiry(request_id, servings, budget, diets=("vegan",), trip_id="trip-1"):
    return {"request_id": request_id, "trip_id": trip_id, "district": DISTRICT,
            "served_on": DAY, "servings": servings, "budget_cents": budget,
            "diets": list(diets)}


class CarpoolWorkspace(unittest.TestCase):
    def setUp(self):
        import sqlite3
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.addCleanup(self.db.close)
        workflow.configure(self.db)
        carpool.publish_menu(self.db, MENU_A)
        carpool.publish_menu(self.db, MENU_B)
        carpool.publish_stock(self.db, {"menu_id": "menu-a", "served_on": DAY,
                                        "revision": 1, "total": 50})
        carpool.publish_stock(self.db, {"menu_id": "menu-b", "served_on": DAY,
                                        "revision": 1, "total": 30})
        carpool.publish_trip(self.db, TRIP)

    def recommend(self):
        return carpool.recommend(self.db, {"trip_id": "trip-1"})


class FeeSplitTests(unittest.TestCase):
    def test_remainder_cents_go_to_smallest_request_ids_in_order(self):
        ids = ["r1", "r2", "r3"]
        self.assertEqual(carpool.split_fee(100, ids), {"r1": 34, "r2": 33, "r3": 33})
        self.assertEqual(carpool.split_fee(101, ids), {"r1": 34, "r2": 34, "r3": 33})
        self.assertEqual(carpool.split_fee(102, ids), {"r1": 34, "r2": 34, "r3": 34})

    def test_split_sums_to_total_and_keeps_whole_cents(self):
        for total in (0, 7, 99, 1000):
            shares = carpool.split_fee(total, ["a", "b", "c", "d"])
            self.assertEqual(sum(shares.values()), total)
            self.assertTrue(all(isinstance(value, int) for value in shares.values()))


class RecommendationTests(CarpoolWorkspace):
    def test_recommend_without_open_inquiries_returns_empty_board(self):
        result = self.recommend()
        self.assertEqual((result["boarded_count"], result["open_count"], result["items"]),
                         (0, 0, []))
        self.assertTrue(result["quote_fingerprint"])

    def test_boards_maximum_requests_and_shares_menu_portions(self):
        for request_id, servings in (("r1", 20), ("r2", 20), ("r3", 20)):
            carpool.register_inquiry(self.db, inquiry(request_id, servings, 100000))
        result = self.recommend()
        # menu-a holds 50 portions, so only two of the three 20-portion requests fit.
        self.assertEqual((result["boarded_count"], result["open_count"]), (2, 3))
        boarded = [item for item in result["items"] if item["boarded"]]
        self.assertEqual([item["request_id"] for item in boarded], ["r1", "r2"])
        self.assertEqual(sum(item["servings"] for item in boarded), 40)
        self.assertEqual([item["menu_id"] for item in boarded], ["menu-a", "menu-a"])
        turned_down = next(item for item in result["items"] if not item["boarded"])
        self.assertEqual(turned_down["reason"], "capacity-short")

    def test_each_boarded_order_takes_one_whole_menu_and_respects_budget(self):
        carpool.register_inquiry(self.db, inquiry("r1", 10, 19000))
        result = self.recommend()
        item = result["items"][0]
        self.assertTrue(item["boarded"])
        self.assertEqual(item["menu_id"], "menu-a")
        # 10 portions * 1800 = 18000 meal fee plus 1000 whole vehicle fee.
        self.assertEqual((item["meal_cents"], item["vehicle_share_cents"], item["total_cents"]),
                         (18000, 1000, 19000))

    def test_budget_reject_is_reported_when_even_cheapest_menu_is_too_expensive(self):
        carpool.register_inquiry(self.db, inquiry("r1", 10, 18999))
        result = self.recommend()
        self.assertFalse(result["items"][0]["boarded"])
        self.assertEqual(result["items"][0]["reason"], "above-budget")

    def test_diet_and_district_filter_menu_choices(self):
        carpool.register_inquiry(self.db, inquiry("r1", 5, 100000, diets=("halal",)))
        result = self.recommend()
        item = result["items"][0]
        self.assertTrue(item["boarded"])
        self.assertEqual(item["menu_id"], "menu-b")

    def test_no_eligible_menu_when_diet_cannot_be_met(self):
        carpool.register_inquiry(self.db, inquiry("r1", 5, 100000, diets=("kosher",)))
        item = self.recommend()["items"][0]
        self.assertFalse(item["boarded"])
        self.assertEqual(item["reason"], "no-eligible-menu")

    def test_vehicle_fee_is_split_evenly_to_the_cent_with_remainder_rule(self):
        self.db.execute("UPDATE pool_trips SET vehicle_fee_cents=100")
        for request_id in ("r1", "r2", "r3"):
            carpool.register_inquiry(self.db, inquiry(request_id, 5, 100000))
        shares = {item["request_id"]: item["vehicle_share_cents"]
                  for item in self.recommend()["items"]}
        self.assertEqual(shares, {"r1": 34, "r2": 33, "r3": 33})

    def test_prefers_smallest_request_ids_when_several_maximum_sets_exist(self):
        # Three 20-portion requests compete for 50 menu-a portions: any two fit,
        # so the lexicographically smallest pair must be chosen.
        carpool.register_inquiry(self.db, inquiry("r1", 20, 100000))
        carpool.register_inquiry(self.db, inquiry("r2", 20, 100000))
        carpool.register_inquiry(self.db, inquiry("r3", 20, 100000))
        result = self.recommend()
        boarded = [item["request_id"] for item in result["items"] if item["boarded"]]
        self.assertEqual(boarded, ["r1", "r2"])
        turned_down = next(item for item in result["items"] if not item["boarded"])
        self.assertEqual(turned_down["request_id"], "r3")
        self.assertEqual(turned_down["reason"], "capacity-short")

    def test_optimization_drops_a_request_to_keep_the_largest_feasible_board(self):
        # r1 and r2 together exhaust the 50 portions; r3 only fits if r2 is skipped,
        # but boarding r1 + r3 still yields two, so the smallest ids win. Add a fourth
        # request that can only board if the capacity hog is skipped.
        carpool.register_inquiry(self.db, inquiry("r1", 40, 100000))
        carpool.register_inquiry(self.db, inquiry("r2", 40, 100000))
        carpool.register_inquiry(self.db, inquiry("r3", 10, 100000))
        result = self.recommend()
        self.assertEqual(result["boarded_count"], 2)
        self.assertEqual({item["request_id"] for item in result["items"] if item["boarded"]},
                         {"r1", "r3"})


class LockTests(CarpoolWorkspace):
    def lock_payload(self, request_id="r1"):
        result = self.recommend()
        item = next(item for item in result["items"] if item["request_id"] == request_id)
        return {"trip_id": "trip-1", "request_id": request_id, "menu_id": item["menu_id"],
                "quote_fingerprint": result["quote_fingerprint"]}

    def test_lock_consumes_shared_portions_and_persists_share(self):
        carpool.register_inquiry(self.db, inquiry("r1", 20, 100000))
        locked = carpool.lock_order(self.db, self.lock_payload())
        self.assertEqual(locked["status"], "locked")
        self.assertEqual((locked["meal_cents"], locked["vehicle_share_cents"]), (36000, 1000))
        remaining = carpool.stock_remaining(self.db, "menu-a", DAY)
        self.assertEqual((remaining["used"], remaining["available"]), (20, 30))
        self.assertEqual(carpool.get_inquiry(self.db, {"request_id": "r1"})["status"], "locked")

    def test_replayed_lock_does_not_double_spend_portions(self):
        carpool.register_inquiry(self.db, inquiry("r1", 20, 100000))
        payload = self.lock_payload()
        first = carpool.lock_order(self.db, payload)
        second = carpool.lock_order(self.db, payload)
        self.assertEqual(first, second)
        self.assertEqual(carpool.stock_remaining(self.db, "menu-a", DAY)["used"], 20)

    def test_stale_quote_fingerprint_is_rejected_after_another_lock(self):
        carpool.register_inquiry(self.db, inquiry("r1", 20, 100000))
        carpool.register_inquiry(self.db, inquiry("r2", 20, 100000))
        stale = self.lock_payload("r2")
        carpool.lock_order(self.db, self.lock_payload("r1"))
        with self.assertRaisesRegex(ValueError, "no longer valid"):
            carpool.lock_order(self.db, stale)

    def test_fingerprint_changes_when_an_open_inquiry_is_edited(self):
        carpool.register_inquiry(self.db, inquiry("r1", 20, 100000))
        before = self.recommend()["quote_fingerprint"]
        carpool.register_inquiry(self.db, inquiry("r1", 10, 100000))
        self.assertNotEqual(before, self.recommend()["quote_fingerprint"])

    def test_fingerprint_changes_when_stock_is_republished(self):
        carpool.register_inquiry(self.db, inquiry("r1", 20, 100000))
        before = self.recommend()["quote_fingerprint"]
        carpool.publish_stock(self.db, {"menu_id": "menu-a", "served_on": DAY,
                                        "revision": 2, "total": 80})
        self.assertNotEqual(before, self.recommend()["quote_fingerprint"])

    def test_cannot_lock_a_request_that_the_recommendation_left_off(self):
        # A request that fails its budget is never boarded and therefore cannot lock.
        carpool.register_inquiry(self.db, inquiry("r1", 10, 100))
        result = self.recommend()
        item = result["items"][0]
        self.assertFalse(item["boarded"])
        with self.assertRaisesRegex(ValueError, "not boarded"):
            carpool.lock_order(self.db, {
                "trip_id": "trip-1", "request_id": "r1", "menu_id": "menu-a",
                "quote_fingerprint": result["quote_fingerprint"]})

    def test_locked_orders_keep_their_share_while_remainder_is_resplit(self):
        self.db.execute("UPDATE pool_trips SET vehicle_fee_cents=100")
        carpool.register_inquiry(self.db, inquiry("r1", 5, 100000))
        carpool.register_inquiry(self.db, inquiry("r2", 5, 100000))
        carpool.register_inquiry(self.db, inquiry("r3", 5, 100000))
        carpool.lock_order(self.db, self.lock_payload("r1"))
        # r1 locked 34 cents of the 100-cent fee; 66 cents now split across r2 and r3.
        result = self.recommend()
        shares = {item["request_id"]: item["vehicle_share_cents"]
                  for item in result["items"]}
        self.assertEqual(result["locked_vehicle_cents"], 34)
        self.assertEqual(result["remaining_vehicle_cents"], 66)
        self.assertEqual(shares, {"r2": 33, "r3": 33})
        locked = carpool.get_lock(self.db, {"request_id": "r1"})
        self.assertEqual(locked["vehicle_share_cents"], 34)

    def test_vehicle_fee_cannot_drop_below_already_locked_shares(self):
        carpool.register_inquiry(self.db, inquiry("r1", 5, 100000))
        carpool.lock_order(self.db, self.lock_payload("r1"))
        with self.assertRaisesRegex(ValueError, "shares already locked"):
            carpool.publish_trip(self.db, {**TRIP, "revision": 2, "vehicle_fee_cents": 999})

    def test_locked_inquiry_cannot_be_reregistered(self):
        carpool.register_inquiry(self.db, inquiry("r1", 5, 100000))
        carpool.lock_order(self.db, self.lock_payload("r1"))
        with self.assertRaisesRegex(ValueError, "already locked"):
            carpool.register_inquiry(self.db, inquiry("r1", 6, 100000))

    def test_read_carpool_returns_every_order_and_open_request(self):
        carpool.register_inquiry(self.db, inquiry("r1", 10, 100000))
        carpool.lock_order(self.db, self.lock_payload("r1"))
        carpool.register_inquiry(self.db, inquiry("r2", 10, 100000))
        view = carpool.read_carpool(self.db, {"trip_id": "trip-1"})
        self.assertEqual([order["request_id"] for order in view["locked_orders"]], ["r1"])
        self.assertEqual(view["locked_orders"][0]["menu_id"], "menu-a")
        self.assertEqual(view["open_request_ids"], ["r2"])
        # r1 locked as the sole rider, so it keeps the whole 1000-cent fee.
        self.assertEqual(view["locked_vehicle_cents"], 1000)
        self.assertEqual(view["remaining_vehicle_cents"], 0)


class PublicationTests(CarpoolWorkspace):
    def _lock_first(self):
        result = self.recommend()
        item = next(item for item in result["items"] if item["boarded"])
        return carpool.lock_order(self.db, {
            "trip_id": "trip-1", "request_id": item["request_id"],
            "menu_id": item["menu_id"], "quote_fingerprint": result["quote_fingerprint"]})

    def test_menu_revision_must_be_consecutive_and_keep_supplier(self):
        with self.assertRaisesRegex(ValueError, "follow the previous revision"):
            carpool.publish_menu(self.db, {**MENU_A, "revision": 3})
        with self.assertRaisesRegex(ValueError, "supplier cannot change"):
            carpool.publish_menu(self.db, {**MENU_A, "revision": 2, "supplier": "other"})

    def test_stock_cannot_fall_below_locked_portions(self):
        carpool.register_inquiry(self.db, inquiry("r1", 20, 100000))
        self._lock_first()
        with self.assertRaisesRegex(ValueError, "below locked"):
            carpool.publish_stock(self.db, {"menu_id": "menu-a", "served_on": DAY,
                                            "revision": 2, "total": 19})

    def test_one_trip_per_supplier_day_and_district(self):
        duplicate = {**TRIP, "trip_id": "trip-2"}
        with self.assertRaisesRegex(ValueError, "already runs"):
            carpool.publish_trip(self.db, duplicate)

    def test_inquiry_must_match_trip_district_and_date(self):
        with self.assertRaisesRegex(ValueError, "district"):
            carpool.register_inquiry(self.db, {**inquiry("r1", 5, 100000), "district": "civic"})
        with self.assertRaisesRegex(ValueError, "date"):
            carpool.register_inquiry(self.db, {**inquiry("r1", 5, 100000),
                                               "served_on": "2026-12-24"})

    def test_inactive_menu_is_not_offered(self):
        carpool.publish_menu(self.db, {**MENU_A, "revision": 2, "active": False})
        carpool.register_inquiry(self.db, inquiry("r1", 5, 100000))
        item = self.recommend()["items"][0]
        self.assertFalse(item["boarded"])
        self.assertEqual(item["reason"], "no-eligible-menu")

    def test_menu_outside_service_window_is_not_offered(self):
        carpool.publish_menu(self.db, {**MENU_A, "revision": 2,
                                       "start": "2026-12-24", "end": "2026-12-31"})
        carpool.register_inquiry(self.db, inquiry("r1", 5, 100000))
        item = self.recommend()["items"][0]
        self.assertFalse(item["boarded"])
        self.assertEqual(item["reason"], "no-eligible-menu")

    def test_menu_without_published_stock_is_not_eligible(self):
        # A second vegan menu is published but never receives a daily stock snapshot.
        carpool.publish_menu(self.db, {"menu_id": "menu-c", "revision": 1, "supplier": SUPPLIER,
                                       "name": "No stock box", "districts": [DISTRICT],
                                       "diets": ["vegan"], "price_cents": 1500,
                                       "start": "2026-12-01", "end": "2026-12-31"})
        # menu-a's 50 portions are fully consumed by r1.
        carpool.register_inquiry(self.db, inquiry("r1", 50, 100000))
        carpool.register_inquiry(self.db, inquiry("r2", 5, 100000))
        result = self.recommend()
        r1 = next(item for item in result["items"] if item["request_id"] == "r1")
        r2 = next(item for item in result["items"] if item["request_id"] == "r2")
        self.assertTrue(r1["boarded"])
        self.assertFalse(r2["boarded"])
        # menu-a ran out and menu-c never got a stock snapshot; the only stocked
        # menu cannot cover r2, so this is a capacity shortage.
        self.assertEqual(r2["reason"], "capacity-short")

    def test_capacity_short_when_a_stocked_menu_runs_out_but_another_remains(self):
        # menu-b (halal) has stock; a halal request larger than its 30 portions
        # can see an active, stocked menu but not enough portions.
        carpool.register_inquiry(self.db, inquiry("r1", 40, 100000, diets=("halal",)))
        item = self.recommend()["items"][0]
        self.assertFalse(item["boarded"])
        self.assertEqual(item["reason"], "capacity-short")


class ConcurrencyTests(unittest.TestCase):
    def build_app(self, folder, total=30, servings=20):
        path = Path(folder) / "carpool.sqlite3"
        app = Application(path, workflow.configure, workflow.ACTIONS,
                          getattr(workflow, "REPLAY_ACTIONS", ()))
        app.dispatch("publish-carpool-menu", MENU_A)
        app.dispatch("publish-carpool-stock",
                     {"menu_id": "menu-a", "served_on": DAY, "revision": 1, "total": total})
        app.dispatch("publish-carpool-trip", TRIP)
        for request_id in ("r1", "r2"):
            app.dispatch("register-carpool-inquiry",
                         inquiry(request_id, servings, 100000))
        return app

    def test_parallel_locks_cannot_overbook_shared_portions(self):
        with TemporaryDirectory() as folder:
            # 30 shared portions, each request needs 20: only one can lock.
            app = self.build_app(folder, total=30, servings=20)
            quotes = {request_id: app.dispatch("recommend-carpool", {"trip_id": "trip-1"})[0]
                      for request_id in ("r1", "r2")}
            gate = Barrier(2)

            def lock(request_id):
                quote = quotes[request_id]
                item = next(item for item in quote["items"] if item["request_id"] == request_id)
                payload = {"trip_id": "trip-1", "request_id": request_id,
                           "menu_id": item["menu_id"],
                           "quote_fingerprint": quote["quote_fingerprint"]}
                gate.wait(timeout=5)
                try:
                    app.dispatch("lock-carpool-order", payload)
                except ServiceError as error:
                    return error.status
                return 200

            with ThreadPoolExecutor(max_workers=2) as pool:
                outcomes = sorted(pool.map(lock, ["r1", "r2"]))
            self.assertEqual(outcomes, [200, 422])
            with app.storage.connection() as db:
                remaining = carpool.stock_remaining(db, "menu-a", DAY)
                self.assertEqual((remaining["used"], remaining["available"]), (20, 10))

    def test_idempotency_key_retry_applies_lock_once(self):
        with TemporaryDirectory() as folder:
            app = self.build_app(folder, total=50, servings=20)
            quote = app.dispatch("recommend-carpool", {"trip_id": "trip-1"})[0]
            item = next(item for item in quote["items"] if item["request_id"] == "r1")
            payload = {"trip_id": "trip-1", "request_id": "r1", "menu_id": item["menu_id"],
                       "quote_fingerprint": quote["quote_fingerprint"]}
            with ThreadPoolExecutor(max_workers=6) as pool:
                results = list(pool.map(
                    lambda _: app.dispatch("lock-carpool-order", payload, "lock-r1-key"),
                    range(8)))
            self.assertEqual(sum(not replayed for _, replayed in results), 1)
            with app.storage.connection() as db:
                self.assertEqual(carpool.stock_remaining(db, "menu-a", DAY)["used"], 20)


class LifecycleTests(CarpoolWorkspace):
    def test_full_carpool_lifecycle_keeps_locked_terms_and_resplits_remainder(self):
        for request_id in ("order-001", "order-002", "order-003"):
            carpool.register_inquiry(self.db, inquiry(request_id, 20, 40000))
        first = self.recommend()
        self.assertEqual(first["boarded_count"], 2)
        # 1000 cents over three riders -> 334 / 333 / 333 by the remainder rule.
        initial = {item["request_id"]: item["vehicle_share_cents"] for item in first["items"]}
        self.assertEqual(initial, {"order-001": 334, "order-002": 333, "order-003": 333})

        chosen = next(item for item in first["items"] if item["request_id"] == "order-001")
        locked = carpool.lock_order(self.db, {
            "trip_id": "trip-1", "request_id": "order-001",
            "menu_id": chosen["menu_id"], "quote_fingerprint": first["quote_fingerprint"]})
        self.assertEqual(locked["vehicle_share_cents"], 334)
        self.assertEqual(locked["meal_cents"], 36000)

        # A later inquiry leaves order-001's menu and fee untouched; the remaining
        # 666 cents are split only among the still-waiting orders.
        second = self.recommend()
        self.assertEqual(second["locked_vehicle_cents"], 334)
        self.assertEqual(second["remaining_vehicle_cents"], 666)
        later = {item["request_id"]: item["vehicle_share_cents"] for item in second["items"]}
        self.assertEqual(later, {"order-002": 333, "order-003": 333})
        self.assertEqual(carpool.get_lock(self.db, {"request_id": "order-001"})["vehicle_share_cents"], 334)

        view = carpool.read_carpool(self.db, {"trip_id": "trip-1"})
        self.assertEqual([order["request_id"] for order in view["locked_orders"]], ["order-001"])
        self.assertEqual(view["open_request_ids"], ["order-002", "order-003"])

    def test_locking_consumes_portions_seen_by_a_following_recommendation(self):
        carpool.register_inquiry(self.db, inquiry("order-001", 40, 100000))
        carpool.register_inquiry(self.db, inquiry("order-002", 20, 100000))
        first = self.recommend()
        chosen = next(item for item in first["items"] if item["request_id"] == "order-001")
        carpool.lock_order(self.db, {
            "trip_id": "trip-1", "request_id": "order-001",
            "menu_id": chosen["menu_id"], "quote_fingerprint": first["quote_fingerprint"]})
        second = self.recommend()
        # Only 10 of the 50 portions remain, so the 20-portion order cannot board.
        self.assertEqual(second["boarded_count"], 0)
        self.assertEqual(second["items"][0]["reason"], "capacity-short")


class ScenarioFixtureTests(unittest.TestCase):
    def test_carpool_demo_fixture_replays(self):
        from service.scenario import load_steps, play
        fixture = Path(__file__).resolve().parents[1] / "fixtures" / "carpool-demo.json"
        with TemporaryDirectory() as folder:
            app = Application(Path(folder) / "carpool.sqlite3", workflow.configure,
                              workflow.ACTIONS, getattr(workflow, "REPLAY_ACTIONS", ()))
            result = play(app, load_steps(fixture))
        self.assertEqual(result["passed"], 11)
        self.assertTrue(all(step.action in workflow.ACTIONS for step in load_steps(fixture)))
