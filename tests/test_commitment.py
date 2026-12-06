import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from service.application import Application
from service.domain import capacity, commitments, offers, recall, territory, workflow
from service.errors import ServiceError

from tests.test_territory import BOOKING, MENU, QUOTE, ROOM, TERRITORY, Workspace, connection


class CommitmentTests(Workspace):
    def test_same_hold_id_and_payload_do_not_double_spend(self):
        first = commitments.hold(self.db, BOOKING)
        self.assertEqual(commitments.hold(self.db, BOOKING), first)
        self.assertEqual(capacity.get(self.db, ROOM)["reserved"], 60)

    def test_conflicting_replay_rejected(self):
        commitments.hold(self.db, BOOKING)
        with self.assertRaisesRegex(ValueError, "another quote"):
            commitments.hold(self.db, {**BOOKING, "servings": 61})

    def test_new_hold_cannot_book_stale_offer_version(self):
        offers.publish(self.db, {**MENU, "revision": 2})
        with self.assertRaisesRegex(ValueError, "offer revision changed"):
            commitments.hold(self.db, BOOKING)

    def test_new_hold_cannot_book_stale_capacity_version(self):
        capacity.publish(self.db, {**ROOM, "revision": 2})
        with self.assertRaisesRegex(ValueError, "capacity revision changed"):
            commitments.hold(self.db, BOOKING)

    def test_release_is_idempotent_and_restores_recall(self):
        commitments.hold(self.db, BOOKING)
        self.assertEqual(commitments.release(self.db, BOOKING)["status"], "released")
        self.assertEqual(commitments.release(self.db, BOOKING)["status"], "released")
        self.assertEqual(commitments.activity(self.db, BOOKING)["actions"], ["hold", "release"])
        self.assertEqual(recall.search(self.db, QUOTE)["eligible_count"], 1)

    def test_daily_holds_distinguish_held_and_released(self):
        commitments.hold(self.db, BOOKING)
        commitments.release(self.db, BOOKING)
        self.assertEqual(commitments.daily_holds(self.db, ROOM)["total_servings"], 0)
        self.assertEqual(commitments.daily_holds(self.db, {**ROOM, "status": "released"})["total_servings"], 60)


class IntegrationTests(Workspace):
    def test_fixture_replays_publication_hold_and_policy_changes(self):
        db = connection()
        self.addCleanup(db.close)
        workflow.configure(db)
        path = Path(__file__).resolve().parents[1] / "fixtures" / "demo.json"
        for step in json.loads(path.read_text()):
            with self.subTest(action=step["action"]):
                with db:
                    got = workflow.ACTIONS[step["action"]](db, step["data"])
                self.assertEqual({key: got[key] for key in step["expect"]}, step["expect"])

    def test_booking_survives_persistent_reopen_and_terms_change(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "quote.sqlite3"
            app = Application(path, workflow.configure, workflow.ACTIONS)
            for action, data in (("publish-territory", TERRITORY), ("publish-offer", MENU),
                                 ("publish-capacity", ROOM)):
                app.dispatch(action, data)
            first, _ = app.dispatch("hold-quote", BOOKING)
            reloaded = Application(path, workflow.configure, workflow.ACTIONS)
            reloaded.dispatch("publish-offer", {**MENU, "revision": 2, "price_cents": 1850})
            original, _ = reloaded.dispatch("hold-quote", BOOKING)
            self.assertEqual(first, original)
            self.assertEqual(original["quote_cents"], 108500)

    def test_parallel_consumers_cannot_overbook_a_limited_fulfillment_day(self):
        with TemporaryDirectory() as folder:
            app = Application(Path(folder) / "quote.sqlite3", workflow.configure, workflow.ACTIONS)
            for action, data in (("publish-territory", TERRITORY), ("publish-offer", MENU),
                                 ("publish-capacity", ROOM)):
                app.dispatch(action, data)

            gate = Barrier(2)

            def request(code):
                gate.wait(timeout=5)
                try:
                    app.dispatch("hold-quote", {**BOOKING, "booking_id": code})
                except ServiceError as error:
                    return error.status
                return 200

            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertEqual(sorted(pool.map(request, ["parallel-left", "parallel-right"])), [200, 422])
            with app.storage.connection() as db:
                stock = capacity.get(db, ROOM)
                self.assertEqual((stock["reserved"], stock["available"]), (60, 40))

    def test_released_booking_cannot_reactivate_by_replay(self):
        commitments.hold(self.db, BOOKING)
        first = commitments.release(self.db, BOOKING)
        capacity.publish(self.db, {**ROOM, "revision": 2, "total": 90})
        self.assertEqual(commitments.hold(self.db, BOOKING), first)
        self.assertEqual(capacity.get(self.db, ROOM)["reserved"], 0)

    def test_daily_ledger_respects_limit_and_retains_full_totals(self):
        for number in (3, 2, 1):
            commitments.hold(self.db, {**BOOKING, "booking_id": f"hold-{number}", "servings": 20})
        current = commitments.daily_holds(self.db, {**ROOM, "limit": 2})
        self.assertTrue(current["has_more"])
        self.assertEqual((current["total_servings"], current["total"]), (60, 3))
        self.assertEqual([row["booking_id"] for row in current["items"]], ["hold-1", "hold-2"])
