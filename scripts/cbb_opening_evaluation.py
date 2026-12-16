"""Evaluate a detected opening without imposing a quote-age limit.

The publisher owns first-observed detection. Preserve that timestamp and price.
The model's board freshness and pregame eligibility checks still apply.
"""
from datetime import datetime, UTC, timedelta
from zoneinfo import ZoneInfo


def evaluate_opening(model, quote, now=None):
    now = now or datetime.now(UTC)
    def timestamp(value):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("Timestamp requires a timezone")
        return parsed.astimezone(UTC)

    observed = timestamp(quote["observed_at"])
    built = timestamp(model.board["generated_at"])
    tip = timestamp(quote["tipoff"])
    if observed > now or built > now or now - built > timedelta(hours=24):
        raise ValueError("Future observation or stale model board")
    if not timedelta(minutes=15) <= tip - now <= timedelta(hours=36):
        raise ValueError("Outside the model's pregame window")
    if model.board["through"] >= str(now.astimezone(ZoneInfo("America/New_York")).date()):
        raise ValueError("Results overlap decision date")
    # Replay preserves the actual opening timestamp and invokes the supplied
    # combined rule without its live-only two-minute receipt-age restriction.
    # The current board and pregame checks above remain enforced.
    return model.evaluate(quote, rule="combined", live=False)
