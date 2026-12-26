"""Item replacement and a missing acknowledgement cannot be reported as confirmed Stop."""
import pytest
from test_ce_attended_stop import Stock, FILE, REQUEST, stock_action


@pytest.mark.parametrize('case,expected', [
    ('after','different_item_observed'), ('no_end','unconfirmed'), ('lost','unconfirmed'),
    ('refused','action_rejected'), ('normal','idle_observed'),
])
def test_public_stop_observations_never_prove_a_private_terminal_receipt(case, expected):
    api = Stock(case)
    report = stock_action(api, 'stop', request=REQUEST, file_sha256=FILE, wait=lambda _: None)
    assert report['state'] == expected
    assert 'terminal_reason' not in report and 'confirmed' not in report
    assert not report['retry_allowed'] and not report['atomic_instance_bound']
    assert len(api.writes) == 1


@pytest.mark.parametrize('case', ['switched','request','idle','ambiguous'])
def test_same_player_id_does_not_authorize_a_different_item(case):
    api = Stock(case)
    with pytest.raises(ValueError):
        stock_action(api, 'stop', request=REQUEST, file_sha256=FILE, wait=lambda _: None)
    assert not api.writes
