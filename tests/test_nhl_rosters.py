import unittest
from scripts.publish_propline import nhl_player_for, is_non_player


class NHLIdentityTests(unittest.TestCase):
    def test_nhl_id_or_position_disambiguates_a_name(self):
        event = {'id': '10'}
        forward = {'id': '1', 'player_id': 'nhl:8480012', 'position': 'C', 'sweaterNumber': 40}
        defense = {'id': '1', 'player_id': 'nhl:8483678', 'position': 'D', 'sweaterNumber': 25}
        index = {'event_teams': {'10': [{'id': '1'}]}, 'by_id': {defense['player_id']: defense},
                 'by_tokens': {'elias pettersson': [forward, defense]}}
        self.assertIsNone(nhl_player_for('Elias Pettersson', None, event, index))
        self.assertIs(nhl_player_for('Elias Petterson (F)', None, event, index), forward)
        self.assertIs(nhl_player_for('Elias Nils Pettersson #25', None, event, index), defense)
        self.assertIs(nhl_player_for('Elias Pettersson', 'nhl:8483678', event, index), defense)
        self.assertIsNone(nhl_player_for('Elias Pettersson', 'nhl:8483678', {'id': '11'}, index))
        self.assertTrue(is_non_player('nhl', 'No Goalscorer'))
