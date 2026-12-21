"""Process one verified published receipt. No second odds request or bet placement."""

import json
import os
import sqlite3
from contextlib import closing
import sys
import tempfile
import time
import traceback
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from alert_ledger import Ledger
from cbb_alert_format import format_alert
from cbb_opening_evaluation import POLICY, evaluate, merge_aliases, verify_receipt
from cbb_publisher_incident import PRE_CAPTURE_FAILURES, is_cancelled_gap
from cbb_state import StateStore, key_material
from cbb_snapshot_provenance import verify_source
from notify_opening_markets import send_slack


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


def deliver(queue, ledger, send=pushover, *, accepted=None):
    counts = Counter(sent=0)
    for item in queue:
        alert, game = item["alert"], item["game"]
        msg = format_alert(game, alert, item["title"])
        title, body = msg.split("\n", 1)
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
        if accepted is not None:
            accepted.append((item, datetime.now(UTC).isoformat()))
    return counts



def _projection_text(projection):
    if not projection:
        return "Unavailable (no unique supported matchup)"
    return (
        f"{projection['away']} {projection['away_score']:.1f} @ "
        f"{projection['home']} {projection['home_score']:.1f} | "
        f"total {projection['total']:.1f} | "
        f"spread {projection['home']} {projection['home_spread']:+.1f}"
    )


def cbb_summary_messages(analysis, receipt_id, sequence, delivery, queue=()):
    header = (
        f"*CBB opening analysis complete* · poll {sequence} · receipt `{receipt_id[:12]}`\n"
        f"New markets received: {len(analysis)} · qualified take alerts: {len(queue)} · "
        f"Pushover accepted: {delivery.get('sent', 0)}"
    )
    blocks = []
    for row in analysis:
        matchup = f"{row['away']} @ {row['home']}"
        blocks.append(
            f"*{matchup} · {row['book_title']} · {row['market'].upper()}*\n"
            f"Quote: {row['quote']}\n"
            f"Projection: {_projection_text(row.get('projection'))}\n"
            f"Decision: *{row['decision']}* — {row['reason']}"
        )
    for item in queue:
        alert, game = item["alert"], item["game"]
        projection = {
            "away": game["away"], "home": game["home"],
            "away_score": game["away_score"], "home_score": game["home_score"],
            "total": game["total"], "home_spread": game["home_spread"],
        }
        if alert["market"] == "total":
            play = f"{alert['side']} {alert['line']} ({alert['price']:+d}) at {item['title']}"
            why = "Combined total rule passed: 4-point gap, model agreement, and both EV gates."
        else:
            play = f"{alert['team']} {alert['line']:+g} ({alert['price']:+d}) at {item['title']}"
            why = ("F_AND passed: >=1.5-point edge, F_H1/F_SC agreement and pricing checks."
                   if alert["rule"] == "F_AND"
                   else "Paired underdog signal qualified; positive-point spread selected from this snapshot.")
        blocks.append(
            f"*TAKE ALERT · {game['away']} @ {game['home']} · {alert['category'].upper()}*\n"
            f"Selected: {play}\n"
            f"Projection: {_projection_text(projection)}\n"
            f"Why: {why}"
        )
    if not blocks:
        blocks = ["No new opening markets were detected in this receipt."]
    limit = 3000
    chunks, current = [], []
    for block in blocks:
        candidate = "\n\n".join(current + [block])
        if current and len(header) + len(candidate) + 40 > limit:
            chunks.append("\n\n".join(current))
            current = [block]
        else:
            current.append(block)
    if current:
        chunks.append("\n\n".join(current))
    total = len(chunks)
    return [
        f"{header}\n_Part {i} of {total}_\n\n{chunk}"
        for i, chunk in enumerate(chunks, 1)
    ]


def send_cbb_summary(analysis, receipt_id, sequence, delivery, queue=(), *, webhook=None, post=send_slack):
    webhook = (webhook if webhook is not None else os.environ.get("OPENING_MARKET_SLACK_WEBHOOK", "")).strip()
    if not webhook:
        raise RuntimeError("OPENING_MARKET_SLACK_WEBHOOK is not configured")
    messages = cbb_summary_messages(analysis, receipt_id, sequence, delivery, queue)
    for index, message in enumerate(messages):
        if index:
            time.sleep(1.1)
        post(webhook, message)
    return len(messages)


def read(file):
    return json.loads(Path(file).read_text())


def record_clock_regression_2645(root, state, receipt_id, data, previous, source, paper):
    """Preserve one immutable late-numbered receipt as unavailable, not PASS."""
    if receipt_id != "c568b30ab77611a429429a0ae0b2089d8edd4b4cbac1e33194dd987b1045ba41":
        return False
    if (not paper or data["poll"]["sequence"] != 2645 or not previous
        or previous["sequence"] != 2644
        or previous["id"] != "f80265bbc89ca4710948eaf367f653106133350b14a9074a41f74ad622455d7c"):
        raise ValueError("Unexpected provenance for clock-regression receipt")
    from cbb_poll import stamp
    path = root / "sides.sqlite"
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
        prior = db.execute(
            "SELECT seq,at,captured FROM s_batch ORDER BY seq DESC LIMIT 1"
        ).fetchone()
    if (not prior or prior[0] != 2644
        or prior[1] != stamp("2026-12-20T15:54:12.297587+00:00").timestamp()
        or prior[2] != stamp("2026-12-20T15:54:11.799622+00:00").timestamp()
        or stamp(data["poll"]["observed_at"]).timestamp() >= prior[1]
        or stamp(data["poll"]["captured_at"]).timestamp() >= prior[2]):
        raise ValueError("Clock-regression evidence does not match the side checkpoint")
    audit = {
        "sequence": 2645,
        "receipt_id": receipt_id,
        "prior_receipt_id": previous["id"],
        "reason": "provider_capture_precedes_prior_published_sequence",
        "prior_clocks": {"observed": prior[1], "captured": prior[2]},
        "clocks": {k: data["poll"][k] for k in ("observed_at", "captured_at")},
        "publisher_run": 50646321781,
        "publisher_artifact": 17373838631,
        "disposition": "unavailable_not_evaluated",
        "openings": [state["markets"][aid] for aid in data["new_ids"]],
    }
    (root / "clock-regression-2645.json").write_text(
        json.dumps(audit, separators=(",", ":"), allow_nan=False), encoding="utf-8"
    )
    (root / "receipt.json").write_text(json.dumps({
        "sequence": 2645, "id": receipt_id, "pending": [], "analysis": [],
        "model_source": source, "pushover_validated": previous.get("pushover_validated", False)
    }, separators=(",", ":")), encoding="utf-8")
    return True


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
    send_summary=send_cbb_summary,
    pre_capture_gaps=(),
    paper_recovery=False,
):
    from first_receipt import OPERATOR_SCOPE, VERSION, OpeningModel
    from cbb_book_followups import followups, register_accepted
    from side_feed import ALIASES

    live_board = read(boards / "live.json")
    side_board = read(boards / "paper_sides.json")
    if (
        OPERATOR_SCOPE != "all_propline_v1"
        or VERSION != POLICY
        or live_board.get("schema") != 2
        or not live_board.get("games")
        or side_board.get("schema") != 1
        or side_board.get("mode") != "paper"
        or not side_board.get("games")
    ):
        raise ValueError("Unexpected model policy or incomplete decision boards")
    root = store.restore()
    source = side_board["input_snapshot"]
    data = verify_receipt(state, receipt_id)
    poll = data["poll"]
    last = root / "receipt.json"
    previous = read(last) if last.exists() else None
    aliases = merge_aliases(read(ALIASES), identities["aliases"])
    counts = Counter()
    if previous and previous["id"] == receipt_id:
        # Same receipt can retry a definite rejection. The ledger owns delivery.
        queue = previous["pending"]
        analysis = previous.get("analysis", [])
        counts["retried_receipt"] += 1
    else:
        if previous and previous["sequence"] >= poll["sequence"]:
            raise ValueError("Superseded receipt")
        expected_gaps = (
            list(range(previous["sequence"] + 1, poll["sequence"])) if previous else []
        )
        if [gap["sequence"] for gap in pre_capture_gaps] != expected_gaps or any(
            not (
                gap.get("reason") in PRE_CAPTURE_FAILURES
                or (paper_recovery and is_cancelled_gap(gap))
                or (gap.get("reason"), gap["sequence"], gap.get("run_id"), gap.get("job_id"))
                   == ("capture_unpublished_2408", 2408, 50417280630, 155558429034)
            )
            or type(gap.get("run_id")) is not int
            or type(gap.get("job_id")) is not int
            for gap in pre_capture_gaps
        ):
            counts["poll_gap"] += 1
            raise ValueError(
                "Missing an earlier CBB receipt; refusing to skip unprocessed opening markets"
            )
        verify_source(source, previous, root, side_board["generated_at"])
        if record_clock_regression_2645(
            root, state, receipt_id, data, previous, source, paper_recovery
        ):
            store.save()
            counts.update(paper_recovery=1, clock_regression_unscored=len(data["new_ids"]))
            print(json.dumps({"policy": POLICY, "sequence": 2645, "counts": dict(counts)}, sort_keys=True))
            return counts
        model = OpeningModel(root, boards=boards, timely=True, aliases=aliases)
        release = read(boards / "released.json")
        try:
            advanced = model.advance(release)
        except ValueError:
            # A disputed final cannot invalidate unrelated projections.
            print(
                "::warning::Unresolved book history. Keeping the last reconciled team observations."
            )
            counts["unresolved_history"] += 1
            advanced = False
        if advanced:
            counts["advanced_history"] += 1
            model = OpeningModel(root, boards=boards, timely=True, aliases=aliases)
        analysis = []
        queue, stats = evaluate(
            model, state, data, aliases, identities["matches"], audit=analysis
        )
        counts.update(stats)
        validated = bool(previous and previous.get("pushover_validated"))
        if validate is not None and not validated and not paper_recovery:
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
        for gap in pre_capture_gaps:
            (root / f"publisher-gap-{gap['sequence']}.json").write_text(
                json.dumps(gap, separators=(",", ":")), encoding="utf-8"
            )
        if paper_recovery:
            # Retain analysis under the existing encrypted state, without creating
            # a retryable delivery or recording a send on the dedup ledger.
            (root / f"paper-recovery-{poll['sequence']}.json").write_text(
                json.dumps({"receipt_id": receipt_id, "model_source": source, "analysis": analysis,
                            "candidates": queue}, separators=(",", ":"), allow_nan=False),
                encoding="utf-8",
            )
            counts["paper_candidates"] = len(queue)
            queue = []
        last.write_text(
            json.dumps(
                {
                    "sequence": poll["sequence"],
                    "id": receipt_id,
                    "pending": queue,
                    "analysis": analysis,
                    "model_source": source,
                    "pushover_validated": validated,
                },
                separators=(",", ":"),
                allow_nan=False,
            )
        )
        # Publish all model state before any external send. A competing writer
        # which loses the branch lease cannot notify or overwrite the winner.
        store.save()
    if paper_recovery:
        counts["paper_recovery"] = 1
        print(json.dumps({"policy": POLICY, "sequence": poll["sequence"],
                          "counts": dict(counts)}, sort_keys=True))
        return counts
    accepted = []
    delivery = deliver(queue, ledger, send, accepted=accepted)
    counts.update(delivery)
    if accepted:
        register_accepted(root, accepted)
        # Persist accepted watches before attempting any follow-up.
        store.save()
    counts.update(followups(root, state, ledger, send, games=live_board["games"],
                            aliases=aliases, events=poll["events"]))
    store.save()
    try:
        counts["slack_summary_parts"] = send_summary(
            analysis, receipt_id, poll["sequence"], delivery, queue
        )
    except Exception as exc:
        # Never include webhook-related exception text in public workflow logs.
        print(f"::error::CBB Slack summary failed ({type(exc).__name__}).")
        counts["slack_summary_error"] += 1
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
    if counts["delivery_error"] or counts["delivery_unknown"]:
        raise RuntimeError("Some Pushover deliveries failed or are unconfirmed")
    if counts["slack_summary_error"]:
        raise RuntimeError("The Slack completion summary was not acknowledged")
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
            pre_capture_gaps=json.loads(os.environ.get("CBB_PRE_CAPTURE_GAPS", "[]")),
            paper_recovery=os.environ.get("CBB_INCIDENT_PAPER") == "1",
        )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Never expose exception text, fixture names, filesystem paths, or secrets.
        if isinstance(exc, ValueError) and str(exc) == (
            "Missing an earlier CBB receipt; refusing to skip unprocessed opening markets"
        ):
            print(
                "::error::An earlier CBB opening receipt was not evaluated. "
                "This poll was stopped to avoid silently skipping those markets."
            )
        else:
            frame = traceback.extract_tb(exc.__traceback__)[-1]
            source = Path(frame.filename).name
            print(
                f"::error::CBB opening analysis stopped ({type(exc).__name__}) "
                f"at {source}:{frame.lineno} in {frame.name}."
            )
        sys.exit(1)
