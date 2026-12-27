"""The entire browser bundle may access only the active transfer and its session."""
from pathlib import Path
import re

from test_ce2097_phone_management import RETIRED, load


def test_browser_functions_and_server_permissions_agree():
    web = Path(__file__).resolve().parents[1]/'addons/plugin.video.bobbi/resources/web'
    phone = load('upload_gate', 'lib/services/phone_management.py')
    js = (web/'manage.js').read_text('utf8')
    html = (web/'manage.html').read_text('utf8')
    assert not any(action in js for action in RETIRED)
    assert not any(action in html for action in ('libraryTabs', 'historyTab', 'batchPreview', 'jobCapsule'))
    calls = re.findall(r"rpc\('([a-z_]+)'", js)
    assert len(re.findall(r'\brpc\(', js)) == len(calls)
    assert set(calls) == set(phone.ACTION_SCOPE) == {
        kind + '_' + verb for kind in ('source_import', 'subtitle_upload')
        for verb in ('begin', 'chunk', 'commit', 'cancel', 'status')}
    assert not re.search(r'\b(?:localStorage|sessionStorage|innerHTML|XMLHttpRequest|WebSocket|eval)\b', js)
    assert not re.search(r'https?://', html)
    assert set(re.findall(r"byId\('([^']+)'\)", js)) <= set(re.findall(r'id="([^"]+)"', html))
