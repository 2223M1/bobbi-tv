"""Fresh and stale catalogue capabilities must be unusable at the upload boundary."""
import pytest

from test_ce2097_phone_management import RETIRED, phone, pair, invoke


@pytest.mark.parametrize('kind', ['local_path','network_path','mounted_path','media_server','115','quark'])
@pytest.mark.parametrize('scope', ['catalog_read','catalog_review','catalog_tasks'])
def test_private_catalogue_identity_is_not_a_file_grant(phone, kind, scope):
    expected = (dict(reference_kind=kind, source_id='f'*32, namespace='a'*64, generation='b'*64)
                if kind.endswith('_path') else dict(provider=kind, authenticated=True,
                account_id=kind + ':' + 'b'*64, epoch=1))
    with pytest.raises(phone.module.PhoneError, match='ACTION_FORBIDDEN'):
        phone.module.PhoneManagement(expected, phone.manager.origin, scopes={scope})
    with pytest.raises(phone.module.PhoneError, match='ACTION_FORBIDDEN'):
        phone.module.PhoneManagement(dict(expected, local_scope='source_import'), phone.manager.origin,
                                      scopes={'source_import', scope})
    assert not phone.calls


@pytest.mark.parametrize('action', RETIRED)
def test_stale_review_posts_cannot_reach_host_even_with_a_fresh_transfer_code(phone, action):
    grant, _ = pair(phone)
    assert grant['scopes'] == ['source_import']
    assert not {'account', 'source_id', 'expected', 'generation', 'previews'} & grant.keys()
    assert not hasattr(phone.manager, 'rpc')
    for fields in ({'file_id': 'a'*64, 'request_id':'b'*32}, {'query':{'view':'files'}},
                   {'commands':[{'action':'ignore','file_id':'a'*64,'expected_revision':0,'mapping':None}]}):
        with pytest.raises(phone.module.PhoneError, match='ACTION_FORBIDDEN'):
            invoke(phone, action, fields)
        with pytest.raises(phone.module.PhoneError, match='ACTION_FORBIDDEN'):
            phone.module.parameters(action, fields)
    assert not phone.calls and invoke(phone)['state'] == 'idle'
