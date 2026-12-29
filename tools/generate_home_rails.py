"""Compile reviewed, bounded home rail and space data to static Kodi 21 XML.

This is a build tool, never an addon service. The only write targets are OUTPUT,
HERO_OUTPUT, NAV_OUTPUT and META_OUTPUT; --check validates without repairing them.
Paths and actions come from closed compiler tables, never arbitrary JSON strings.
"""
import argparse
from collections import Counter
from itertools import product
import copy
import hashlib
import json
from pathlib import Path
import re
import xml.etree.ElementTree as ET
from urllib.parse import urlencode


ROOT = Path(__file__).resolve().parents[1]
SKIN = Path('addons/skin.bobbi.cinema/1080p')
ICONS = Path('addons/skin.bobbi.cinema/media/bobbi/glass/icons')
SPEC = Path('ui/rails/home_rails.json')
OUTPUT = SKIN / 'Includes_HomeRails.generated.xml'
HERO_OUTPUT = SKIN / 'Includes_HomeHero.generated.xml'
NAV_OUTPUT = SKIN / 'Includes_HomeNav.generated.xml'
META_OUTPUT = Path('addons/script.module.bobbi.platform/lib/bobbi_platform/home_rails_meta.py')
TITLES = ('TitlePrimary', 'TitleSecondary', 'SeasonLabel', 'EpisodeLabel',
          'EpisodeTitle', 'EpisodeTitleSep')
RAIL_FIELDS_V1 = {'key', 'control_id', 'title', 'layout', 'route', 'params', 'limit', 'preloaditems'}
RAIL_FIELDS_V2 = RAIL_FIELDS_V1 | {'label_id', 'title_en'}
SPACE_FIELDS = {'key', 'label_id', 'title', 'title_en', 'icon', 'disc', 'fixed', 'default_visible', 'route', 'params'}
DISCS = {'none', 'focus', 'always'}
UNSAFE_TEXT_RE = re.compile(
    r'[\x00-\x1f\x7f$\[\]{}()<>]|(?:https?|plugin|special)://|RunScript|RunPlugin|PlayMedia|ActivateWindow',
    re.I,
)


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate RailSpec field: ' + key)
        result[key] = value
    return result


def _plain_text(value, what):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 80 or UNSAFE_TEXT_RE.search(value):
        raise ValueError(f'{what} must be plain display text')


def load_spec(path, *, root=ROOT):
    return validate(json.loads(Path(path).read_text(encoding='utf-8'), object_pairs_hook=_object), root=root)


def route_path(rail):
    """Closed route registry for Home rails. No URL, builtin or template can be provided by data."""
    route, params = rail['route'], rail['params']
    if type(params) is not dict:
        raise ValueError('Rail params must be an object')
    if route == 'continue_watching' and not params:
        query = [('action', 'continue_watching_menu')]
    elif (route == 'pinned' and set(params) == {'slot'} and type(params['slot']) is int
          and 1 <= params['slot'] <= 4 and rail['key'] == 'pinned_%d' % params['slot']):
        return None  # Optional rows have no static directory or section shortcut.
    elif route == 'personal_catalog' and params == {'mode': 'rail'}:
        query = [('action', 'personal_catalog'), ('mode', 'rail')]
    elif (route == 'emby_rail' and set(params) == {'section'}
          and params['section'] in ('resume', 'recent')):
        query = [('action', 'emby_rail'), ('section', params['section'])]
    elif (route == 'catalog' and set(params) == {'section', 'page'}
          and params['section'] in ('tv', 'movie')
          and type(params['page']) is int and params['page'] == 1):
        query = [('action', 'am6b_streaming_catalog'), ('section', params['section']), ('page', 1)]
    elif (route == 'anime_catalog' and set(params) == {'category'}
          and params['category'] in ('current_quarter', 'movies_new')):
        series = params['category'] == 'current_quarter'
        query = [('action', 'search_item'), ('api', 'tmdb'), ('mode', 'anime'),
                 ('submode', 'tv' if series else 'movies'),
                 ('category', 'Anime_Current_Quarter' if series else 'Anime_Movies_New')]
    else:
        raise ValueError('Unknown rail route or invalid typed parameters')
    return 'plugin://plugin.video.bobbi/?' + urlencode(query)


def space_dispatch(space):
    """Closed route registry for top-level navigation spaces.

    Returns (kind, target, set_section) where kind is one of:
      - 'window': target is exact ActivateWindow(...) builtin
      - 'directory': target is exact plugin:// directory URL (mutually exclusive
                     Container.Update(...,replace) vs ActivateWindow(Videos,...,return))
      - 'plugin': target is exact RunPlugin(...) builtin
    """
    route, params = space['route'], space['params']
    if type(params) is not dict:
        raise ValueError('Space params must be an object')
    if route == 'window_home' and not params:
        return ('window', 'ActivateWindow(Home)', True)
    if route == 'window_personal' and not params:
        return ('window', 'ActivateWindow(1197)', True)
    if route == 'window_favourites' and not params:
        return ('window', 'ActivateWindow(favouritesbrowser)', True)
    if route == 'window_settings' and not params:
        return ('window', 'ActivateWindow(Settings)', True)
    # The general search space offers online, personal and other sources.
    # A category shortcut already identifies its scope and can open the keyboard.
    if route == 'search_prompt' and params == {'section': 'multi'}:
        return ('window', 'ActivateWindow(1196)', True)
    if (route == 'search_prompt' and set(params) == {'section'}
            and params['section'] in ('tv', 'movie', 'anime_tv', 'anime_movie')):
        url = 'plugin://plugin.video.bobbi/?' + urlencode([
            ('action', 'bobbi_search_prompt'), ('section', params['section'])
        ])
        return ('plugin', f'RunPlugin("{url}")', False)
    if (route == 'catalog' and set(params) == {'section', 'page'}
            and params['section'] in ('tv', 'movie')
            and type(params['page']) is int and params['page'] == 1):
        url = 'plugin://plugin.video.bobbi/?' + urlencode([
            ('action', 'am6b_streaming_catalog'), ('section', params['section']), ('page', 1)
        ])
        return ('directory', url, True)
    if (route == 'anime_catalog' and set(params) == {'category'}
            and params['category'] == 'current_quarter'):
        url = 'plugin://plugin.video.bobbi/?' + urlencode([
            ('action', 'search_item'), ('api', 'tmdb'), ('mode', 'anime'),
            ('submode', 'tv'), ('category', 'Anime_Current_Quarter')
        ])
        return ('directory', url, True)
    if route == 'continue_watching' and not params:
        url = 'plugin://plugin.video.bobbi/?' + urlencode([('action', 'continue_watching_menu')])
        return ('directory', url, True)
    if route == 'personal_catalog_root' and not params:
        url = 'plugin://plugin.video.bobbi/?' + urlencode([('action', 'personal_catalog')])
        return ('directory', url, True)
    if route == 'saved_views' and not params:
        url = 'plugin://plugin.video.bobbi/?' + urlencode([('action', 'personal_catalog'), ('mode', 'views')])
        return ('directory', url, True)
    if route == 'library_root' and not params:
        return ('directory', 'plugin://plugin.video.bobbi.library/', True)
    if route == 'media_servers' and not params:
        url = 'plugin://plugin.video.bobbi.library/?' + urlencode([('action', 'root'), ('kind', 'media_server')])
        return ('directory', url, True)
    raise ValueError('Unknown space route or invalid typed parameters')


def validate(spec, *, root=ROOT):
    if type(spec) is not dict or 'schema' not in spec or type(spec['schema']) is not int:
        raise ValueError('Unsupported RailSpec schema')
    schema = spec['schema']
    if schema == 1:
        if (not ({'schema', 'rails'} <= set(spec) <= {'schema', 'rails', 'slot_preferences'})
                or ('slot_preferences' in spec and type(spec['slot_preferences']) is not bool)):
            raise ValueError('Unsupported RailSpec schema 1 fields')
        rail_fields = RAIL_FIELDS_V1
    elif schema == 2:
        if (set(spec) != {'schema', 'rails', 'spaces', 'slot_preferences'}
                or spec['slot_preferences'] is not True):
            raise ValueError('Unsupported RailSpec schema 2 fields')
        rail_fields = RAIL_FIELDS_V2
    else:
        raise ValueError('Unsupported RailSpec schema')

    rails = spec['rails']
    if type(rails) is not list or not 1 <= len(rails) <= 12:
        raise ValueError('Expected 1 to 12 home rails')
    keys, ids, label_ids = set(), set(), set()
    for rail in rails:
        valid_rail_sets = (RAIL_FIELDS_V1,) if schema == 1 else (RAIL_FIELDS_V1, RAIL_FIELDS_V2)
        if type(rail) is not dict or set(rail) not in valid_rail_sets:
            raise ValueError('Unexpected RailSpec fields')
        key, control_id, title = rail['key'], rail['control_id'], rail['title']
        if not isinstance(key, str) or not re.fullmatch(r'[a-z][a-z0-9_]{0,47}', key) or key in keys:
            raise ValueError('Invalid or duplicate rail key')
        if type(control_id) is not int or not 9800 <= control_id <= 9899 or control_id in ids:
            raise ValueError('Invalid or duplicate rail control_id')
        _plain_text(title, 'Rail title')
        if 'label_id' in rail:
            _plain_text(rail['title_en'], 'Rail English title')
            lid = rail['label_id']
            if type(lid) is not int or not 31000 <= lid <= 31999 or lid in label_ids:
                raise ValueError('Invalid or duplicate rail label_id')
            label_ids.add(lid)
        if rail['layout'] not in ('wide', 'poster'):
            raise ValueError('Unknown rail layout')
        if type(rail['limit']) is not int or rail['limit'] != 20:
            raise ValueError('Unreviewed rail content limit')
        if type(rail['preloaditems']) is not int or rail['preloaditems'] != 2:
            raise ValueError('Unreviewed rail preload budget')
        if route_path(rail) is None and not spec.get('slot_preferences'):
            raise ValueError('Pinned rows require slot preferences')
        keys.add(key)
        ids.add(control_id)

    if schema == 2:
        spaces = spec['spaces']
        if type(spaces) is not list or not 1 <= len(spaces) <= 16:
            raise ValueError('Expected 1 to 16 home spaces')
        space_keys = set()
        icon_dir = Path(root) / ICONS
        for idx, space in enumerate(spaces):
            if type(space) is not dict or set(space) != SPACE_FIELDS:
                raise ValueError('Unexpected SpaceSpec fields')
            skey = space['key']
            if not isinstance(skey, str) or not re.fullmatch(r'[a-z][a-z0-9_]{0,47}', skey) or skey in space_keys:
                raise ValueError('Invalid or duplicate space key')
            _plain_text(space['title'], 'Space title')
            _plain_text(space['title_en'], 'Space English title')
            lid = space['label_id']
            if type(lid) is not int or not 31000 <= lid <= 31999 or lid in label_ids:
                raise ValueError('Invalid or duplicate space label_id')
            label_ids.add(lid)
            icon = space['icon']
            if not isinstance(icon, str) or not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,47}', icon):
                raise ValueError('Invalid space icon name')
            if icon_dir.is_dir() and not (icon_dir / f'{icon}.png').is_file():
                raise ValueError('Missing space icon asset: ' + icon)
            if space['disc'] not in DISCS:
                raise ValueError('Unknown space disc style')
            if type(space['fixed']) is not bool or type(space['default_visible']) is not bool:
                raise ValueError('Space booleans must be bool')
            if idx == 0:
                if skey != 'home' or not space['fixed'] or not space['default_visible']:
                    raise ValueError('Home must be fixed first and default visible')
            elif space['fixed'] or skey == 'home':
                raise ValueError('Only the leading home space may be fixed')
            space_dispatch(space)
            space_keys.add(skey)
    return spec


def _rail_label_expr(rail):
    if rail['route'] == 'pinned':
        return f"$INFO[Skin.String(BobbiPinned{rail['params']['slot']}Title)]"
    return f"$LOCALIZE[{rail['label_id']}]" if 'label_id' in rail else rail['title']


def _has(control_id):
    return f'Integer.IsGreater(Container({control_id}).NumItems,0)'


def _remembered(control_id):
    return f'String.IsEqual(Window(Home).Property(BobbiRail),{control_id})'


def _focus(control_id):
    return f'Control.HasFocus({control_id})'


def _any_focus(ids):
    terms = [_focus(control_id) for control_id in ids]
    return terms[0] if len(terms) == 1 else '[' + ' | '.join(terms) + ']'


def _value(variable, text, condition=None):
    node = ET.SubElement(variable, 'value', {} if condition is None else {'condition': condition})
    node.text = str(text)


def _is_resume_rail(rail):
    return rail['route'] == 'continue_watching' or (
        rail['route'] == 'emby_rail' and rail['params'].get('section') == 'resume'
    )


def _pin(rail):
    return f"BobbiPinned{rail['params']['slot']}" if rail['route'] == 'pinned' else ''


def _guard(rail):
    return f'Skin.HasSetting({_pin(rail)}) + ' if _pin(rail) else ''


def _enabled(rail):
    visible = f"!Skin.HasSetting(BobbiHideRail_{rail['key']})"
    if rail['key'] == 'continue_watching':
        return f'[{visible} | !Skin.HasSetting(BobbiHideRail_emby_resume)]'
    return _guard(rail) + visible


def _pin_feeds(feed, rail, enabled, revision, order):
    # The editor stores only catalog keys, opaque IDs and a display title. Never
    # interpret a user-supplied plugin, action, filesystem path or builtin.
    pin = _pin(rail)
    main = 'plugin://plugin.video.bobbi/?action='
    library = 'plugin://plugin.video.bobbi.library/?action='
    for kind, target in (
        ('server', main + 'emby_rail&$INFO[Skin.String(' + pin + 'Query)]' + revision),
        ('library', library + 'home_browse&source=$INFO[Skin.String(' + pin + 'Query)]'),
        ('drives', library + 'home_drives'),
        ('wall', main + 'personal_catalog&wall=1&mode=rail&view=works&sort=recent_added' + revision),
        ('collection', main + 'handle_collection_details&collection_id=$INFO[Skin.String(' + pin + 'Query)]&rail=' + rail['key']),
    ):
        condition = f'{enabled} + String.IsEqual(Skin.String({pin}Kind),{kind})'
        _value(feed, target, condition)
        if kind == 'library':
            # home_browse takes only a source ID. An edit or removal leaves
            # its URL unchanged. An empty sort keeps Kodi's player refresh.
            _value(order, 'playlist', f'![{condition}]')


def _rail_positions(rails):
    for slot in range(1, len(rails) + 1):
        for rail in rails:
            yield slot, rail
    yield from enumerate(rails, len(rails) + 1)


def _rank(rail):
    return f"Control.GetLabel({rail['control_id'] + 100})"


def _rank_at(rail, slot):
    return _guard(rail) + f'Integer.IsEqual({_rank(rail)},{slot})'


def _rank_labels(doc, rows, rails):
    """Resolve first saved occurrence once per row, with an ordered fallback.

    Zero means unavailable. Reusing a native label avoids expanding 'none of
    the preceding slots matched' into every Up, Down and preview predicate.
    No Python runs on navigation. An unbound pin creates no controls at all.
    """
    # With no overrides the first seven rows can use slots 1..7 directly.
    # Do not walk the entire custom permutation to reach the default tail.
    ET.SubElement(doc, 'expression', name='BobbiDefaultRailOrder').text = ' + '.join(
        f'String.IsEmpty(Skin.String(BobbiRailSlot{slot}))' for slot in range(1, len(rails) + 1)
    )
    template = ET.SubElement(doc, 'include', name='HomeRailRank')
    for param in ('id', 'rank'):
        ET.SubElement(template, 'param', name=param)
    label = ET.SubElement(ET.SubElement(template, 'definition'), 'control', type='label', id='$PARAM[id]')
    for key, val in [('left', '-2000'), ('width', '80'), ('height', '1'), ('label', '$PARAM[rank]')]:
        ET.SubElement(label, key).text = val
    for fallback, rail in enumerate(rails, len(rails) + 1):
        cid = rail['control_id']
        name = f'BobbiRailRank_{cid}'
        var = ET.SubElement(doc, 'variable', name=name)
        _value(var, 0, f'!$EXP[BobbiRailAvailable_{cid}]')
        _value(var, fallback - len(rails), '$EXP[BobbiDefaultRailOrder]')
        if rail['key'] == 'continue_watching':
            # Old profiles could keep only the server row. Its position wins
            # until the first explicit save rewrites the normalized order.
            for slot in range(1, len(rails) + 1):
                _value(var, slot, 'Skin.HasSetting(BobbiHideRail_continue_watching) + '
                       f'String.IsEqual(Skin.String(BobbiRailSlot{slot}),emby_resume)')
        for slot in range(1, len(rails) + 1):
            _value(var, slot, f"String.IsEqual(Skin.String(BobbiRailSlot{slot}),{rail['key']})")
        _value(var, fallback)
        node = ET.SubElement(rows, 'include', content='HomeRailRank')
        if _pin(rail):
            node.set('condition', f'Skin.HasSetting({_pin(rail)})')
        ET.SubElement(node, 'param', name='id', value=str(cid + 100))
        ET.SubElement(node, 'param', name='rank', value=f'$VAR[{name}]')


def _rail_position_label(doc, rails, name, selected):
    # Evaluate the position once via a label. Kodi expands $EXP recursively,
    # so inlining "all preceding slots" in each destination is very expensive.
    label = ET.SubElement(doc, 'variable', name=name)
    for rail in rails:
        _value(label, f'$INFO[{_rank(rail)}]', _guard(rail) + selected(rail['control_id']))
    _value(label, 0)


def _rail_neighbor(doc, rails, name, position_label, *, upwards=False):
    variable = ET.SubElement(doc, 'variable', name=name)
    positions = list(_rail_positions(rails))
    rank = f'Control.GetLabel({position_label})'
    for slot, rail in (reversed(positions) if upwards else positions):
        if slot == (2 * len(rails) if upwards else 1):
            continue
        direction = (f'Integer.IsGreater({rank},{slot})' if upwards else
                     f'Integer.IsGreater({rank},0) + Integer.IsLess({rank},{slot})')
        _value(variable, rail['control_id'], f'{direction} + {_rank_at(rail, slot)}')
    return variable


def _library_preview(focus, rails):
    """Prefer real cards over the initial library hint, without changing any rail's rank."""
    if rails[0]['route'] != 'continue_watching':
        return
    resume = rails[0]['control_id']
    first = _rank_at(rails[0], 1)
    # Evaluate the full default-order check once, only for a settled library
    # hint. Real history, Add Source, Retry and explicit choices stay first.
    hint = (f'String.IsEqual(Container({resume}).ListItem.Property(Bobbi.Resume.Action),library) + '
            f'Integer.IsEqual(Container({resume}).NumItems,1) + !Container({resume}).IsUpdating + '
            'String.IsEmpty(Window(Home).Property(BobbiRail)) + $EXP[BobbiDefaultRailOrder]')
    _value(focus, resume, f'{first} + ![{hint}]')
    for slot, rail in enumerate(rails[1:], 2):
        cid = rail['control_id']
        item = f'Container({cid}).ListItem'
        if rail['route'] == 'emby_rail':
            # Recent server cards have no rail state. A generic folder icon
            # offers no artwork for the first preview.
            card = f'!String.IsEmpty({item}.Property(Bobbi.Emby.SourceId)) + !String.IsEmpty({item}.Art(poster))'
        elif rail['route'] in ('catalog', 'anime_catalog', 'personal_catalog'):
            card = (f'String.IsEqual({item}.Property(Bobbi.Rail.State),ready) + '
                    f'!String.IsEmpty({item}.Property(Bobbi.CardKey))')
        else:
            continue
        _value(focus, cid, f'{first} + {_rank_at(rail, slot)} + !Container({cid}).IsUpdating + {card}')


def render(spec, title_source, *, root=ROOT):
    """Pure deterministic compiler; title fallback rules have one handwritten owner."""
    validated = validate(spec, root=root)
    localized = validated['schema'] >= 2
    rails = validated['rails']
    slot_mode = bool(validated.get('slot_preferences'))
    ids = [rail['control_id'] for rail in rails]
    doc = ET.Element('includes')
    doc.append(ET.Comment(' Generated by tools/generate_home_rails.py; edit ui/rails/home_rails.json. '))
    rows = ET.SubElement(doc, 'include', {'name': 'HomeRails'})
    if slot_mode:
        for layout, pitch in [('poster', 224), ('wide', 360)]:
            ET.SubElement(rows, 'param', name=layout + '_pitch').text = str(pitch)
        rows = ET.SubElement(rows, 'definition')
    for rail in rails:
        item = ET.SubElement(rows, 'include', {'content': 'HomeRailWide' if rail['layout'] == 'wide' else 'HomeRail'})
        url = route_path(rail)
        order = None
        if _pin(rail):
            item.set('condition', f'Skin.HasSetting({_pin(rail)})')
        if slot_mode:
            # An empty provider URL does not enqueue a Kodi directory job.
            # On a cold Home only the public recommendations can wait.
            # Once released, even offscreen providers stay mounted.
            name = f"BobbiRailFeed_{rail['control_id']}"
            feed = ET.SubElement(doc, 'variable', name=name)
            key = rail['key']
            revision = f'&rail={key}&revision=$INFO[Window(Home).Property(Bobbi.Rail.Revision.{key})]'
            ready = '!String.IsEmpty(Window(Home).Property(Bobbi.Home.Ready)) + '
            if rail['route'] in ('catalog', 'anime_catalog'):
                ready = 'String.IsEqual(Window(Home).Property(Bobbi.Home.Ready),true) + '
            enabled = ready + _enabled(rail)
            if _pin(rail):
                order = ET.SubElement(doc, 'variable', name=f"BobbiPinOrder_{rail['control_id']}")
                _pin_feeds(feed, rail, enabled, revision, order)
            else:
                if rail['key'] == 'continue_watching':
                    _value(feed, url + '&server_resume=0' + revision,
                           ready + '!Skin.HasSetting(BobbiHideRail_continue_watching) + Skin.HasSetting(BobbiHideRail_emby_resume)')
                    _value(feed, url + '&local_resume=0' + revision,
                           ready + 'Skin.HasSetting(BobbiHideRail_continue_watching) + !Skin.HasSetting(BobbiHideRail_emby_resume)')
                _value(feed, url + revision, enabled)
            url = f'$VAR[{name}]'
        params = [('id', rail['control_id']), ('key', rail['key']), ('title', _rail_label_expr(rail)),
                  ('content', url), ('limit', rail['limit']), ('preloaditems', rail['preloaditems'])]
        if slot_mode:
            if order is not None:
                params.append(('sortby', f"$VAR[{order.get('name')}]"))
            params.append(('vis', f"$EXP[BobbiRailVisible_{rail['control_id']}]"))
            params.append(('pitch', f"$PARAM[{rail['layout']}_pitch]"))
        for key, value in params:
            ET.SubElement(item, 'param', {'name': key, 'value': str(value)})

    if not slot_mode:
        ET.SubElement(doc, 'expression', {'name': 'BobbiHomeHasItems'}).text = ' | '.join(_has(i) for i in ids)
        ET.SubElement(doc, 'expression', {'name': 'BobbiHomeUpdating'}).text = ' | '.join(f'Container({i}).IsUpdating' for i in ids)
        focus = ET.SubElement(doc, 'variable', {'name': 'HomeContentFocus'})
        for i in ids:
            _value(focus, i, _remembered(i) + ' + ' + _has(i))
        for i in ids:
            _value(focus, i, _has(i))
        _value(focus, 9701, '$EXP[BobbiHomeUpdating]')
        _value(focus, 9870)
        up = ET.SubElement(doc, 'variable', {'name': 'HomeRailUp'})
        for index in range(len(ids) - 2, -1, -1):
            _value(up, ids[index], _any_focus(ids[index + 1:]) + ' + ' + _has(ids[index]))
        _value(up, 9701)
        down = ET.SubElement(doc, 'variable', {'name': 'HomeRailDown'})
        for index in range(1, len(ids)):
            _value(down, ids[index], _any_focus(ids[:index]) + ' + ' + _has(ids[index]))
        for i in ids:
            _value(down, i, _focus(i))
        _value(down, 9701)
        def _stage_targets(remembered):
            return [(i, (_remembered(i) + ' + ' if remembered else '') + _has(i)) for i in ids]

        def _progress_guard(rail):
            return _remembered(rail['control_id'])
    else:
        for r in rails:
            cid = r['control_id']
            ET.SubElement(doc, 'expression', {'name': f'BobbiRailVisible_{cid}'}).text = (
                f'String.IsEqual(Control.GetLabel(9791),{cid}) | String.IsEqual(Control.GetLabel(9792),{cid})'
            )
        ET.SubElement(doc, 'expression', {'name': 'BobbiHomeAnyRailHidden'}).text = ' | '.join(
            '!'+_enabled(r) if r['key'] == 'continue_watching' else
            f"[{_guard(r)}Skin.HasSetting(BobbiHideRail_{r['key']})]" for r in rails
        )
        ET.SubElement(doc, 'expression', {'name': 'BobbiHomeHasItems'}).text = ' | '.join(
            f"$EXP[BobbiRailAvailable_{r['control_id']}]" for r in rails
        )
        ET.SubElement(doc, 'expression', {'name': 'BobbiHomeUpdating'}).text = ' | '.join(
            f"[{_enabled(r)} + Container({r['control_id']}).IsUpdating]" for r in rails
        )
        focus = ET.SubElement(doc, 'variable', name='HomeContentFocus')
        for rail in rails:
            cid = rail['control_id']
            enabled = _enabled(rail) + ' + ' + _has(cid)
            ET.SubElement(doc, 'expression', name=f'BobbiRailAvailable_{cid}').text = enabled
            _value(focus, cid, f'{_remembered(cid)} + $EXP[BobbiRailAvailable_{cid}]')
        _rank_labels(doc, rows, rails)
        _library_preview(focus, rails)
        for slot, rail in _rail_positions(rails):
            _value(focus, rail['control_id'], _rank_at(rail, slot))
        _value(focus, 9701, '$EXP[BobbiHomeUpdating]')
        _value(focus, 9870)

        _rail_position_label(doc, rails, 'HomeFocusedPosition', _focus)
        up = _rail_neighbor(doc, rails, 'HomeRailUp', 9796, upwards=True)
        _value(up, 9681)
        down = _rail_neighbor(doc, rails, 'HomeRailDown', 9796)
        for rail in rails:
            cid = rail['control_id']
            _value(down, cid, _guard(rail) + _focus(cid))
        _value(down, 9701)

    if not slot_mode:
        for name in ('StageArt', 'StageMeta', 'StagePlot'):
            variable = ET.SubElement(doc, 'variable', {'name': name})
            for remembered in (True, False):
                for i, condition in _stage_targets(remembered):
                    item = f'Container({i}).ListItem'
                    if name == 'StageArt':
                        for field in ('fanart', 'tvshow.fanart'):
                            _value(variable, f'$INFO[{item}.Art({field})]', condition + f' + !String.IsEmpty({item}.Art({field}))')
                        _value(variable, f'$INFO[{item}.Art(thumb)]', condition)
                    elif name == 'StageMeta':
                        _value(variable, f'$INFO[{item}.Year]$INFO[{item}.Genre,   ·   ]$INFO[{item}.Rating,   ·   ★ ]', condition)
                    else:
                        _value(variable, f'$INFO[{item}.Plot]', condition)

        progress = ET.SubElement(doc, 'variable', {'name': 'StageProgress'})
        for rail in rails:
            if _is_resume_rail(rail):
                i = rail['control_id']
                guard = _progress_guard(rail)
                for field in ('Property(PercentPlayed)', 'PercentPlayed'):
                    cond = f'{guard} + Integer.IsGreater(Container({i}).ListItem.{field},0)'
                    if localized:
                        _value(progress, f'$INFO[Container({i}).ListItem.{field}]% $LOCALIZE[31568]',
                               f'String.IsEqual($LOCALIZE[31459],en) + {cond}')
                        _value(progress, f'$LOCALIZE[31568] $INFO[Container({i}).ListItem.{field}]%', cond)
                    else:
                        _value(progress, f'已看 $INFO[Container({i}).ListItem.{field}]%', cond)

        for i in ids:
            for name in TITLES:
                source = title_source.find(f"variable[@name='{name}']")
                if source is None:
                    raise ValueError('Missing handwritten title fallback: ' + name)
                variable = copy.deepcopy(source)
                variable.set('name', f'{name}_{i}')
                if not localized:
                    for child in list(variable):
                        if (child.get('condition') or '').startswith('String.IsEqual($LOCALIZE[31459],en)'):
                            variable.remove(child)
                        elif child.text == '$LOCALIZE[31577]':
                            child.text = '特别篇'
                for node in variable.iter():
                    node.attrib = {key: value.replace('ListItem.', f'Container({i}).ListItem.') for key, value in node.attrib.items()}
                    if node.text:
                        node.text = node.text.replace('ListItem.', f'Container({i}).ListItem.')
                doc.append(variable)

        for name in TITLES[:-1]:
            variable = ET.SubElement(doc, 'variable', {'name': 'Stage' + name})
            for remembered in (True, False):
                for i, condition in _stage_targets(remembered):
                    _value(variable, f'$VAR[{name}_{i}]', condition)
    else:
        # HomeContentFocus (label 9791) already resolves remembered rail, slot
        # order, hidden rails and empty fallback. StagePlot and StageTitlePrimary
        # read 9791 directly (8 branches each instead of 72) and unused legacy
        # Stage* / per-rail title variants are omitted.
        stage_plot = ET.SubElement(doc, 'variable', {'name': 'StagePlot'})
        for r in rails:
            i = r['control_id']
            _value(stage_plot, f'$INFO[Container({i}).ListItem.Plot]', _current(i))

        title_primary_source = title_source.find("variable[@name='TitlePrimary']")
        if title_primary_source is None:
            raise ValueError('Missing handwritten title fallback: TitlePrimary')
        for i in ids:
            variable = copy.deepcopy(title_primary_source)
            variable.set('name', f'TitlePrimary_{i}')
            for node in variable.iter():
                node.attrib = {key: value.replace('ListItem.', f'Container({i}).ListItem.') for key, value in node.attrib.items()}
                if node.text:
                    node.text = node.text.replace('ListItem.', f'Container({i}).ListItem.')
            doc.append(variable)

        stage_title = ET.SubElement(doc, 'variable', {'name': 'StageTitlePrimary'})
        for r in rails:
            i = r['control_id']
            _value(stage_title, f'$VAR[TitlePrimary_{i}]', _current(i))

    ET.indent(doc, space='  ')
    return b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(doc, encoding='utf-8') + b'\n'


def _current(control_id):
    """The rail occupying the visible slot (label 9791 = $VAR[HomeContentFocus])."""
    return f'String.IsEqual(Control.GetLabel(9791),{control_id})'


def _no_art(control_id):
    item = f'Container({control_id}).ListItem'
    return ' + '.join(f'String.IsEmpty({item}.Art({field}))'
                      for field in ('fanart', 'tvshow.fanart', 'poster', 'landscape'))


def _page_control(root, rails):
    """Compile a compact 8-slot page indicator (identical pixel geometry, -74% animations)."""
    for name, field in [('BobbiPageItem', 'CurrentItem'), ('BobbiPageCount', 'NumItems')]:
        var = ET.SubElement(root, 'variable', name=name)
        for rail in rails:
            i = rail['control_id']
            _value(var, f'$INFO[Container({i}).{field}]', _current(i))
        _value(var, 0)

    max_items = max(rail['limit'] for rail in rails)
    max_slots = min(8, max_items)

    # Memoized end-slot predicates: short-circuit in 1 check on idle Home (k=1).
    if max_slots >= 7:
        s6_terms = ['[Integer.IsEqual(Control.GetLabel(9795),7) + Integer.IsEqual(Control.GetLabel(9794),7)]']
        s6_terms.extend(
            f'[Integer.IsEqual(Control.GetLabel(9795),{n}) + Integer.IsGreater(Control.GetLabel(9794),{n - 2})]'
            for n in range(8, max_items + 1)
        )
        ET.SubElement(root, 'expression', name='BobbiPageSlot6Plus').text = (
            'Integer.IsGreater(Control.GetLabel(9794),6) + [' + ' | '.join(s6_terms) + ']'
        )
    if max_slots >= 8:
        s7_terms = [
            f'[Integer.IsEqual(Control.GetLabel(9795),{n}) + Integer.IsEqual(Control.GetLabel(9794),{n})]'
            for n in range(8, max_items + 1)
        ]
        ET.SubElement(root, 'expression', name='BobbiPageSlot7').text = (
            'Integer.IsGreater(Control.GetLabel(9794),7) + [' + ' | '.join(s7_terms) + ']'
        )
    if max_items > max_slots:
        ro_terms = ['!Integer.IsGreater(Control.GetLabel(9794),6)']
        ro_terms.extend(
            f'[Integer.IsEqual(Control.GetLabel(9795),{n}) + !Integer.IsGreater(Control.GetLabel(9794),{n - 3})]'
            for n in range(max_slots + 2, max_items + 1)
        )
        ET.SubElement(root, 'expression', name='BobbiPageRightOverflow').text = (
            f'Integer.IsGreater(Control.GetLabel(9795),{max_slots}) + [' + ' | '.join(ro_terms) + ']'
        )

    geometry = ET.SubElement(root, 'include', name='HomePageGeometry')
    dots = ET.SubElement(root, 'include', name='HomePageDots')
    travel = ET.SubElement(root, 'include', name='HomePageTravel')

    def use(parent, template, **values):
        node = ET.SubElement(parent, 'include', content=template)
        for key, value in values.items():
            ET.SubElement(node, 'param', name=key, value=str(value))

    # Collapse all count >= max_slots (8..20) into a single track + centering animation.
    for count in range(2, max_slots + 1):
        inner_w = 30 + (count - 1) * 21
        pill_w = inner_w + 29
        cond = (
            f'Integer.IsGreater(Control.GetLabel(9795),{max_slots - 1})'
            if count == max_slots and max_items > max_slots else
            f'Integer.IsEqual(Control.GetLabel(9795),{count})'
        )
        ET.SubElement(geometry, 'animation', effect='slide', start='0,0', end=f'{-(inner_w // 2)},0',
                      time='0', condition=cond).text = 'Conditional'
        use(geometry, 'HomePageTrack', visible=cond, width=pill_w)

    # 7 fixed slot dots (0..6) around the 1 active pill: only slots 0 & 6 ever taper.
    for slot_i in range(max_slots - 1):
        vis = f'Integer.IsGreater(Control.GetLabel(9795),{slot_i + 1})'
        if slot_i <= 4:
            part = f'!Integer.IsGreater(Control.GetLabel(9794),{slot_i + 1})'
        elif slot_i == 5:
            part = '!$EXP[BobbiPageSlot6Plus]'
        else:
            part = '!$EXP[BobbiPageSlot7]'
        if slot_i == 0 and max_items > max_slots:
            taper = f'Integer.IsGreater(Control.GetLabel(9795),{max_slots}) + Integer.IsGreater(Control.GetLabel(9794),6)'
            use(dots, 'HomePageDot', left=slot_i * 21, visible=vis, part=part, taper=taper)
        elif slot_i == max_slots - 2 and max_items > max_slots:
            use(dots, 'HomePageDot', left=slot_i * 21, visible=vis, part=part, taper='$EXP[BobbiPageRightOverflow]')
        else:
            use(dots, 'HomePageDotPlain', left=slot_i * 21, visible=vis, part=part)

    # Active pill travel: 7 direct steps (slot 0 -> slot 7) with zero conveyor shift.
    for step in range(1, max_slots):
        if step <= 5:
            when = f'Integer.IsGreater(Control.GetLabel(9794),{step})'
        elif step == 6:
            when = '$EXP[BobbiPageSlot6Plus]'
        else:
            when = '$EXP[BobbiPageSlot7]'
        use(travel, 'HomePageStep', when=when, dx=21)


def _stage_art(doc, rails):
    """Coalesce repeated background changes, independently for each public shelf."""
    art = ET.SubElement(doc, 'variable', name='HomeStageArt')
    markers = ET.SubElement(doc, 'include', name='HomeArtMoves')
    public = (rail for rail in rails if rail['route'] in ('catalog', 'anime_catalog'))
    for marker, rail in enumerate(public, start=9780):
        i = rail['control_id']
        name = f'HomeArtActive_{i}'
        ET.SubElement(doc, 'expression', name=name).text = (
            f'Control.HasFocus({i}) + {_current(i)} + Window.IsActive(home) + '
            '!System.HasVisibleModalDialog + !Player.HasMedia + !Skin.HasSetting(BobbiReduceMotion) + '
            f'!Container({i}).IsUpdating + !String.IsEmpty(Container({i}).ListItem.Art(fanart))')
        active = f'$EXP[{name}]'
        # Kodi 21 exposes the image filename via GetLabel. Require the same
        # shelf on both frames so a vertical move never borrows another title.
        _value(art, '$INFO[Control.GetLabel(9797)]',
               f'{active} + Control.IsEnabled({marker}) + Control.IsVisible({marker}) + '
               '!String.IsEmpty(Control.GetLabel(9797))')
        group = ET.SubElement(markers, 'control', type='group', id=str(marker))
        ET.SubElement(group, 'left').text = '-2000'
        ET.SubElement(group, 'width').text = '1'
        ET.SubElement(group, 'height').text = '1'
        ET.SubElement(group, 'enable').text = active
        ET.SubElement(group, 'visible').text = (
            f'{active} + [Container({i}).OnNext | Container({i}).OnPrevious]')
        ET.SubElement(group, 'animation', effect='fade', start='100', end='100',
                      time='0', delay='125', reversible='false').text = 'Hidden'
    _value(art, '$VAR[HeroArt]')


def render_hero(spec, *, root=ROOT):
    """Native glass stage selectors kept apart from the frozen rail selector set."""
    validated = validate(spec, root=root)
    localized = validated['schema'] >= 2
    rails = validated['rails']
    slot_mode = bool(validated.get('slot_preferences'))
    ids = [rail['control_id'] for rail in rails]
    doc = ET.Element('includes')
    doc.append(ET.Comment(' Generated by tools/generate_home_rails.py; edit ui/rails/home_rails.json. '))

    if slot_mode:
        _rail_position_label(doc, rails, 'HomeDisplayPosition', _current)
        _rail_neighbor(doc, rails, 'HomeNextRail', 9793)
    else:
        following = ET.SubElement(doc, 'variable', {'name': 'HomeNextRail'})
        for index, i in enumerate(ids):
            for after in ids[index + 1:]:
                _value(following, after, _current(i) + ' + ' + _has(after))
    # HomeContentFocus already owns remembered rail, slot order and empty/hidden
    # fallback. Every hero field must belong to that same selected rail.
    targets = [(rail, _current(rail['control_id']) + ' + ' + _has(rail['control_id']))
               for rail in rails]

    _stage_art(doc, rails)
    art = ET.SubElement(doc, 'variable', {'name': 'HeroArt'})
    for rail, condition in targets:
        i = rail['control_id']
        item = f'Container({i}).ListItem'
        for field in ('fanart', 'tvshow.fanart'):
            _value(art, f'$INFO[{item}.Art({field})]', condition + f' + !String.IsEmpty({item}.Art({field}))')
        if rail['route'] == 'continue_watching':
            _value(art, 'bobbi/glass/settings-bg.png',
                   condition + f' + [String.IsEqual({item}.Property(Bobbi.Resume.Action),add) | '
                   f'String.IsEqual({item}.Property(Bobbi.Resume.Action),library)]')
        if rail['layout'] == 'wide' and _is_resume_rail(rail):
            _value(art, f'$INFO[{item}.Art(thumb)]', condition + f' + !String.IsEmpty({item}.Art(thumb))')
    for position in range(8):
        for rail, base_cond in targets:
            i = rail['control_id']
            item = f'Container({i}).ListItemAbsolute({position})'
            _value(art, f'$INFO[{item}.Art(fanart)]', base_cond + f' + !String.IsEmpty({item}.Art(fanart))')
    logo = ET.SubElement(doc, 'variable', {'name': 'HeroLogo'})
    has_logo = []
    for i in ids:
        item = f'Container({i}).ListItem'
        for field in ('clearlogo', 'tvshow.clearlogo'):
            condition = _current(i) + f' + !String.IsEmpty({item}.Art({field}))'
            _value(logo, f'$INFO[{item}.Art({field})]', condition)
            has_logo.append('[' + condition + ']')
    ET.SubElement(doc, 'expression', {'name': 'BobbiHeroHasLogo'}).text = ' | '.join(has_logo)
    caption = ET.SubElement(doc, 'variable', {'name': 'HeroCaption'})
    hint = ET.SubElement(doc, 'variable', {'name': 'HeroCaptionHint'})
    play_lbl = ET.SubElement(doc, 'variable', {'name': 'HeroPlayLabel'})
    icon = ET.SubElement(doc, 'variable', {'name': 'HeroActionIcon'})
    quiet = []
    status = []
    for rail in rails:
        i = rail['control_id']
        rtitle = _rail_label_expr(rail)
        condition = _current(i) + ' + ' + _has(i) + ' + ' + _no_art(i)
        if rail['route'] == 'continue_watching':
            prop = f'Container({i}).ListItem.Property(Bobbi.Resume.Action)'
            status.append(f'[{condition} + !String.IsEmpty({prop})]')
            for action, glyph, label, message in (
                ('add', 'plus', (31563, '添加来源'), (31996, '连接你的网盘、媒体服务器、本地目录或 U 盘')),
                ('library', 'stack', (31525, '资料库'), (31857, '开始观看的影片会显示在这里。')),
                ('retry', 'refresh', (31978, '重试'), (31579, '按确定重试')),
            ):
                selected = f'{condition} + String.IsEqual({prop},{action})'
                _value(icon, f'bobbi/glass/icons/{glyph}.png', selected)
                _value(play_lbl, f'$LOCALIZE[{label[0]}]' if localized else label[1], selected)
                _value(hint, f'$LOCALIZE[{message[0]}]' if localized else message[1], selected)
                title = '$INFO[Container(%d).ListItem.Label]' % i
                if action in ('add', 'library'):
                    title = '$LOCALIZE[31998]' if localized else '波比影院'
                _value(caption, title, selected)
        _value(caption, f'{rtitle}  ·  $INFO[Container({i}).ListItem.Label]', condition)
        if rail['route'] == 'personal_catalog':
            _value(hint, '$LOCALIZE[31565]' if localized else '按确定打开  ·  网盘与 NAS 在「我的」里添加或管理', condition)
        elif _is_resume_rail(rail):
            for field in ('Property(PercentPlayed)', 'PercentPlayed'):
                p_cond = condition + f' + Integer.IsGreater(Container({i}).ListItem.{field},0)'
                if localized:
                    _value(hint, f'$LOCALIZE[31566]  ·  $INFO[Container({i}).ListItem.{field}]% $LOCALIZE[31568]',
                           f'{p_cond} + String.IsEqual($LOCALIZE[31459],en)')
                    _value(hint, f'$LOCALIZE[31566]  ·  $LOCALIZE[31568] $INFO[Container({i}).ListItem.{field}]%', p_cond)
                else:
                    _value(hint, f'按确定继续播放  ·  已看 $INFO[Container({i}).ListItem.{field}]%', p_cond)
            _value(hint, '$LOCALIZE[31566]' if localized else '按确定继续播放', condition)
        else:
            _value(hint, '$LOCALIZE[31567]' if localized else '按确定查看', condition)
        quiet.append('[' + condition + ']')
    ET.SubElement(doc, 'expression', {'name': 'BobbiHeroQuiet'}).text = ' | '.join(quiet)

    meta_line = ET.SubElement(doc, 'variable', {'name': 'HeroMetaLine'})
    badge_lbl = ET.SubElement(doc, 'variable', {'name': 'HeroBadgeLabel'})
    _value(icon, 'bobbi/glass/icons/play.png')
    ET.SubElement(doc, 'expression', {'name': 'BobbiHeroStatus'}).text = ' | '.join(status) or 'false'
    for rail, cond in targets:
        i = rail['control_id']
        rtitle = _rail_label_expr(rail)
        item = f'Container({i}).ListItem'
        ep_cond = cond + f' + !String.IsEmpty({item}.Season) + !String.IsEmpty({item}.Episode)'
        if localized:
            _value(meta_line,
                   f'$LOCALIZE[31572] · S$INFO[{item}.Season]E$INFO[{item}.Episode]$INFO[{item}.Genre, · ]',
                   f'{ep_cond} + String.IsEqual($LOCALIZE[31459],en)')
            _value(meta_line,
                   f'$LOCALIZE[31572] · 第$INFO[{item}.Season]季第$INFO[{item}.Episode]集$INFO[{item}.Genre, · ]',
                   ep_cond)
            _value(meta_line,
                   f'$LOCALIZE[31572]$INFO[{item}.Year, · ]$INFO[{item}.Genre, · ]',
                   cond + f' + [String.IsEqual({item}.DBType,tvshow) | !String.IsEmpty({item}.Season)]')
            _value(meta_line,
                   f'$LOCALIZE[31573]$INFO[{item}.Year, · ]$INFO[{item}.Genre, · ]',
                   cond + f' + [!String.IsEmpty({item}.Year) | !String.IsEmpty({item}.Genre)]')
        else:
            _value(meta_line,
                   f'剧集 · 第$INFO[{item}.Season]季第$INFO[{item}.Episode]集$INFO[{item}.Genre, · ]',
                   ep_cond)
            _value(meta_line,
                   f'剧集$INFO[{item}.Year, · ]$INFO[{item}.Genre, · ]',
                   cond + f' + [String.IsEqual({item}.DBType,tvshow) | !String.IsEmpty({item}.Season)]')
            _value(meta_line,
                   f'电影$INFO[{item}.Year, · ]$INFO[{item}.Genre, · ]',
                   cond + f' + [!String.IsEmpty({item}.Year) | !String.IsEmpty({item}.Genre)]')
        _value(meta_line, f'{rtitle} · $INFO[{item}.Label]', cond)

        _value(badge_lbl, f'★ $INFO[{item}.Rating]', cond + f' + !String.IsEmpty({item}.Rating)')
        for field in ('Property(PercentPlayed)', 'PercentPlayed'):
            p_cond = cond + f' + Integer.IsGreater({item}.{field},0)'
            if localized:
                _value(badge_lbl, f'$INFO[{item}.{field}]% $LOCALIZE[31568]',
                       f'{p_cond} + String.IsEqual($LOCALIZE[31459],en)')
                _value(badge_lbl, f'$LOCALIZE[31568] $INFO[{item}.{field}]%', p_cond)
            else:
                _value(badge_lbl, f'已看 $INFO[{item}.{field}]%', p_cond)

        for field in ('Property(PercentPlayed)', 'PercentPlayed'):
            _value(play_lbl, '$LOCALIZE[31569]' if localized else '继续', cond + f' + Integer.IsGreater({item}.{field},0)')
        if rail['route'] in ('personal_catalog', 'pinned', 'emby_rail'):
            _value(play_lbl, '$LOCALIZE[31570]' if localized else '打开', cond + f' + {item}.IsFolder')
        _value(play_lbl, '$LOCALIZE[31571]' if localized else '播放', cond)

    _page_control(doc, rails)

    ET.indent(doc, space='  ')
    return b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(doc, encoding='utf-8') + b'\n'


def _append_space_item(content_node, space, visible_expr=None):
    kind, target, set_section = space_dispatch(space)
    item = ET.SubElement(content_node, 'item')
    ET.SubElement(item, 'label').text = f"$LOCALIZE[{space['label_id']}]"
    ET.SubElement(item, 'icon').text = f"bobbi/glass/icons/{space['icon']}.png"
    ET.SubElement(item, 'property', {'name': 'section'}).text = space['key'] if set_section else 'none'
    ET.SubElement(item, 'property', {'name': 'space_key'}).text = space['key']
    ET.SubElement(item, 'property', {'name': 'disc'}).text = space['disc']
    if visible_expr is not None:
        ET.SubElement(item, 'visible').text = visible_expr
    if set_section:
        ET.SubElement(item, 'onclick').text = f"SetProperty(BobbiSection,{space['key']},Home)"
    if space['route'] == 'window_home':
        # Home is already active on a fresh install. Selecting it should
        # resolve the visible action, never dispatch a stale playback path.
        home = 'Window.IsActive(home)'
        add = ('String.IsEqual(Control.GetLabel(9791),9810) + !Container(9810).IsUpdating + '
               'String.IsEqual(Container(9810).ListItem.Property(Bobbi.Resume.Action),add)')
        ET.SubElement(item, 'onclick', condition=f'{home} + [{add}]').text = (
            'RunPlugin(plugin://plugin.video.bobbi/?action=bobbi_add_source)')
        library = ('String.IsEqual(Control.GetLabel(9791),9810) + !Container(9810).IsUpdating + '
                   'String.IsEqual(Container(9810).ListItem.Property(Bobbi.Resume.Action),library)')
        ET.SubElement(item, 'onclick', condition=f'{home} + [{library}]').text = (
            'ActivateWindow(Videos,"plugin://plugin.video.bobbi.library/",return)')
        ET.SubElement(item, 'onclick', condition=f'{home} + ![{add}] + ![{library}] + $EXP[BobbiHomeHasItems]').text = (
            'SetFocus($VAR[HomeContentFocus])')
        ET.SubElement(item, 'onclick', condition='!' + home).text = target
    elif kind in ('window', 'plugin'):
        ET.SubElement(item, 'onclick').text = target
    elif kind == 'directory':
        ET.SubElement(item, 'onclick', {'condition': 'Window.IsActive(videos)'}).text = f'Container.Update("{target}",replace)'
        ET.SubElement(item, 'onclick', {'condition': '!Window.IsActive(videos)'}).text = f'ActivateWindow(Videos,"{target}",return)'


def render_nav(spec, *, root=ROOT):
    """Compile deduplicated static space slot expressions and unified SideNav/TopNav <content>."""
    validated = validate(spec, root=root)
    doc = ET.Element('includes')
    doc.append(ET.Comment(' Generated by tools/generate_home_rails.py; edit ui/rails/home_rails.json. '))
    if validated['schema'] < 2:
        ET.indent(doc, space='  ')
        return b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(doc, encoding='utf-8') + b'\n'

    spaces = validated['spaces']
    home_space = spaces[0]
    optional = spaces[1:]
    n_opt = len(optional)

    # The default sidebar offers Search one Up from Home. Keep the regular
    # slot on the top bar, in other windows and in every custom arrangement.
    defaults = ' + '.join(f'String.IsEmpty(Skin.String(BobbiSpaceSlot{i}))' for i in range(1, n_opt + 1))
    ET.SubElement(doc, 'expression', name='BobbiSpaceDefaultOrder').text = defaults or 'true'
    ET.SubElement(doc, 'expression', name='BobbiHomeSearchShortcut').text = (
        '!Skin.HasSetting(BobbiNavTopBar) + '
        '!Skin.HasSetting(BobbiHideSpace_search) + ' + defaults
    ) if any(sp['key'] == 'search' for sp in optional) else 'false'
    any_hidden_terms = []
    for sp in optional:
        key = sp['key']
        if sp['default_visible']:
            vis_expr = f'!Skin.HasSetting(BobbiHideSpace_{key})'
            any_hidden_terms.append(f'Skin.HasSetting(BobbiHideSpace_{key})')
        else:
            vis_expr = f'Skin.HasSetting(BobbiShowSpace_{key})'
        if key == 'search':
            vis_expr += ' + !Control.IsVisible(9705)'
        ET.SubElement(doc, 'expression', {'name': f'BobbiSpaceVis_{key}'}).text = vis_expr

    ET.SubElement(doc, 'expression', {'name': 'BobbiAnyDefaultSpaceHidden'}).text = (
        ' | '.join(any_hidden_terms) if any_hidden_terms else 'false'
    )

    for slot in range(1, n_opt + 1):
        default_sp = optional[slot - 1]
        for sp in optional:
            key = sp['key']
            if key != default_sp['key']:
                ET.SubElement(doc, 'expression', {'name': f'BobbiSpaceRaw_{slot}_{key}'}).text = (
                    f'String.IsEqual(Skin.String(BobbiSpaceSlot{slot}),{key})'
                )
        others = [
            f"$EXP[BobbiSpaceRaw_{slot}_{o['key']}]"
            for o in optional if o['key'] != default_sp['key']
        ]
        ET.SubElement(doc, 'expression', {'name': f'BobbiSpaceDefault_{slot}'}).text = (
            '![' + ' | '.join(others) + ']' if others else 'true'
        )
        ET.SubElement(doc, 'expression', {'name': f"BobbiSpaceRaw_{slot}_{default_sp['key']}"}).text = (
            f'$EXP[BobbiSpaceDefault_{slot}]'
        )

    # Compile position at window load, while visibility remains live (notably
    # the Search shortcut on the default sidebar). A destination is declared
    # once and Kodi creates exactly one list item for it, even for bad slots.
    natural = ET.SubElement(doc, 'include', name='HomeSpaceNatural')
    ordered = ET.SubElement(doc, 'include', name='HomeSpaceOrdered')
    for sp in optional:
        key = sp['key']
        item = ET.SubElement(doc, 'include', name=f'HomeSpaceItem_{key}')
        _append_space_item(item, sp, f'$EXP[BobbiSpaceVis_{key}]')
        ET.SubElement(natural, 'include', content=f'HomeSpaceItem_{key}')

    for slot in range(1, n_opt + 1):
        for sp in optional:
            key = sp['key']
            here = f'$EXP[BobbiSpaceRaw_{slot}_{key}]'
            prior = f'$EXP[BobbiSpaceSeen_{slot - 1}_{key}]' if slot > 1 else ''
            ET.SubElement(doc, 'expression', name=f'BobbiSpaceSeen_{slot}_{key}').text = (
                f'{prior} | {here}' if prior else here)
            ET.SubElement(ordered, 'include', content=f'HomeSpaceItem_{key}',
                          condition=f'{here} + !{prior}' if prior else here)
    for sp in optional:
        key = sp['key']
        ET.SubElement(ordered, 'include', content=f'HomeSpaceItem_{key}',
                      condition=f'!$EXP[BobbiSpaceSeen_{n_opt}_{key}]')

    inc = ET.SubElement(doc, 'include', name='HomeSpaceItems')
    content = ET.SubElement(inc, 'content')
    _append_space_item(content, home_space)
    if optional:
        ET.SubElement(content, 'include', content='HomeSpaceNatural', condition='$EXP[BobbiSpaceDefaultOrder]')
        ET.SubElement(content, 'include', content='HomeSpaceOrdered', condition='!$EXP[BobbiSpaceDefaultOrder]')

    # Additional user-owned destinations share the approved nav layout; a fresh profile adds no item.
    pin = ET.SubElement(content, 'item')
    ET.SubElement(pin, 'label').text = '$ADDON[plugin.video.bobbi 91882]'
    ET.SubElement(pin, 'icon').text = 'bobbi/glass/icons/bookmark.png'
    ET.SubElement(pin, 'property', name='section').text = 'none'
    ET.SubElement(pin, 'property', name='disc').text = 'focus'
    ET.SubElement(pin, 'visible').text = 'Skin.HasSetting(BobbiHasPinnedPlugins)'
    ET.SubElement(pin, 'onclick').text = 'ActivateWindow(Videos,"plugin://plugin.video.bobbi/?action=bobbi_video_addons&pins=1",return)'

    section = ET.SubElement(content, 'item')
    ET.SubElement(section, 'label').text = '$ADDON[plugin.video.bobbi 91895]'
    ET.SubElement(section, 'icon').text = 'bobbi/glass/icons/stack.png'
    ET.SubElement(section, 'property', name='section').text = 'custom'
    ET.SubElement(section, 'property', name='disc').text = 'focus'
    ET.SubElement(section, 'visible').text = 'Skin.HasSetting(BobbiHasSections)'
    ET.SubElement(section, 'onclick').text = 'RunPlugin(plugin://plugin.video.bobbi/?action=bobbi_open_section)'

    sec_lbl = ET.SubElement(doc, 'variable', {'name': 'BobbiSectionLabel'})
    sec_ico = ET.SubElement(doc, 'variable', {'name': 'BobbiSectionIcon'})
    for sp in optional:
        cond = f"String.IsEqual(Window(Home).Property(BobbiSection),{sp['key']})"
        _value(sec_lbl, f"$LOCALIZE[{sp['label_id']}]", cond)
        _value(sec_ico, f"bobbi/glass/icons/{sp['icon']}.png", cond)
    _value(sec_lbl, '$LOCALIZE[31685]', 'String.IsEqual(Window(Home).Property(BobbiSection),library)')
    _value(sec_ico, 'bobbi/glass/icons/stack.png', 'String.IsEqual(Window(Home).Property(BobbiSection),library)')
    _value(sec_lbl, f"$LOCALIZE[{home_space['label_id']}]")
    _value(sec_ico, f"bobbi/glass/icons/{home_space['icon']}.png")

    ET.indent(doc, space='  ')
    return b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(doc, encoding='utf-8') + b'\n'


def _include_settings(definitions, tree):
    pattern = re.compile(r'^(!?)Skin\.HasSetting\((\w+)\)$')
    found = set()
    for node in [*definitions.values(), tree]:
        for include in node.iter('include'):
            match = pattern.match((include.get('condition') or '').strip())
            if match:
                found.add(match[2])
    return sorted(found)


def expanded_home(root, generated, hero=None, nav=None, *, selected=None):
    """Expand the actual Home include closure, with Kodi include parameters."""
    skin, definitions, loaded = Path(root) / SKIN, {}, set()

    def load(path):
        if path in loaded:
            return
        loaded.add(path)
        if path.name == OUTPUT.name:
            tree = ET.fromstring(generated)
        elif path.name == HERO_OUTPUT.name and hero is not None:
            tree = ET.fromstring(hero)
        elif path.name == NAV_OUTPUT.name and nav is not None:
            tree = ET.fromstring(nav)
        else:
            tree = ET.parse(path).getroot()
        for node in tree:
            if node.tag == 'include' and node.get('file'):
                child = (path.parent / node.get('file')).resolve()
                if not child.is_relative_to(skin.resolve()):
                    raise ValueError('Include escapes skin directory')
                load(child)
            elif node.tag == 'include' and node.get('name'):
                definitions[node.get('name')] = node

    load(skin / 'Includes.xml')
    home = ET.parse(skin / 'Home.xml').getroot()

    def substitute(value, params):
        return re.sub(r'\$PARAM\[([^]]+)\]', lambda m: params.get(m[1], m[0]), value)

    def expand(node, params, stack, config):
        # Children are independently expanded below. A shallow copy here
        # avoids cloning each included subtree at every level of recursion.
        node = copy.copy(node)
        node.attrib = {key: substitute(value, params) for key, value in node.attrib.items()}
        if node.text:
            node.text = substitute(node.text, params)
        if node.tag == 'include' and not node.get('file'):
            if node.get('condition') == '!$EXP[BobbiSpaceDefaultOrder]':
                return []  # Default expansion. Custom slot permutations run through the XML evaluator.
            condition = re.match(r'^(!?)Skin\.HasSetting\((\w+)\)$', (node.get('condition') or '').strip())
            if condition and (condition[1] == '!') == config.get(condition[2], False):
                return []
            name = node.get('content') or (node.text or '').strip()
            if name not in definitions or name in stack:
                raise ValueError('Unresolved/cyclic Home include: ' + name)
            definition = definitions[name]
            arguments = {p.get('name'): substitute(p.get('default', p.text or ''), params)
                         for p in definition.findall('param')}
            arguments.update({p.get('name'): substitute(p.get('value', p.text or ''), params)
                              for p in node.findall('param')})
            body = definition.find('definition')
            if body is None:
                body = definition
            return [result for child in body if child.tag != 'param'
                    for result in expand(child, arguments, stack + (name,), config)]
        children = [result for child in node for result in expand(child, params, stack, config)]
        node[:] = children
        return [node]

    settings = _include_settings(definitions, home)
    configs = ([selected] if selected is not None else
               [dict(zip(settings, bits)) for bits in product((False, True), repeat=len(settings))])
    generated_root = ET.fromstring(generated)
    optional = {
        node.find("param[@name='id']").get('value'): node.get('condition')
        for node in generated_root.find("include[@name='HomeRails']").iter('include')
        if node.get('condition') and node.get('content') != 'HomeRailRank'
    }
    expanded_default = None
    for config in configs:
        expanded = expand(home, {}, (), config)[0]
        ids = [node.get('id') for node in expanded.iter('control') if node.get('id')]
        if any(not value.isdecimal() for value in ids):
            raise ValueError('Unresolved Home control ID')
        duplicates = [value for value, count in Counter(ids).items() if count > 1]
        if duplicates:
            raise ValueError('Duplicate expanded Home control ID: ' + ', '.join(duplicates))
        for name in ('HomeContentFocus', 'HomeRailUp', 'HomeRailDown'):
            variable = generated_root.find(f"variable[@name='{name}']")
            for value in variable:
                if value.text in ids:
                    continue
                guard = optional.get(value.text, '')
                match = re.fullmatch(r'Skin\.HasSetting\((\w+)\)', guard)
                condition = value.get('condition', '')
                if f'$EXP[BobbiRailAvailable_{value.text}]' in condition:
                    condition = generated_root.find(f"expression[@name='BobbiRailAvailable_{value.text}']").text
                if not match or config.get(match[1]) or guard + ' + ' not in condition:
                    raise ValueError('Missing Home focus target: ' + name)
        if generated_root.find("variable[@name='HomeFocusedPosition']") is not None:
            required = {'9791', '9792', '9793', '9794', '9795', '9796', '9870', '9871', '9872'}
            if not config.get('BobbiNavTopBar'):
                required.add('9705')
            missing = required.difference(ids)
            if missing:
                raise ValueError('Missing Home controls: ' + ', '.join(sorted(missing)))
        if expanded_default is None:
            expanded_default = expanded
    return expanded_default


def render_python(spec, *, root=ROOT):
    """Compile pure constants-only Python projection from home_rails.json."""
    validated = validate(spec, root=root)
    lines = [
        '"""Generated by tools/generate_home_rails.py; edit ui/rails/home_rails.json."""',
        '',
        'HOME_RAIL_SPECS = (',
    ]
    for rail in validated['rails']:
        lines.append(
            f"    ({rail['key']!r}, {rail['control_id']}, {rail['title']!r}, {rail['layout']!r}),"
        )
    lines.extend([
        ')',
        'HOME_RAIL_I18N_SPECS = (',
    ])
    for rail in validated['rails']:
        title_en = rail.get('title_en', rail['title'])
        label_id = rail.get('label_id', 0)
        lines.append(
            f"    ({rail['key']!r}, {rail['title']!r}, {title_en!r}, {label_id}),"
        )
    lines.extend([')', 'HOME_RAIL_CONTENT = {'])
    for rail in validated['rails']:
        if not _pin(rail):
            lines.append(f"    {rail['key']!r}: {route_path(rail)!r},")
    lines.extend(['}', 'HOME_PIN_SLOTS = {'])
    for rail in validated['rails']:
        if _pin(rail):
            lines.append(f"    {rail['key']!r}: {_pin(rail)!r},")
    lines.extend([
        '}',
        'HOME_RAILS = tuple((key, title) for key, _, title, _ in HOME_RAIL_SPECS)',
        'HOME_RAIL_KEYS = tuple(key for key, _, _, _ in HOME_RAIL_SPECS)',
        'HOME_RAIL_TITLES = {key: title for key, _, title, _ in HOME_RAIL_SPECS}',
        'HOME_RAIL_TITLES_EN = {key: title_en for key, _, title_en, _ in HOME_RAIL_I18N_SPECS}',
        'HOME_RAIL_LABEL_IDS = {key: label_id for key, _, _, label_id in HOME_RAIL_I18N_SPECS}',
        'HOME_RAIL_CONTROL_IDS = {key: control_id for key, control_id, _, _ in HOME_RAIL_SPECS}',
        '',
        'HOME_SPACE_SPECS = (',
    ])
    for space in validated.get('spaces', ()):
        kind, target, _ = space_dispatch(space)
        lines.append(
            f"    ({space['key']!r}, {space['label_id']}, {space['title']!r}, {space['title_en']!r}, "
            f"{space['icon']!r}, {space['fixed']!r}, {space['default_visible']!r}, {kind!r}, {target!r}),"
        )
    lines.extend([
        ')',
        'HOME_SPACES = tuple((key, title) for key, _, title, _, _, _, _, _, _ in HOME_SPACE_SPECS)',
        'HOME_SPACE_KEYS = tuple(key for key, _, _, _, _, _, _, _, _ in HOME_SPACE_SPECS)',
        'HOME_OPTIONAL_SPACE_KEYS = tuple(key for key, _, _, _, _, fixed, _, _, _ in HOME_SPACE_SPECS if not fixed)',
        'HOME_DEFAULT_VISIBLE_SPACE_KEYS = frozenset(key for key, _, _, _, _, _, def_vis, _, _ in HOME_SPACE_SPECS if def_vis)',
        'HOME_SPACE_TITLES = {key: title for key, _, title, _, _, _, _, _, _ in HOME_SPACE_SPECS}',
        'HOME_SPACE_TITLES_EN = {key: title_en for key, _, _, title_en, _, _, _, _, _ in HOME_SPACE_SPECS}',
        'HOME_SPACE_LABEL_IDS = {key: label_id for key, label_id, _, _, _, _, _, _, _ in HOME_SPACE_SPECS}',
        '',
        '',
        'def rail_title(key: str, *, english: bool = False) -> str:',
        '    table = HOME_RAIL_TITLES_EN if english else HOME_RAIL_TITLES',
        '    return table.get(key) or HOME_RAIL_TITLES.get(key, key)',
        '',
        '',
        'def space_title(key: str, *, english: bool = False) -> str:',
        '    table = HOME_SPACE_TITLES_EN if english else HOME_SPACE_TITLES',
        '    return table.get(key) or HOME_SPACE_TITLES.get(key, key)',
        '',
    ])
    return '\n'.join(lines).encode('utf-8')


def full_outputs(root=ROOT):
    root = Path(root)
    spec = load_spec(root / SPEC, root=root)
    raw = render(spec, ET.parse(root / SKIN / 'Includes_Titles.xml').getroot(), root=root)
    hero = render_hero(spec, root=root)
    nav = render_nav(spec, root=root)
    py_raw = render_python(spec, root=root)
    expanded_home(root, raw, hero, nav)
    return raw, hero, nav, py_raw


def all_outputs(root=ROOT):
    raw, hero, _, py_raw = full_outputs(root)
    return raw, hero, py_raw


def outputs(root=ROOT):
    raw, hero, _, _ = full_outputs(root)
    return raw, hero


def expected(root=ROOT):
    return outputs(root)[0]


def check_generated(root=ROOT):
    root = Path(root)
    raw, hero, nav, py_raw = full_outputs(root)
    path = root / OUTPUT
    if not path.is_file() or path.read_bytes() != raw:
        raise ValueError('Home rail XML is stale; run tools/generate_home_rails.py explicitly')
    hero_path = root / HERO_OUTPUT
    if not hero_path.is_file() or hero_path.read_bytes() != hero:
        raise ValueError('Home hero XML is stale; run tools/generate_home_rails.py explicitly')
    nav_path = root / NAV_OUTPUT
    if not nav_path.is_file() or nav_path.read_bytes() != nav:
        raise ValueError('Home navigation XML is stale; run tools/generate_home_rails.py explicitly')
    py_path = root / META_OUTPUT
    if not py_path.is_file() or py_path.read_bytes() != py_raw:
        raise ValueError('Home rail Python metadata is stale; run tools/generate_home_rails.py explicitly')
    inputs = (SPEC, Path('tools/generate_home_rails.py'), SKIN / 'Includes_Titles.xml')
    return {
        'schema': 2,
        'inputs': {
            inp.as_posix(): hashlib.sha256((root / inp).read_bytes()).hexdigest()
            for inp in inputs
        },
        'output': OUTPUT.as_posix(),
        'sha256': hashlib.sha256(raw).hexdigest(),
        'hero_output': HERO_OUTPUT.as_posix(),
        'hero_sha256': hashlib.sha256(hero).hexdigest(),
        'nav_output': NAV_OUTPUT.as_posix(),
        'nav_sha256': hashlib.sha256(nav).hexdigest(),
        'python_output': META_OUTPUT.as_posix(),
        'python_sha256': hashlib.sha256(py_raw).hexdigest(),
    }


def _safe_target(root, rel_output):
    base = Path(root).resolve()
    cur = Path(root)
    for part in rel_output.parts[:-1]:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError('Unsafe generated output target')
    cur.mkdir(parents=True, exist_ok=True)
    target = cur / rel_output.parts[-1]
    if target.is_symlink() or not target.parent.resolve().is_relative_to(base):
        raise ValueError('Unsafe generated output target')
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='Read-only stale output and Home closure check')
    args = parser.parse_args()
    if args.check:
        print(json.dumps(check_generated(), ensure_ascii=False, sort_keys=True))
    else:
        raw, hero, nav, py_raw = full_outputs()
        for output, data in ((OUTPUT, raw), (HERO_OUTPUT, hero), (NAV_OUTPUT, nav), (META_OUTPUT, py_raw)):
            target = _safe_target(ROOT, output)
            target.write_bytes(data)
            print('Generated ' + output.as_posix())


if __name__ == '__main__':
    main()
