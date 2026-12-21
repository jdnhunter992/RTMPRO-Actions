"""Read-only exchange monitoring on each verified PropLine snapshot."""
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
import json
import os
import hashlib
import uuid
from urllib.error import HTTPError

from cbb_opening_evaluation import fixture_index
from cbb_poll import stamp, unavailable

RATES = {"novig": .03, "kalshi": .07}
MAX_AGE = 300


def cost(odds):
    return 100 / (100 + odds) if odds > 0 else -odds / (100 - odds)


def cap(original):
    # Five American cents worse, crossing even money without a 200-cent jump.
    cents = original - (100 if original > 0 else -100) - 5
    return cost(cents + (100 if cents >= 0 else -100))


def fresh(value, now):
    try:
        return 0 <= (now - stamp(value)).total_seconds() <= MAX_AGE
    except (ValueError, AttributeError, TypeError, OverflowError):
        return False


def contradicts(book, name, line, now):
    if abs(line) < 2.5:
        return False
    for m in book["markets"]:
        if m["key"] != "h2h" or unavailable(m) or not fresh(m.get("last_update"), now):
            continue
        prices = {o["name"]: cost(o["price"]) for o in m.get("outcomes", [])}
        s = sum(prices.values())
        if len(prices) == 2 and name in prices and 1 - 1e-7 <= s <= 1.2:
            return (prices[name] / s - .5) * (1 if line > 0 else -1) > .075
    return False


def choices(item, event, rows, aliases, now, counts):
    a, g = item["alert"], item["game"]
    side = "home" if a["team"] == g["home"] else "away"
    if a["team"] != g[side] or unavailable(event):
        return
    team_id = g[side + "_id"]
    target = "home" if aliases.get(event["home_team"]) == team_id else "away"
    name = event[target + "_team"]
    if aliases.get(name) != team_id:
        return
    books = {b["key"]: b for b in event["bookmakers"] if not unavailable(b)}
    for venue, team, line, odds, updated in rows:
        if team != target or venue not in books or venue not in RATES:
            continue
        if not fresh(updated, now):
            counts["exchange_stale"] += 1
            continue
        if line < a["line"] - 1.5 or (a["rule"] == "dog" and line <= 0):
            continue
        p = cost(odds)
        net = p + RATES[venue] * p * (1 - p)
        if net > cap(a["price"]) + 1e-10:
            continue
        if (net < cost(115) or abs(line - g[side + "_spread"]) > 10
                or contradicts(books[venue], name, line, now)):
            counts["exchange_sanity_rejected"] += 1
            continue
        yield -line, net, venue, odds, updated


def register(root, queue):
    """Persist watches in the same encrypted snapshot as the model emission."""
    path = root / "exchange-watches.json"
    watches = json.loads(path.read_text()) if path.exists() else {}
    for item in queue:
        a = item["alert"]
        if a["market"] == "spread" and a["rule"] in ("F_AND", "dog"):
            watches.setdefault(str(a["game_id"]), item)
    if queue:
        path.write_text(json.dumps(watches, separators=(",", ":")))
    return path, watches


def notify_start(item, tip, ledger, send, counts):
    if item.get("start_notified"):
        return
    a, g = item["alert"], item["game"]
    gid = a["game_id"]
    key = hashlib.sha256(f"cbb:watch-start:{gid}".encode()).hexdigest()
    owner = str(uuid.uuid4())
    entry = {"owner": owner, "expires_at": (tip + timedelta(days=7)).isoformat()}
    if not ledger.change(key, entry=entry):
        item["start_notified"] = True
        return
    minimum = a["line"] - 1.5
    if a["rule"] == "dog":
        minimum = max(.5, minimum)
    limit = cap(a["price"])
    odds = round(-100 * limit / (1-limit) if limit >= .5 else 100 * (1-limit) / limit)
    body = (f"{g['away']} vs {g['home']} | {a['rule']}\n"
            f"Signal {a['team']} {a['line']:+g} ({a['price']:+d}) at {a['book']}\n"
            f"Novig & Kalshi every ~10 min | {minimum:+g} or better, "
            f"{odds:+d} or better after estimated fees.\n"
            "Quote window 36h to 15 min before tip. No order placed.")
    try:
        ok = send(f"CBB monitoring started | {a['team']}", body)
    except HTTPError as exc:
        ok = False if 400 <= exc.code < 500 and exc.code != 408 else None
    except Exception:
        ok = None
    if ok is False:
        ledger.release((key, owner))
        counts["start_rejected"] += 1
        print("::warning::Pushover rejected the watch start.")
    else:
        item["start_notified"] = True
        counts["start_sent" if ok else "start_unknown"] += 1
        if not ok:
            print("::warning::Watch start delivery unconfirmed.")


def monitor(root, data, queue, games, aliases, ledger, send, *, clock=None):
    clock = clock or (lambda: datetime.now(UTC))
    path, watches = register(root, queue)
    poll = data["poll"]
    counts = Counter(sent=0, exchange_rows=len(data.get("exchange", [])))
    matches = fixture_index(games, aliases, poll["events"])
    events = defaultdict(list)
    for event in poll["events"]:
        if event["id"] in matches:
            events[str(matches[event["id"]])].append(event)
    offers = defaultdict(list)
    for eid, *row in data.get("exchange", []):
        offers[eid].append(row)
    for gid, item in list(watches.items()):
        a, g = item["alert"], item["game"]
        now = clock()
        tip = min(stamp(g["tipoff"]), stamp(item["provider_tip"]))
        if (tip - now).total_seconds() < 900:
            del watches[gid]
            counts["expired"] += 1
            continue
        if not fresh(poll["observed_at"], now):
            continue
        notify_start(item, tip, ledger, send, counts)
        if len(events[gid]) != 1:
            continue
        event = events[gid][0]
        tip = min(tip, stamp(event["commence_time"]))
        if not 900 <= (tip - now).total_seconds() <= 129600:
            continue
        if stamp(poll["observed_at"]) < stamp(a["at"]):
            continue
        if unavailable(event):
            continue
        item["validated_poll"] = poll.get("sequence")
        item["checked_at"] = now.isoformat()
        item["provider_tip"] = tip.isoformat()
        selected = g["home_id"] if a["team"] == g["home"] else g["away_id"]
        name = event["home_team"] if aliases.get(event["home_team"]) == selected else event["away_team"]
        item["blocked_sides"] = [[b["key"], sign] for b in event["bookmakers"]
                                 if b["key"] in RATES and not unavailable(b)
                                 for sign in (-1,1) if contradicts(b,name,sign*3,now)]
        if os.getenv("CBB_MODE") == "live" and os.getenv("CBB_ARMED") == "true":
            # The direct FOK runner owns delivery. Never remove on a feed sighting.
            continue
        best = min(choices(item, event, offers[event["id"]], aliases, now, counts), default=None)
        if best is None:
            continue
        negative, net, venue, odds, updated = best
        claim = ledger.claim_opening(g, a)
        if claim is None:
            counts["duplicate"] += 1
            del watches[gid]
            continue
        effective = -100 * net / (1-net) if net >= .5 else 100 * (1-net) / net
        text = (f"{venue.title()} | {a['team']} {-negative:+g} ({odds:+d})\n"
                f"Estimated after fees {effective:+.1f} | {a['rule']}\n"
                f"Signal {a['book']} {a['line']:+g} ({a['price']:+d})\n"
                f"PropLine {updated} · Check liquidity. No order placed.")
        now = clock()
        if not fresh(updated, now) or (tip - now).total_seconds() < 900:
            ledger.release(claim)
            continue
        try:
            ok = send(f"CBB quote matched | {g['away']} vs {g['home']}", text)
        except HTTPError as exc:
            ok = False if 400 <= exc.code < 500 and exc.code != 408 else None
        except Exception:
            ok = None
        if ok is False:
            ledger.release(claim)
            counts["delivery_error"] += 1
            continue
        # Preserve ambiguous delivery claims to avoid duplicate alerts.
        del watches[gid]
        if ok:
            counts["sent"] += 1
            counts[venue + "_sent"] += 1
        else:
            counts["delivery_unknown"] += 1
    counts["watching"] = len(watches)
    path.write_text(json.dumps(watches, separators=(",", ":")))
    return counts
