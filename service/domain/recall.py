"""Retrieve only purchasable offers and expose explainable exclusion reasons."""

from collections import Counter
from dataclasses import dataclass

from . import capacity, offers, territory
from .territory import QuoteRequest, integer


REASONS = {
    "unserved-district": "The requested district is absent from the current regional map.",
    "offer-inactive": "The offer's latest published revision is inactive.",
    "offer-district": "The offer does not serve this district.",
    "outside-menu-window": "The delivery date is outside the offer's service dates.",
    "too-short-notice": "The offer requires more advance notice.",
    "party-size": "The party size falls outside the quoted range.",
    "unmatched-diet": "The offer does not include all requested diet codes.",
    "query-mismatch": "The offer name does not include all query tokens.",
    "above-budget": "Total meal and delivery fees exceed the requested budget.",
    "capacity-missing": "No fulfillment capacity has been published for the date.",
    "fulfillment-blocked": "A dispatcher has blocked fulfillment for the date.",
    "capacity-short": "The uncommitted daily capacity is below the requested serving count.",
}


@dataclass(frozen=True)
class Match:
    quote_cents: int
    reason: str | None
    capacity: dict | None

    def eligible(self):
        return self.reason is None


def assess(request, offer, supply):
    total = offer.quote(request.servings)
    requirements = (
        (offer.active, "offer-inactive"),
        (request.district in offer.districts, "offer-district"),
        (offer.start <= request.served_on <= offer.end, "outside-menu-window"),
        (request.notice_days >= offer.notice_days, "too-short-notice"),
        (offer.minimum <= request.servings <= offer.maximum, "party-size"),
        (set(request.diets).issubset(offer.diets), "unmatched-diet"),
        (all(word in offer.name.casefold() for word in request.name_query.split()), "query-mismatch"),
        (total <= request.budget_cents, "above-budget"),
    )
    for passes, reason in requirements:
        if not passes:
            return Match(total, reason, supply)
    if supply is None:
        return Match(total, "capacity-missing", supply)
    if supply["blocked"]:
        return Match(total, "fulfillment-blocked", supply)
    if supply["available"] < request.servings:
        return Match(total, "capacity-short", supply)
    return Match(total, None, supply)


def item(offer, verdict):
    supply = verdict.capacity
    return {
        "offer_id": offer.offer_id, "revision": offer.revision, "name": offer.name,
        "supplier": offer.supplier, "diets": list(offer.diets),
        "quote_cents": verdict.quote_cents, "available_servings": supply["available"],
        "capacity_revision": supply["revision"],
    }


def rank(row):
    return row["quote_cents"], -row["available_servings"], row["offer_id"]


def decision_context(db, data):
    request = QuoteRequest.parse(data)
    delivery = territory.read(db, request.region)
    return request, delivery


def evaluate_offer(db, data):
    request, delivery = decision_context(db, data)
    offer = offers.Offer.parse(offers.get(db, {"offer_id": data.get("offer_id")}))
    if offer.region != request.region:
        raise ValueError("offer does not belong to the requested region")
    supply = capacity.inspect(db, offer.offer_id, request.served_on)
    if request.district not in delivery["districts"]:
        return offer, Match(offer.quote(request.servings), "unserved-district", supply)
    return offer, assess(request, offer, supply)


def search(db, data):
    request, delivery = decision_context(db, data)
    result = {
        "region": request.region, "district": request.district, "territory_revision": delivery["revision"],
        "served_on": request.served_on, "items": [], "eligible_count": 0, "excluded_counts": {},
    }
    if request.district not in delivery["districts"]:
        return {**result, "excluded_counts": {"unserved-district": 1}}
    matches = []
    rejected = Counter()
    supply_by_offer = capacity.for_date(db, request.region, request.served_on)
    for offer in offers.by_region(db, request.region):
        verdict = assess(request, offer, supply_by_offer.get(offer.offer_id))
        if verdict.eligible():
            matches.append(item(offer, verdict))
        else:
            rejected[verdict.reason] += 1
    matches.sort(key=rank)
    return {
        **result, "items": matches[:request.limit], "eligible_count": len(matches),
        "excluded_counts": dict(sorted(rejected.items())),
    }


def explain(db, data):
    offer, verdict = evaluate_offer(db, data)
    return {
        "offer_id": offer.offer_id, "offer_revision": offer.revision,
        "eligible": verdict.eligible(), "reason": verdict.reason,
        "message": REASONS[verdict.reason] if verdict.reason else "Offer is fulfillable for this request.",
        "quote_cents": verdict.quote_cents,
        "available_servings": verdict.capacity["available"] if verdict.capacity else None,
    }


def policy(db, data):
    return {"policy_version": 1, "tie_breakers": ["quote_cents", "available_servings", "offer_id"],
            "exclusion_codes": REASONS.copy(), "maximum_page_size": 100}

def compare_serving_sizes(db, data):
    """Show how order limits and live capacity affect alternative party sizes."""
    sizes = data.get("sizes")
    if not isinstance(sizes, list) or not 1 <= len(sizes) <= 10:
        raise ValueError("sizes must include one to ten serving counts")
    requested = [integer(value, "size", 1, 20000) for value in sizes]
    if len(requested) != len(set(requested)):
        raise ValueError("sizes contains duplicates")
    results = []
    for servings in sorted(requested):
        query = {**data, "servings": servings}
        cards = search(db, query)
        cheapest = cards["items"][0] if cards["items"] else None
        results.append({"servings": servings, "eligible_count": cards["eligible_count"],
                        "cheapest": cheapest, "excluded_counts": cards["excluded_counts"]})
    return {
        "sizes": results,
        "served_on": data["served_on"],
        "largest_quotable_size": max((r["servings"] for r in results if r["eligible_count"]), default=None),
    }
