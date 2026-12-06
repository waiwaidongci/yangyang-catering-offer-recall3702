from service.domain import capacity, commitments, offers, recall, territory

from tests.test_territory import BOOKING, MENU, QUOTE, ROOM, TERRITORY, Workspace


class RecallTests(Workspace):
    def test_recall_preserves_budget_and_diet_edges(self):
        self.assertEqual(recall.search(self.db, {**QUOTE, "budget_cents": 108500})["items"][0]["quote_cents"], 108500)
        self.assertEqual(recall.search(self.db, {**QUOTE, "diets": ["gluten-free"]})["excluded_counts"], {"unmatched-diet": 1})

    def test_territory_update_immediately_stops_unserved_recall(self):
        territory.publish(self.db, {**TERRITORY, "revision": 2, "districts": ["park"]})
        self.assertEqual(recall.search(self.db, QUOTE)["excluded_counts"], {"unserved-district": 1})

    def test_latest_inactive_offer_stops_recall_and_cannot_be_bypassed(self):
        offers.publish(self.db, {**MENU, "revision": 2, "active": False})
        explanation = recall.explain(self.db, {**QUOTE, "offer_id": "harbor", "revision": 1})
        self.assertEqual((explanation["reason"], explanation["offer_revision"]), ("offer-inactive", 2))

    def test_deduction_of_holds_can_remove_previously_recalled_offer(self):
        commitments.hold(self.db, BOOKING)
        self.assertEqual(recall.search(self.db, QUOTE)["excluded_counts"], {"capacity-short": 1})

    def test_live_capacity_missing_is_not_assumed_available(self):
        result = recall.search(self.db, {**QUOTE, "served_on": "2026-12-16"})
        self.assertEqual(result["excluded_counts"], {"capacity-missing": 1})

    def test_size_comparison_accounts_for_delivery_and_caps(self):
        result = recall.compare_serving_sizes(self.db, {**QUOTE, "sizes": [100, 20, 110]})
        self.assertEqual([r["eligible_count"] for r in result["sizes"]], [1, 0, 0])
        self.assertEqual(result["largest_quotable_size"], 20)

    def test_rank_orders_delivery_inclusive_price_capacity_and_code(self):
        for code, stock, meal, delivery in (
            ("clover", 150, 1800, 500),
            ("acre", 150, 1800, 500),
            ("basil", 200, 1700, 15000),
        ):
            offers.publish(self.db, {**MENU, "offer_id": code, "price_cents": meal, "delivery_cents": delivery})
            capacity.publish(self.db, {**ROOM, "offer_id": code, "total": stock})
        data = recall.search(self.db, {**QUOTE, "limit": 3})
        self.assertEqual([row["offer_id"] for row in data["items"]], ["acre", "clover", "harbor"])
        self.assertEqual(data["eligible_count"], 4)

    def test_eligibility_precedence_returns_first_business_failure(self):
        cases = [
            ({"ordered_on": "2026-12-14", "servings": 2, "diets": ["allergen-free"]}, "too-short-notice"),
            ({"servings": 2, "diets": ["allergen-free"]}, "party-size"),
            ({"diets": ["allergen-free"], "name_query": "soup"}, "unmatched-diet"),
            ({"name_query": "soup", "budget_cents": 1}, "query-mismatch"),
            ({"budget_cents": 108499}, "above-budget"),
        ]
        for extra, expected in cases:
            with self.subTest(extra=extra):
                explanation = recall.explain(self.db, {**QUOTE, **extra, "offer_id": "harbor"})
                self.assertEqual(explanation["reason"], expected)
                self.assertFalse(explanation["eligible"])

    def test_menu_boundary_notice_and_query_combine_deterministically(self):
        offers.publish(self.db, {**MENU, "revision": 2, "start": QUOTE["served_on"], "end": QUOTE["served_on"]})
        result = recall.search(self.db, {**QUOTE, "ordered_on": "2026-12-13", "name_query": "LUNCH hot"})
        self.assertEqual(result["items"][0]["revision"], 2)
        result = recall.search(self.db, {**QUOTE, "served_on": "2026-12-16"})
        self.assertEqual(result["excluded_counts"], {"outside-menu-window": 1})

    def test_size_comparison_validates_own_input_set(self):
        for sizes in ([], [60, 60], [True], list(range(1, 12)), [20001], "40"):
            with self.subTest(sizes=sizes), self.assertRaisesRegex(ValueError, "size"):
                recall.compare_serving_sizes(self.db, {**QUOTE, "sizes": sizes})

    def test_cross_region_offer_cannot_be_explained_or_booked_by_wrong_region(self):
        territory.publish(self.db, {**TERRITORY, "region": "inland"})
        bad = {**QUOTE, "region": "inland", "offer_id": "harbor"}
        self.assertEqual(recall.search(self.db, bad)["items"], [])
        with self.assertRaisesRegex(ValueError, "requested region"):
            recall.explain(self.db, bad)
