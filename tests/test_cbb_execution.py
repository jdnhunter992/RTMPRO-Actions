import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from unittest import TestCase
from unittest.mock import Mock, patch

from cbb_depth import Contract, depth, eligible, size
from cbb_execution import execute, payload
from cbb_scan_books import authorized


class Atomic:
    def __init__(self):
        self.held = {}
        self.mutex = threading.Lock()

    def change(self,key,entry,legacy=()):
        with self.mutex:
            if key in self.held or any(k in self.held for k in legacy):
                return False
            self.held[key] = entry["owner"]
            return True

    def release(self,claim):
        with self.mutex:
            key,owner = claim
            assert self.held[key] == owner
            del self.held[key]


class Execution(TestCase):
    def setUp(self):
        tip = datetime.now(UTC)+timedelta(hours=3)
        self.k = Contract("kalshi","ticker","no","yes",D("1.5"),D(".07"),D(1),tip)
        self.n = Contract("novig","market","out","other",D("1.5"),D(".03"),D(1),tip)
        self.item = dict(alert=dict(game_id=1,market="spread",rule="F_AND",team="A",line=1,price=-110),
                         game=dict(game_id=1,home="A",away="B",home_spread=-2))
        self.ledger = Atomic()
        self.call = Mock(side_effect=TimeoutError)
        self.save = Mock()

    def submit(self,c):
        return execute(self.item,c,self.ledger,self.save,lambda:True,
                       lambda item,c:(self.call,size(c,[(D(".49"),D(5000))],D(".534"))))

    def test_repeated_across_venues_on_timeout(self):
        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(self.submit,[self.k,self.n]*40))
        self.assertEqual(results.count("locked"),79)
        self.assertEqual(results.count("unknown"),1)
        self.call.assert_called_once()

    def test_confirmed_zero_then_full(self):
        def reply(path,payload):
            self.assertEqual(payload["price"],"0.5100")
            self.assertEqual(payload["side"],"ask")
            self.assertEqual(payload["time_in_force"],"fill_or_kill")
            return dict(client_order_id=payload["client_order_id"],order_id="id",remaining_count="0",
                        fill_count="0" if self.call.call_count==1 else payload["count"])
        self.call.side_effect=reply
        self.assertEqual(self.submit(self.k),"empty")
        self.assertEqual(self.submit(self.k),"filled")
        self.assertEqual(self.submit(self.n),"locked")

    def test_partial_or_response_loss_never_switches_venue(self):
        self.call.side_effect=lambda path,payload:dict(client_order_id=payload["client_order_id"],
                                                        order_id="id",remaining_count="0",fill_count="1")
        self.assertEqual(self.submit(self.k),"unknown")
        self.assertEqual(self.submit(self.n),"locked")

    @patch("cbb_execution.time.sleep")
    def test_novig_queued_then_filled(self,_):
        oid=str(uuid.uuid4())
        def reply(path,payload=None):
            if payload:
                self.assertEqual(payload["tif"],"FOK")
                self.assertEqual(payload["outcomeId"],"out")
                self.body=payload
                return dict(orderId=oid,clientId=payload["clientId"])
            return dict(self.body,orderId=oid,marketId="market",status="FILLED",remaining=0)
        self.call.side_effect=reply
        self.assertEqual(self.submit(self.n),"filled")
        self.assertEqual(self.submit(self.k),"locked")
        self.assertEqual(self.call.call_count,2)

    def test_depth_units_and_opposite_side(self):
        book={"marketId":"market","orders":{"other":[dict(price=".51",qty=1000,orderId="a"),
                                                    dict(price=".51",qty=1200,orderId="b")]}}
        self.assertEqual(depth(self.n,lambda _:book),[(D(".49"),D(2200))])
        levels=depth(self.k,lambda _:dict(orderbook_fp=dict(yes_dollars=[[".51","10"]])))
        self.assertEqual(levels,[(D(".49"),D(10))])
        self.assertIsNone(size(self.k,levels,D(".53")))

    def test_crash_after_submission(self):
        self.save.side_effect=[None, RuntimeError()]
        with self.assertRaises(RuntimeError):
            self.submit(self.k)
        self.assertEqual(self.submit(self.n),"locked")

    def test_no_automatic_entry_after_manual_quote_alert(self):
        from alert_ledger import game_key
        self.ledger.held[game_key(1,"spread")] = "manual"
        self.assertEqual(self.submit(self.n),"locked")
        self.call.assert_not_called()

    def test_fail_closed(self):
        with patch.dict(os.environ,{"CBB_MODE":"paper","CBB_ARMED":"true"}):
            self.assertFalse(authorized())
        self.item["alert"]["line"]=4
        self.assertFalse(eligible(self.item,self.n))
        self.assertEqual(self.submit(self.n),"wait")
        self.call.assert_not_called()
