"""Apply a starter layout through the same profile settings as the individual editors."""
from .home_preferences import (
    _kodi_skin_accessors, _resume_choice, apply_home_rail_prefs, apply_home_space_prefs,
    read_home_rail_prefs, read_home_space_prefs,
)
from .home_rails_meta import HOME_RAIL_KEYS, HOME_SPACE_KEYS, HOME_DEFAULT_VISIBLE_SPACE_KEYS
from .paths import ProfileBinding


def _front(first, keys):
    return [*first, *(key for key in keys if key not in first)]


def _layouts(english):
    def entry(zh, en, hint_zh, hint_en, rails=(), spaces=('home',), extra=()):
        # Keep catalogue rows as fallbacks for users without a populated library.
        return ((en if english else zh), (hint_en if english else hint_zh),
                (_front(rails, HOME_RAIL_KEYS), set(), _front(spaces, HOME_SPACE_KEYS),
                 HOME_DEFAULT_VISIBLE_SPACE_KEYS.union(extra)))
    return [
        entry('标准', 'Standard', '沿用默认栏目和导航顺序。', 'Use the default row and navigation order.'),
        entry('片库优先', 'Library first', '继续观看和资料库排在前面；导航增加影视海报库和媒体服务器。',
              'Start with Continue Watching and Library. Add Poster Catalog and Media Servers to navigation.',
              ('continue_watching','personal_library','emby_recent'),
              ('home','personal_catalog','media_servers','mine'), ('personal_catalog','media_servers')),
        entry('动漫优先', 'Anime first', '当季新番和动漫电影排在前面；动漫移到主页旁。',
              'Start with Seasonal Anime and Anime Movies. Move Anime next to Home.',
              ('current_anime','anime_movies','continue_watching'), ('home','anime')),
    ]


def _effective(access):
    return (*read_home_rail_prefs(*access[:2]), *read_home_space_prefs(*access[:2]))


def _apply(expected, target, access, current):
    """Only write differences; do not let old confirmations change a different layout/profile."""
    get_bool, get_string, set_bool, set_string, reset = access
    if not current() or _effective(access) != expected:
        return False
    wanted = {}
    def clear(key):
        wanted[key] = '' if key.startswith(('BobbiRailSlot', 'BobbiSpaceSlot')) else False
    writers = (wanted.__setitem__, wanted.__setitem__, clear)
    apply_home_rail_prefs(*target[:2], *writers, resume=_resume_choice(get_bool))
    apply_home_space_prefs(*target[2:], *writers)
    def read(key, value):
        return (get_string if isinstance(value, str) else get_bool)(key)
    def write(key, value):
        if not value:
            reset(key)
        elif isinstance(value, str):
            set_string(key, value)
        else:
            set_bool(key, True)

    edits = []
    success = False
    try:
        for key, new in wanted.items():
            if not current():
                return False
            old = read(key, new)
            if old != new:
                # Slot values are Kodi builtin arguments. Malformed pre-existing
                # slots already fall back to the default in the home editor.
                if isinstance(old, str) and old not in (HOME_RAIL_KEYS if key.startswith('BobbiRailSlot') else HOME_SPACE_KEYS):
                    old = ''
                if not current():
                    return False
                edits.append((key, old, new))
                write(key, new)
        success = current() and _effective(access) == target and current()
        return success
    finally:
        if not success:
            # Do not undo another editor's change or write into the next profile.
            for key, old, new in reversed(edits):
                if not current():
                    break
                if read(key, new) == new and current():
                    write(key, old)


def choose_layout(dialog, access, current, *, english=False):
    if not current():
        return False
    before = _effective(access)
    options = _layouts(english)
    selected = next((i for i, (_, _, state) in enumerate(options) if state == before), None)
    if selected is None:
        options.insert(0, ('Keep my custom layout' if english else '保留当前自定义布局', '', before))
        selected = 0
    title = 'Home layout' if english else '主页布局'
    pick = dialog.select(title, [name for name, _, _ in options], preselect=selected)
    if not 0 <= pick < len(options) or pick == selected or not current():
        return False
    name, detail, target = options[pick]
    question = ('Apply “%s”?' if english else '应用「%s」？') % name
    notice = ('This resets built-in row and navigation visibility. Your custom sections are kept.' if english else
              '将重设内置栏目和导航的显隐，自建分区保留。')
    if not dialog.yesno(question, detail + '\n' + notice) or not current():
        return False
    changed = _apply(before, target, access, current)
    if not changed and current():
        dialog.ok(title, 'Layout changed. Reopen to check it.' if english else '布局未应用，请重新打开核对当前布局。')
    return changed


def show_home_layout(dialog):
    import xbmc
    from .power_menu import is_english_ui
    binding = ProfileBinding()
    return choose_layout(dialog, _kodi_skin_accessors(),
                         lambda: binding.is_current() and xbmc.getSkinDir() == 'skin.bobbi.cinema',
                         english=is_english_ui(xbmc.getInfoLabel))
