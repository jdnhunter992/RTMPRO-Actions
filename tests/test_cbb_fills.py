import base64
from datetime import UTC, datetime
from unittest import TestCase
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from cbb_fills import deliver, fills, signed_read


class FillTests(TestCase):
    def test_partial_fills_are_distinct_and_replays_suppressed(self):
        row = dict(fillId="one", orderId="order", qty=1000, cost="5.10", marketId="m",
                   outcomeId="o", ts=100000)
        fetch = Mock(side_effect=[dict(items=[row], next="abc"), dict(items=[dict(row,fillId="two")])])
        rows = list(fills("NOVIG", 99, fetch))
        self.assertEqual(fetch.call_args.args[0]["after"], "abc")
        self.assertIn("51.000¢", rows[0][2])
        ledger, send = Mock(), Mock(return_value=True)
        ledger.change.side_effect = [True, True, False, False]
        self.assertEqual(deliver("NOVIG", rows, ledger, send), 2)
        self.assertEqual(deliver("NOVIG", rows, ledger, send), 0)
        self.assertNotEqual(ledger.change.call_args_list[0].args, ledger.change.call_args_list[1].args)

    def test_exclude_other_wallets_and_prior_fills(self):
        row = dict(fill_id="one", order_id="order", count_fp="1.50", ticker="CBB",
                   outcome_side="yes", yes_price_dollars="0.48", subaccount_number=4,
                   created_time=datetime.fromtimestamp(100, UTC).isoformat())
        read = Mock(return_value={"fills":[row,dict(row,subaccount_number=0)]})
        self.assertEqual(len(list(fills("KALSHI", 99, read, 4))), 1)
        self.assertEqual(list(fills("KALSHI", 101, read, 4)), [])
        with self.assertRaises(ValueError):
            list(fills("KALSHI", 99, read, 0))

    @patch("cbb_fills.build_opener")
    @patch("cbb_fills.time.time_ns", return_value=100000000)
    def test_authenticated_get_only(self, clock, opener):
        key = Ed25519PrivateKey.generate()
        opener.return_value.open.return_value.__enter__.return_value.read.return_value = b'{}'
        for venue in ("KALSHI", "NOVIG"):
            signed_read(venue, {"startsAfter":1,"after":"a+b"}, "id", key)
            req = opener.return_value.open.call_args.args[0]
            self.assertEqual(req.get_method(),"GET")
            self.assertTrue(req.full_url.endswith("/portfolio/fills?after=a%2Bb&startsAfter=1"))
            if venue == "NOVIG":
                msg = ("NOVIG-V3\n100\nGET\n/v3/portfolio/fills\nafter=a%2Bb&startsAfter=1\n"
                       "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855")
            else:
                msg = "100GET/trade-api/v2/portfolio/fills"
            sig = next(v for k,v in req.header_items() if k.endswith("signature"))
            key.public_key().verify(base64.b64decode(sig), msg.encode())
