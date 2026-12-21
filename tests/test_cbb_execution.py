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
        plan=size(c,[(D(".49"),D(5000))],D(".534"))
        with patch("cbb_execution.fund",return_value=D(10)), patch("cbb_execution.scan",return_value=[(c,plan)]):
            return execute(self.item,c,self.ledger,self.save,lambda:True,
                           lambda item,c:(self.call,size(c,[(D(".49"),D(5000))],D(".534"))))

    def test_repeated_across_venues_on_timeout(self):
        plan=size(self.k,[(D(".49"),D(5000))],D(".534"))
        def concurrent_submit(c):
            return execute(self.item,c,self.ledger,self.save,lambda:True,
                           lambda item,c:(self.call,plan))
        with patch("cbb_execution.fund",return_value=D(10)), \
             patch("cbb_execution.scan",return_value=[(self.k,plan)]), ThreadPoolExecutor(8) as pool:
            results = list(pool.map(concurrent_submit,[self.k,self.n]*40))
        self.assertEqual(results.count("locked"),79)
        self.assertEqual(results.count("unknown"),1)
        self.assertEqual(sum("payload" in c.kwargs for c in self.call.call_args_list),1)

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

    def test_receipt_to_pushover_with_durable_replay(self):
        """Run the live control flow using a file-backed journal and fake network."""
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        import cbb_scan_books as runner
        from test_alert_ledger import FakeLedger
        for contract in [self.k,self.n]:
            with self.subTest(venue=contract.venue), TemporaryDirectory() as work:
                root=Path(work)
                store=Mock()
                store.restore.return_value=root
                ledger=FakeLedger()
                ledger.conflict=True
                seq=100
                self.item["validated_poll"]=seq
                self.item["checked_at"]=datetime.now(UTC).isoformat()
                self.item["alert"]["price"]=-110
                self.item["game"].update(home_id=10,away_id=11)
                (root/"exchange-watches.json").write_text(json.dumps({"1":self.item}))
                (root/"receipt.json").write_text(json.dumps(dict(sequence=seq,id="checked")))
                order_id=str(uuid.uuid4())
                submitted=[]
                def exchange(route,params=None,payload=None):
                    if payload:
                        self.assertEqual(json.loads((root/"order-1.json").read_text())["status"], "reserved")
                        submitted.append(payload)
                        if contract == self.k:
                            return dict(order_id=order_id,client_order_id=payload["client_order_id"],
                                        remaining_count="0",fill_count=payload["count"])
                        return dict(orderId=order_id,clientId=payload["clientId"])
                    if route.endswith("/markets/ticker"):
                        return dict(market=dict(ticker="ticker",status="active",exchange_index=3))
                    if route.endswith("/subaccounts/balances"):
                        return dict(subaccount_balances=[dict(subaccount_number=0,exchange_index=3,balance="20")])
                    if route.endswith("/balance"):
                        return dict(keyId="sub",balance="50.00000")
                    if route.endswith("/geolocation"):
                        return {"code":None}
                    if route.endswith("/book"):
                        return dict(marketId="market",orders=dict(other=[dict(orderId="1",qty=3000,price=".51")]))
                    if route.endswith("/orderbook"):
                        return dict(orderbook_fp=dict(yes_dollars=[[".51","40"]]))
                    if route.endswith(order_id):
                        return dict(submitted[0],marketId="market",orderId=order_id,status="FILLED",remaining=0)
                    raise AssertionError("Unexpected call")
                env=dict(CBB_MODE="live",CBB_ARMED="true",GITHUB_REF="refs/heads/main",
                         GITHUB_RUN_ATTEMPT="1",CBB_RECEIPT_ID="checked",CBB_PHASE="current")
                with patch.dict(os.environ,env), patch.object(runner,"Ledger",return_value=ledger), \
                     patch.object(runner,"scan",return_value=[(contract,None)]), \
                     patch("cbb_execution.scan",return_value=[(contract,size(contract,[(D(".49"),D(5000))],D(".534")))]), \
                     patch("cbb_execution.matches",return_value=[contract]), \
                     patch("cbb_execution.access",return_value=("sub",exchange)), \
                     patch.object(runner,"pushover",return_value=True) as send:
                    runner.process(store,submit=True)
                    runner.process(store,submit=True)
                    self.assertEqual(len(submitted),1)
                    self.assertEqual(json.loads((root/"order-1.json").read_text())["status"],"filled")
                    send.assert_called_once()
                    self.assertIn("Full fill confirmed",send.call_args.args[0])

    def test_live_switch(self):
        env = dict(CBB_MODE="live", CBB_ARMED="true", GITHUB_REF="refs/heads/main",
                   GITHUB_RUN_ATTEMPT="1", CBB_RECEIPT_ID="current")
        with patch.dict(os.environ, env, clear=True):
            self.assertTrue(authorized())
            for key, bad in [("CBB_ARMED",""), ("CBB_ARMED","false"), ("CBB_MODE","paper"),
                             ("GITHUB_RUN_ATTEMPT","2"), ("GITHUB_REF","refs/heads/test"),
                             ("CBB_RECEIPT_ID","")]:
                with patch.dict(os.environ, {key:bad}):
                    self.assertFalse(authorized())

    def test_rejections(self):
        import io, json
        from urllib.error import HTTPError
        for status, code, expected in [
            (409,"duplicate_client_order_id","unknown"),
            (503,"fill_or_kill_insufficient_resting_volume","unknown"),
            (400,"insufficient_balance","unknown"),
            (409,"fill_or_kill_insufficient_resting_volume","empty")]:
            self.setUp()
            body=json.dumps(dict(error=dict(code=code))).encode()
            self.call.side_effect=[HTTPError("url",status,"",{},io.BytesIO(body)),dict(orders=[])]
            self.assertEqual(self.submit(self.k),expected)
            self.assertEqual(bool(self.ledger.held),expected=="unknown")
            self.assertEqual(self.save.call_args.args[0]["reason"],code)
            self.assertEqual(sum("payload" in c.kwargs for c in self.call.call_args_list),1)

    def test_history_after_lost_reply(self):
        for state, count, expected in [("executed","full","filled"),("canceled","0","empty"),
                                       ("canceled","1","unknown"),("resting","0","unknown")]:
            self.setUp()
            def exchange(path,params=None,payload=None):
                if payload:
                    self.body=payload
                    raise TimeoutError
                self.assertEqual(params["subaccount"],0)
                qty=self.body["count"]
                return dict(orders=[dict(order_id="id",ticker="ticker",outcome_side="no",
                    client_order_id=self.body["client_order_id"],status=state,initial_count_fp=qty,
                    remaining_count_fp="0",fill_count_fp=qty if count=="full" else count)])
            self.call.side_effect=exchange
            self.assertEqual(self.submit(self.k),expected)
            self.assertEqual(bool(self.ledger.held),expected!="empty")
            self.assertEqual(self.call.call_count,2)


class Funding(TestCase):
    def setUp(self):
        from types import SimpleNamespace
        self.contract=SimpleNamespace(venue="kalshi",market="KXNCAAMBSPREAD-26DEC22OKLASMU-SMU5",
                                      line=D("-4.5"),outcome="yes")
        self.plan=SimpleNamespace(cost_with_fees=D("9.6424"))
        self.funds={0:D(15),3:D("7.30")}
        self.moves=[]
        self.journal=[]
        self.lost=False

    def call(self,path,payload=None):
        if path.endswith("/balances"):
            return dict(subaccount_balances=[dict(subaccount_number=0,exchange_index=k,balance=str(v))
                for k,v in self.funds.items()]+[dict(subaccount_number=1,exchange_index=0,balance="500")])
        if "/markets/" in path:
            return dict(market=dict(ticker=self.contract.market,status="active",exchange_index=3))
        self.assertTrue(path.endswith("/intra_exchange_instance_transfer"))
        self.assertEqual(self.journal[-1],payload)
        self.assertEqual(payload["source"],"event_contract")
        self.assertEqual(payload["destination"],"event_contract")
        self.moves.append(payload["amount"])
        self.funds[payload["source_exchange_shard"]]-=D(payload["amount"])/10000
        self.funds[payload["destination_exchange_shard"]]+=D(payload["amount"])/10000
        if self.lost:
            raise TimeoutError
        return dict(transfer_id="ok")

    def run_fund(self,ready=True):
        from cbb_funding import fund
        return fund(self.call,self.contract,self.plan,lambda:ready,self.journal.append)

    def test_shortfall_then_no_repeat(self):
        self.assertEqual(self.run_fund(),self.plan.cost_with_fees)
        self.run_fund()
        self.assertEqual(self.moves,[23424])

    def test_split(self):
        self.funds[0]=D(2)
        self.funds[1]=D(1)
        self.run_fund()
        self.assertEqual(self.moves,[20000,3424])

    def test_no_subaccount_or_stale(self):
        self.assertIsNone(self.run_fund(False))
        self.funds[0]=D(0)
        self.assertIsNone(self.run_fund())
        self.assertEqual(self.moves,[])

    def test_timeout(self):
        self.lost=True
        with self.assertRaises(TimeoutError):
            self.run_fund()
        self.assertEqual(self.moves,[23424])

class DisplayedLiquidity(TestCase):
    def test_round_down_only(self):
        c=Contract("kalshi","ticker","yes","no",D("-4.5"),D(".07"),D(1),
                   datetime.now(UTC)+timedelta(hours=2))
        def book(q):
            return depth(c,lambda _:dict(orderbook_fp=dict(no_dollars=[[".43","0.01"],[".51",q]])))
        self.assertEqual(book("61.80")[0],(D(".49"),D(61)))
        self.assertIsNone(size(c,book("18.99"),D(".534")))
        self.assertEqual(size(c,book("19.00"),D(".534")).quantity,19)
        with self.assertRaises(ValueError):
            book("19.001")


class BestSpread(TestCase):
    def setUp(self):
        self.item = dict(alert=dict(game_id=42,market="spread",rule="F_AND",team="SMU",line=-3,price=-110),
                         game=dict(game_id=42,home="SMU",away="OKLA",home_spread=-5))
        self.tip = datetime.now(UTC)+timedelta(hours=2)

    def offer(self,v,line,price,qty=5000):
        k=v=="kalshi"
        c=Contract(v,v+str(line),"yes" if k else "out","no" if k else "other",
                   D(str(line)),D(".07" if k else ".03"),D(1),self.tip)
        return c, [(D(price),D(qty))]

    def compare(self,*rows,error=False):
        from cbb_depth import scan
        from collections import Counter
        def contracts(item,venue,call):
            if error and venue=="novig":
                raise TimeoutError
            return [c for c,_ in rows if c.venue==venue]
        with patch("cbb_depth.access",return_value=("id",None)) as access, \
             patch("cbb_depth.matches",side_effect=contracts), \
             patch("cbb_depth.depth",side_effect=lambda c,call:dict(rows)[c]):
            result=scan(self.item,Counter())
            self.assertEqual(sorted(x.args[0] for x in access.call_args_list),["kalshi","novig"])
            return result

    def test_points_before_payout_both_directions(self):
        for a,b in [("kalshi","novig"),("novig","kalshi"),("kalshi","kalshi")]:
            better=self.offer(a,-2.5,".51")
            worse=self.offer(b,-4.5,".47")
            self.assertEqual(self.compare(worse,better)[0][0],better[0])

    def test_fee_tie_and_dog(self):
        self.item["alert"].update(line=3,rule="dog")
        self.item["game"]["home_spread"]=5
        k=self.offer("kalshi",3.5,".49")
        n=self.offer("novig",3.5,".495")
        self.assertEqual(self.compare(k,n)[0][0],n[0])
        self.assertEqual(self.compare(k,n,self.offer("kalshi",4.5,".51"))[0][0].line,D("4.5"))

    def test_price_depth_and_failed_lookup(self):
        fallback=self.offer("novig",-4.5,".49")
        for better in [self.offer("kalshi",-2.5,".53"),self.offer("kalshi",-2.5,".49",1)]:
            self.assertEqual(self.compare(fallback,better)[0][0],fallback[0])
        self.assertEqual(self.compare(self.offer("kalshi",-4.5,".49"),error=True),[])

    def test_reprice_switch_after_zero_fill(self):
        worse=self.offer("kalshi",-4.5,".49")
        better=self.offer("novig",-2.5,".51")
        before=self.compare(worse)
        after=self.compare(worse,better)
        ledger=Atomic()
        save=Mock()
        posts=[]
        oid=str(uuid.uuid4())
        def kalshi(path,payload):
            posts.append(payload)
            return dict(order_id="id",client_order_id=payload["client_order_id"],remaining_count="0",fill_count="0")
        def novig(path,payload=None):
            if payload:
                posts.append(payload)
                return dict(orderId=oid,clientId=payload["clientId"])
            return dict(posts[-1],orderId=oid,marketId=better[0].market,status="FILLED",remaining=0)
        def refresh(item,c):
            return (kalshi,before[0][1]) if c.venue=="kalshi" else (novig,after[0][1])
        def run():
            return execute(self.item,worse[0],ledger,save,lambda:True,refresh)
        with patch("cbb_execution.fund",return_value=D(10)), \
             patch("cbb_execution.scan",side_effect=[before,after,after]):
            self.assertEqual(run(),"empty")
            self.assertEqual(run(),"filled")
            self.assertEqual(run(),"locked")
        self.assertEqual(len(posts),2)
        self.assertEqual(save.call_args.args[0]["venue"],"novig")
        self.assertEqual(save.call_args.args[0]["line"],"-2.5")
