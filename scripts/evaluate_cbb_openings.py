"""Process one verified published receipt. No second odds request or bet placement."""

import json
import os
import sys
import tempfile
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from alert_ledger import Ledger
from cbb_alert_format import format_alert
from cbb_opening_evaluation import POLICY, evaluate, merge_aliases, verify_receipt
from cbb_poll import stamp
from cbb_state import StateStore, key_material


def validate_pushover():
    """Confirm the deployed app and recipient once without sending a test message."""
    body = urlencode(
        {
            "token": os.environ["PUSHOVER_APP_TOKEN"],
            "user": os.environ["PUSHOVER_USER_KEY"],
        }
    ).encode()
    request = Request(
        "https://api.pushover.net/1/users/validate.json", data=body, method="POST"
    )
    with urlopen(request, timeout=8) as response:
        result = json.load(response)
    return result.get("status") == 1 and bool(
        result.get("devices") or result.get("group")
    )


def pushover(title, message):
    body = urlencode(
        {
            "token": os.environ["PUSHOVER_APP_TOKEN"],
            "user": os.environ["PUSHOVER_USER_KEY"],
            "title": title,
            "message": message,
        }
    ).encode()
    request = Request(
        "https://api.pushover.net/1/messages.json", data=body, method="POST"
    )
    with urlopen(request, timeout=15) as response:
        return json.load(response).get("status") == 1


def deliver(queue, ledger, send=pushover, *, clock=lambda: datetime.now(UTC)):
    counts = Counter(sent=0)
    for item in queue:
        alert, game = item["alert"], item["game"]
        msg = format_alert(game, alert, item["title"])
        title, body = msg.split("\n", 1)
        now = clock()
        if not 0 <= (now - stamp(alert["at"])).total_seconds() <= 120 or min(
            stamp(game["tipoff"]), stamp(item["provider_tip"])
        ) - now < timedelta(minutes=15):
            counts["expired"] += 1
            continue
        claim = ledger.claim_opening(game, alert, item["legacy_lines"])
        if claim is None:
            counts["duplicate"] += 1
            continue
        try:
            ok = send(title, body)
        except HTTPError as exc:
            if 400 <= exc.code < 500 and exc.code != 408:
                ledger.release(claim)
            counts["delivery_error"] += 1
            continue
        except Exception:
            # Keep ambiguous claims. A timeout can follow an accepted notification.
            counts["delivery_unknown"] += 1
            continue
        if not ok:
            ledger.release(claim)
            counts["delivery_error"] += 1
            continue
        counts["sent"] += 1
        counts[alert["category"] + "_sent"] += 1
    return counts


def read(file):
    return json.loads(Path(file).read_text())


def process(
    boards,
    state,
    identities,
    receipt_id,
    store,
    ledger,
    *,
    send=pushover,
    validate=None,
):
    from first_receipt import OPERATOR_SCOPE, VERSION, OpeningModel
    from side_feed import ALIASES

    if (
        OPERATOR_SCOPE != "all_propline_v1"
        or VERSION != POLICY
        or read(boards / "projections.json")["model_version"] != POLICY
    ):
        raise ValueError("Unexpected model policy")
    root = store.restore()
    now = datetime.now(UTC)
    data = verify_receipt(state, receipt_id, now)
    poll = data["poll"]
    last = root / "receipt.json"
    previous = read(last) if last.exists() else None
    counts = Counter()
    if previous and previous["id"] == receipt_id:
        # Same receipt can retry a definite rejection. The ledger owns delivery.
        queue = previous["pending"]
        counts["retried_receipt"] += 1
    else:
        if previous and previous["sequence"] >= poll["sequence"]:
            raise ValueError("Superseded receipt")
        if previous and previous["sequence"] + 1 != poll["sequence"]:
            counts["poll_gap"] += 1
        aliases = merge_aliases(read(ALIASES), identities["aliases"])
        model = OpeningModel(root, boards=boards, timely=True, aliases=aliases)
        if (
            not timedelta(0)
            <= now - stamp(model.totals.board["generated_at"])
            <= timedelta(hours=24)
        ):
            raise ValueError("Stale score board")
        release = read(boards / "released.json")
        queue, stats = evaluate(
            model, state, data, aliases, identities["matches"], release, now
        )
        counts.update(stats)
        validated = bool(previous and previous.get("pushover_validated"))
        if validate is not None and not validated:
            try:
                validated = validate()
            except Exception:
                validated = False
            if validated:
                counts["pushover_recipient_validated"] = 1
            else:
                print(
                    "::warning::Could not validate the Pushover recipient. Check the configured delivery destination."
                )
        last.write_text(
            json.dumps(
                {
                    "sequence": poll["sequence"],
                    "id": receipt_id,
                    "pending": queue,
                    "pushover_validated": validated,
                },
                separators=(",", ":"),
                allow_nan=False,
            )
        )
        # Publish all model state before any external send. A competing writer
        # which loses the branch lease cannot notify or overwrite the winner.
        store.save()
    counts.update(deliver(queue, ledger, send))
    print(
        json.dumps(
            {
                "policy": POLICY,
                "operators": OPERATOR_SCOPE,
                "sequence": poll["sequence"],
                "counts": dict(counts),
            },
            sort_keys=True,
        )
    )
    if counts["poll_gap"] or counts["prior_older_than_ten_minutes"]:
        print(
            "::warning::Missing or delayed prior poll. Unsupported side openings were skipped."
        )
    if counts["stale_book_history"] or counts["unresolved_history"]:
        print(
            "::warning::Check the private settled slate and saved team history. No cutoff was fabricated."
        )
    if counts["expired"]:
        print("::warning::Alert expired before delivery. No stale price was sent.")
    if counts["delivery_error"] or counts["delivery_unknown"]:
        raise RuntimeError("Some Pushover deliveries failed or are unconfirmed")
    return counts


def main():
    boards, state_path, identities_path = map(Path, sys.argv[1:4])
    sys.path[:0] = [
        os.environ["CBB_MODEL_DIR"],
        str(Path("app-model/models/cbb-opening").resolve()),
    ]
    with tempfile.TemporaryDirectory() as work:
        store = StateStore(
            work,
            os.environ["GITHUB_REPOSITORY"],
            os.environ["GH_TOKEN"],
            key_material(),
        )
        process(
            boards,
            read(state_path),
            read(identities_path),
            os.environ["CBB_RECEIPT_ID"],
            store,
            Ledger(),
            validate=validate_pushover,
        )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Public Actions logs must never contain a private fixture, path, secret or model data.
        print(
            f"::error::CBB opening analysis stopped ({type(exc).__name__}). Check receipt timing, board, encrypted state and delivery configuration."
        )
        sys.exit(1)
