"""Expose the catering quote workflow to the service action dispatcher."""

from . import capacity, carpool, commitments, offers, recall, territory


def configure(db):
    territory.configure(db)
    offers.configure(db)
    capacity.configure(db)
    commitments.configure(db)
    carpool.configure(db)


ACTIONS = {
    "publish-territory": territory.publish,
    "territory-history": territory.history,
    "publish-offer": offers.publish,
    "get-offer": offers.get,
    "offer-revisions": offers.revisions,
    "publish-capacity": capacity.publish,
    "capacity-status": capacity.get,
    "capacity-history": capacity.history,
    "capacity-coverage": capacity.coverage,
    "recall-offers": recall.search,
    "explain-offer": recall.explain,
    "recall-policy": recall.policy,
    "compare-serving-sizes": recall.compare_serving_sizes,
    "hold-quote": commitments.hold,
    "get-quote-hold": commitments.get,
    "release-quote": commitments.release,
    "quote-hold-activity": commitments.activity,
    "daily-quote-holds": commitments.daily_holds,
    # Carpool group meals: one supplier, one day, one district, one vehicle.
    "publish-carpool-menu": carpool.publish_menu,
    "get-carpool-menu": carpool.get_menu,
    "publish-carpool-stock": carpool.publish_stock,
    "publish-carpool-trip": carpool.publish_trip,
    "read-carpool-trip": carpool.read_trip,
    "register-carpool-inquiry": carpool.register_inquiry,
    "get-carpool-inquiry": carpool.get_inquiry,
    "recommend-carpool": carpool.recommend,
    "lock-carpool-order": carpool.lock_order,
    "get-carpool-order": carpool.get_lock,
    "read-carpool": carpool.read_carpool,
}

# Reads and recommendations must observe fresh state, so they ignore
# Idempotency-Key. Mutating actions replay through service_receipt instead.
REPLAY_ACTIONS = tuple(name for name in ACTIONS if name not in {
    "get-offer", "offer-revisions", "capacity-status", "capacity-history",
    "capacity-coverage", "recall-offers", "explain-offer", "recall-policy",
    "compare-serving-sizes", "get-quote-hold", "quote-hold-activity",
    "daily-quote-holds", "territory-history",
    "get-carpool-menu", "read-carpool-trip", "get-carpool-inquiry",
    "recommend-carpool", "get-carpool-order", "read-carpool",
})
