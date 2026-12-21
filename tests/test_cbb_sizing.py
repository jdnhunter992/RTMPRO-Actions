from decimal import Decimal as D
from unittest import TestCase
from cbb_sizing import Quote, plan, choose


class SizingTests(TestCase):
    def quote(self, venue, depth="50000", increment="1", price=".50"):
        return Quote(venue, D(price), D(depth),
                     D(".03" if venue == "novig" else ".07"), D(increment))

    def test_integer_contracts(self):
        order = plan(self.quote("kalshi"), D(".535"))
        self.assertEqual(order.quantity, 19)
        self.assertEqual(order.cost_with_fees, D("9.8325"))
        self.assertEqual(order.time_in_force, "fill_or_kill")
        self.assertTrue(order.paper_only)

    def test_novig(self):
        order = plan(self.quote("novig"), D(".535"))
        self.assertEqual(order.quantity, 1970)
        self.assertEqual(order.cost_with_fees, D("9.99775"))
        self.assertEqual(order.time_in_force, "FOK")

    def test_no_partial_or_split(self):
        offers = [(4, self.quote("kalshi","18")), (4, self.quote("novig","1969"))]
        self.assertIsNone(choose(offers, D(".535")))
        offers.append((3, self.quote("kalshi","19")))
        self.assertEqual(choose(offers,D(".535")).quantity,19)

    def test_fees_and_depth(self):
        self.assertIsNone(plan(self.quote("kalshi"),D(".51")))
        self.assertIsNone(plan(self.quote("novig","NaN"),D(".55")))
        self.assertIsNone(plan(self.quote("unknown"),D(".55")))
        self.assertIsNone(plan(self.quote("novig",".1",".01"),D(".55")))

    def test_largest_size(self):
        for venue, step, payout in [("novig","1",".01"),("kalshi","1","1"),("kalshi",".01",".01")]:
            for i in range(50,951,5):
                q = self.quote(venue,increment=step,price=str(D(i)/1000))
                result = plan(q,D(".999"))
                self.assertLessEqual(result.cost_with_fees,10)
                net = q.price + q.coefficient*q.price*(1-q.price)
                self.assertGreater((result.payout+D(payout))*net,10)
