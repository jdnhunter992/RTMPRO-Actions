import unittest

from scripts.publish_propline import board_quote_rows, market_quote_rows, prop_quote_fields


class PropLineBoardTests(unittest.TestCase):
    def test_board_keeps_live_and_opening_quotes_without_detail_metadata(self):
        detail = {
            'history': [{'price': -110}], 'opening_age_seconds': 300,
            'closing_line': 20, 'closing_price': -105,
            'closing_at': '2026-12-30T12:00:00Z', 'closing_is_final': False,
        }
        player = {'markets': {'yards': [
            {**detail, 'bookmaker': 'a', 'bookmaker_title': 'A', 'selection': 'Over',
             'line': 0, 'price': -115, 'opening_line': 0, 'opening_price': -110,
             'opening_at': '2026-12-29T12:00:00Z', 'market_last_update': '2026-12-30T11:00:00Z'},
            {**detail, 'bookmaker': 'b', 'selection': 'Yes', 'line': None, 'price': 120},
        ]}}
        quotes = market_quote_rows(player)['yards']
        board = prop_quote_fields(board_quote_rows(quotes))
        self.assertEqual(board['lineOptions'], prop_quote_fields(quotes)['lineOptions'])
        self.assertEqual(board['allOdds'], [
            {k: v for k, v in quote.items() if k not in detail} for quote in quotes
        ])
        for quote in quotes:
            for key, value in detail.items():
                self.assertEqual(quote[key], value)
