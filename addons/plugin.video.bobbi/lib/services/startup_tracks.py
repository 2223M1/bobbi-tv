"""Apply explicit language preferences once, at Kodi's first AV callback."""
from bobbi_core.subtitle_language import CHINESE_CODES, chinese_track


def preferred_subtitle():
    from lib.clients.subtitle.utils import get_language_code
    from lib.utils.kodi.settings import subtitle_automation_enabled
    from lib.utils.kodi.utils import get_setting
    if not subtitle_automation_enabled():
        return None
    value = str(get_setting('subtitle_language') or 'None')
    return 'zho' if value.casefold() == 'none' else get_language_code(value)


def _choice(kind, rows, language):
    from lib.clients.subtitle.utils import subtitle_language_matches
    if kind == 'subtitle' and language.casefold() in CHINESE_CODES:
        return chinese_track(rows)
    options = [row for row in rows if row.get('isforced') is not True and
               (row.get('isoriginal') is True if language == 'original'
                else subtitle_language_matches(row.get('language'), language))]
    return options[0] if len(options) == 1 else None


def apply_once(owner):
    """No delayed setter or retry. A manual override, hidden subtitles or ambiguous track wins."""
    from bobbi_platform.kodi import rpc
    from bobbi_platform.standard_subtitle_ui import request_id
    from lib.clients.subtitle.utils import get_language_code
    from lib.services.native_streams import snapshot
    from lib.utils.kodi.utils import get_setting

    row = owner.session.current
    if not row or row.get('tracks_checked') or row['state'] not in ('submitted', 'playing'):
        return
    data, revision = row['data'], owner.stream_revision

    def current():
        return (owner.host.check_profile() and not owner.closed and owner.session.current is row
                and owner.stream_revision == revision and owner.session.current_request(row['request_id'])
                and owner.player.isPlayingVideo() and request_id(owner.player) == row['request_id']
                and owner.player.getPlayingFile().partition('|')[0] == data['url'].partition('|')[0])

    if not current():
        return
    row['tracks_checked'] = True
    choices = {}
    if get_setting('auto_audio'):
        language = str(get_setting('auto_audio_language') or 'None')
        choices['audio'] = 'original' if language.casefold() == 'none' else get_language_code(language)
    if not data.get('_manual_subtitles'):
        choices['subtitle'] = preferred_subtitle()
    for kind, language in choices.items():
        if not language or not current():
            continue
        before = snapshot(rpc, kind, 'standard')
        if kind == 'subtitle' and not before['visible']:
            continue
        selected = next((r for r in before['rows'] if r['index'] == before['current']), None)
        if selected and selected.get('isdefault') is not True:
            continue
        choice = _choice(kind, before['rows'], language)
        if not choice or choice['index'] == before['current']:
            continue
        if snapshot(rpc, kind, 'standard')['proof'] != before['proof'] or not current():
            continue
        if kind == 'audio':
            rpc('Player.SetAudioStream', dict(playerid=before['player'], stream=choice['index']))
        else:
            rpc('Player.SetSubtitle', dict(playerid=before['player'], subtitle=choice['index'], enable=True))
