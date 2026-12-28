"""Paint a public movie or series card. No database, account or provider imports."""
import re

BASE = 'plugin://plugin.video.bobbi/?'


def trailer_target(video, kind):
    if kind in ('movie', 'tv') and video and re.fullmatch(r'[a-zA-Z0-9_-]{11}', video):
        return f'{BASE}action=play_trailer&yt_id={video}&media_type={kind}&resolve=1'
    return ''


def public_card(kind, identifier):
    kind = {'movies': 'movie', 'tvshow': 'tv'}.get(kind, kind)
    if kind not in ('movie', 'tv') or not str(identifier).isdecimal() or int(identifier) <= 0:
        raise ValueError('CARD_IDENTITY_INVALID')
    return 'tmdb:%s:%d' % (kind, int(identifier))


def public_target(kind, identifier):
    _, kind, key = public_card(kind, identifier).split(':')
    mode = 'movies' if kind == 'movie' else 'tv'
    return f'{BASE}action=am6b_open_streaming_item&mode={mode}&id={key}&media_type={kind}'


def wide_title(text):
    """A 74 px headline fits about 18 full-width letters in the safe area."""
    return bool(text and len(text) > 18 and sum(1 if c.isascii() else 2 for c in text) > 36)


def paint(item, display):
    kind, dbtype, identifier = display['kind'], display['dbtype'], display['id']
    tag = item.getVideoInfoTag()
    tag.setMediaType(dbtype)
    if identifier:
        item.setProperty('Bobbi.Relationships', f'{BASE}action=bobbi_relationships&id={identifier}&kind={kind}')
    trailer = trailer_target(display['trailer'], kind)
    if trailer:
        tag.setTrailer(trailer)
    for language in ('zh', 'en'):
        item.setProperty('Bobbi.Title.' + language, display[language])
        item.setProperty('AM6B.Title.' + language, display[language])
    if wide_title(display['zh'] or display['work'] or display['title']):
        item.setProperty('Bobbi.Title.Wide', 'true')
    if display['original']:
        tag.setOriginalTitle(display['original'])
        item.setProperty('AM6B.Title.original', display['original'])
    if display['en']:
        item.setLabel2(display['en'])
    if kind == 'tv':
        tag.setTvShowTitle(display['work'])
        if display['season'] is not None:
            tag.setSeason(display['season'])
            if display['episode'] is not None:
                tag.setEpisode(display['episode'])
            item.setProperty('Bobbi.SeasonName', display['season_name'])
    tag.setTitle(display['title'])
    if dbtype != 'season':
        item.setLabel(display['work'] or display['title'])
    if display['plot']:
        tag.setPlot(display['plot'])
    if display['year']:
        tag.setYear(display['year'])
    if display['genres']:
        tag.setGenres(display['genres'])
    if display['score']:
        tag.setRating(float(display['score']), votes=display['votes'] or 0)


def search_title(title):
    from urllib.parse import quote_plus
    from lib.cinema.video_addons import valid_title
    return quote_plus(title.strip()) if valid_title(title) else ''


def search_menu(component, label):
    # Home is a public UI surface. Even a corrupt record can only supply an
    # encoded title, never a command, plugin ID or another query parameter.
    if component and re.fullmatch(r'(?:[A-Za-z0-9_.~+\-]|%[0-9A-F]{2}){1,1024}', component):
        return [(label, f'RunPlugin("{BASE}action=bobbi_plugin_search&title={component}")')]
    return []


def wall_row(display, make_item):
    """Build fresh controls and resolve artwork at display time for the current Kodi visit."""
    from bobbi_core.artwork import poster_art
    kind, identifier = display['kind'], display['id']
    item = make_item(label=display['query'], offscreen=True)
    if display['search'] and hasattr(item, 'addContextMenuItems'):
        import xbmcaddon
        label = xbmcaddon.Addon('plugin.video.bobbi').getLocalizedString(91879)
        entries = search_menu(display['search'], label)
        if entries:
            item.addContextMenuItems(entries)
    item.setContentLookup(False)
    item.setProperty('AM6B.Media.kind', display['media'])
    if display['pending']:
        item.setProperty('AM6B.Metadata.pending', 'true')
    if display['secondary']:
        item.setLabel2(display['secondary'])
    paint(item, display)
    tag = item.getVideoInfoTag()
    tag.setUniqueIDs({'tmdb': str(identifier)}, 'tmdb')
    date = display['air_date']
    if date and len(date) == 10 and date[:4].isdigit():
        if kind == 'movie':
            tag.setPremiered(date)
        else:
            tag.setFirstAired(date)
    art = poster_art(display['poster'], display['fanart'])
    if art:
        item.setArt(art)
    if kind == 'movie':
        item.setProperty('IsPlayable', 'false')
    else:
        apply_season(item, display['cover'], display['query'], display['en'], display['zh'])
    item.setProperty('Bobbi.CardKey', public_card(kind, identifier))
    return public_target(kind, identifier), item, kind == 'tv'


def apply_season(item, view, series_title, english_title, chinese_title):
    from bobbi_core.artwork import poster_art
    if not view:
        return False
    chinese_title = item.getProperty('Bobbi.Title.zh') or chinese_title
    english_title = item.getProperty('Bobbi.Title.en') or english_title
    series_title = chinese_title or series_title
    label = series_title
    item.setLabel(label)
    tag = item.getVideoInfoTag()
    tag.setTitle(label)
    tag.setTvShowTitle(series_title)
    tag.setSeason(view['season'])
    item.setProperty('Bobbi.SeasonName', view['name'])
    if chinese_title:
        item.setProperty('AM6B.Title.zh', chinese_title)
        item.setProperty('Bobbi.Title.zh', chinese_title)
    item.setProperty('AM6B.SeriesTitle', series_title)
    item.setProperty('AM6B.Season.number', str(view['season']))
    item.setProperty('AM6B.Season.poster_origin', view['origin'])
    if english_title:
        secondary = english_title
        item.setLabel2(secondary)
        item.setProperty('AM6B.Title.en', secondary)
        item.setProperty('Bobbi.Title.en', secondary)
    started = view['air_date']
    if started:
        tag.setYear(int(started[:4]))
        tag.setFirstAired(started)
    art = view['poster']
    if art:
        item.setArt(poster_art(art))
    # Keep series synopsis/fanart and identity, rather than mixing a later
    # season plot into the series detail/search contract.
    return True
