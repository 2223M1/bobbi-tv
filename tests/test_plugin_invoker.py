"""Run the stock plugin script repeatedly in one Kodi-like __main__ namespace."""
import atexit
import gc
import importlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import tracemalloc
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]
ADDONS = ROOT / 'addons'
PLUGIN = ADDONS / 'plugin.video.bobbi'
SCRIPT = PLUGIN / 'bobbi.py'


def ignore(*args, **kwargs):
    pass


class Item:
    def __init__(self, label='', **kwargs):
        self.label, self.props = label, {}

    def setProperty(self, name, value):
        self.props[name] = value

    def getProperty(self, name):
        return self.props.get(name, '')

    def getVideoInfoTag(self):
        return self

    def getLabel(self):
        return self.label

    def __getattr__(self, name):
        if name.startswith(('set', 'add')):
            return ignore
        raise AttributeError(name)


class Host:
    """Real dispatcher, modules, SQLite and files. Fake only Kodi callbacks."""

    def __init__(self, root):
        self.root, self.profile, self.locale = root, 'A', 'zh-CN'
        self.settings, self.home, self.played = {}, {}, []
        self.input, self.prompts, self.closed = '', [], []
        self.directory = {}
        self.modal, self.commands = ignore, []
        self.main = {'__name__': '__main__', '__file__': str(SCRIPT)}
        sys.path[:0] = [str(PLUGIN), *(str(p) for p in ADDONS.glob('script.module.bobbi.*/lib'))]

        class NativeWindow:
            pass

        def translate(path):
            if path.startswith('special://profile/'):
                profile, suffix = self.profile, path[len('special://profile/'):]
            elif path.startswith('special://masterprofile/'):
                profile, suffix = 'master', path[len('special://masterprofile/'):]
            else:
                assert not path.startswith('special://')
                return path
            # Kodi returns native strings. Rebuilding a Path on every call interns
            # its components and charges the repeated test for CPython table growth.
            return os.path.normpath(os.path.join(self.root, profile, suffix))

        def addon(name=PLUGIN.name):
            fields = dict(id=name, path=str(PLUGIN), profile=f'special://profile/addon_data/{name}',
                          name='Bobbi', version='fixture')
            return SimpleNamespace(getAddonInfo=lambda k: fields.get(k, ''),
                                   getSetting=lambda k: self.settings.get(k, ''),
                                   getLocalizedString=lambda k: f'{self.locale}/{k}')

        def window(handle):
            assert handle == 10000
            return SimpleNamespace(getProperty=lambda k: self.home.get(k, ''),
                                   setProperty=self.home.__setitem__, clearProperty=lambda k: self.home.pop(k, None))

        def keyboard(initial, heading):
            self.prompts.append(initial)
            return SimpleNamespace(doModal=lambda: self.modal(), getText=lambda: self.input,
                                   isConfirmed=lambda: bool(self.input))

        def monitor():
            self.callback()
            return SimpleNamespace(abortRequested=lambda: False)

        def progress():
            return SimpleNamespace(create=ignore, close=lambda: self.closed.append(self.profile))

        sys.modules.update(
            xbmc=SimpleNamespace(LOGDEBUG=0, LOGINFO=1, LOGWARNING=2, LOGERROR=3, log=ignore,
                getInfoLabel=lambda _: '', getCondVisibility=lambda _: False, getSkinDir=lambda: 'skin.bobbi.cinema',
                getLanguage=lambda *a: self.locale, getSupportedMedia=lambda _: '.mp4|.mkv',
                executebuiltin=self.commands.append, executeJSONRPC=lambda _: '{"result":{}}',
                Player=lambda: SimpleNamespace(play=lambda url, item: self.played.append((url, item.label)),
                                               isPlayingVideo=lambda: False),
                Monitor=monitor, Keyboard=keyboard),
            xbmcaddon=SimpleNamespace(Addon=addon),
            xbmcgui=SimpleNamespace(Window=window, ListItem=Item, WindowXMLDialog=NativeWindow,
                                    WindowXML=NativeWindow, WindowDialog=NativeWindow,
                                    Dialog=lambda: SimpleNamespace(ok=ignore), DialogProgress=progress),
            xbmcvfs=SimpleNamespace(translatePath=translate, File=object, listdir=lambda _: ([], []),
                                   delete=ignore, mkdirs=lambda p: Path(p).mkdir(parents=True, exist_ok=True)),
            xbmcplugin=SimpleNamespace(setContent=ignore, setProperty=lambda h, k, v: self.directory.update({k:v}), addDirectoryItem=ignore,
                                       setPluginCategory=lambda *_: self.callback(), setResolvedUrl=ignore,
                                       addDirectoryItems=self.add, endOfDirectory=self.end),
        )
        self.journal = Path(translate('special://masterprofile/addon_data/script.bobbi.start/installation.json'))

    def add(self, handle, rows, *args):
        assert handle == self.handle
        self.imports = set(sys.modules)
        self.rows.extend(rows)
        return True

    def end(self, handle, **options):
        assert handle == self.handle
        self.ended.append(options)
        return True

    def callback(self):
        fn, self.before = self.before, ignore
        fn()

    def invoke(self, query='', *, handle=1, before=ignore):
        self.directory.clear()
        self.handle, self.rows, self.ended, self.before = handle, [], [], before
        sys.argv = ['plugin://plugin.video.bobbi/', str(handle), '?' + query if query else '', 'resume:false']
        hooks = tuple(sys.meta_path)
        try:
            # Like CPythonInvoker, re-open the entry file, retaining __main__ and imports.
            exec(compile(SCRIPT.read_bytes(), str(SCRIPT), 'exec'), self.main)
        finally:
            assert tuple(sys.meta_path) == hooks
        return [item.label for _, item, _ in self.rows]

    def seed_wall(self):
        from lib.clients.tmdb.anime_fast_catalog import _am6b_streaming_cache_key
        from lib.db.cached import cache
        page = dict(results=[dict(id=i, title=f'{self.profile} Movie {i}', media_type='movie')
                             for i in range(1, 21)], total_pages=2)
        cache.set(_am6b_streaming_cache_key('catalog', 'movie', 1), page)
        cache.set(_am6b_streaming_cache_key('search', 'multi', 1, 'hello'), page)


WALL = 'action=am6b_streaming_catalog&section=movie&page=1'
SEARCH = 'action=am6b_streaming_search&section=multi&query=hello'
MENU = 'action=search_menu'


def pages(host):
    metadata = ElementTree.parse(PLUGIN / 'addon.xml')
    # The reuse harness deliberately goes beyond what our stock Kodi metadata
    # permits. Native Home can launch concurrent invocations before Python runs.
    assert metadata.findtext("extension[@point='xbmc.addon.metadata']/reuselanguageinvoker") == 'false'
    host.home['bobbitv.search.last.multi'] = 'legacy-other-profile'
    for handle, profile, locale in ((31, 'A', 'zh-CN'), (12, 'B', 'en-US'), (83, 'A', 'ja-JP')):
        host.profile, host.locale = profile, locale
        host.settings = {'jackgram_enabled': 'true' if handle == 12 else 'false'}
        rows = host.invoke(handle=handle)
        assert rows[0] == locale + '/90200' and rows[3] == locale + '/90006'
        assert [path for path, _, folder in host.rows[:4] if folder] == [
            'plugin://plugin.video.bobbi/?action=continue_watching_menu',
            'plugin://plugin.video.bobbi/?action=personal_catalog&wall=1',
            'plugin://plugin.video.bobbi.library/',
            'plugin://plugin.video.bobbi/?action=search_menu']
        assert (locale + '/90013' in rows) == (handle == 12)
        assert host.ended == [{'succeeded': True, 'cacheToDisc': False}]
        assert not host.imports.intersection({'requests', 'lib.api.nuvio', 'lib.api.simkl',
                                              'lib.db.cached', 'lib.domain.torrent'})
        labels = host.invoke(WALL, handle=handle, before=host.seed_wall if handle != 83 else ignore)
        assert len(labels) == 21 and labels[0] == profile + ' Movie 1'
        assert parse_qs(urlsplit(host.rows[-1][0]).query)['page'] == ['2']
        assert 'Bobbi.FirstCard' in host.directory
        assert 'Bobbi.Search.State' not in host.directory
        assert host.ended == [{'cacheToDisc': False}]
        assert host.invoke(SEARCH, handle=handle)[:20] == labels[:20]
        assert len(host.ended) == 1
        host.input = 'first' if handle == 31 else ''
        host.invoke('action=bobbi_search_prompt&section=multi', handle=-1)
        host.invoke('action=play_url&url=%2F' + profile + '.mkv&name=' + locale, handle=-1)
        assert host.played[-1] == ('/' + profile + '.mkv', locale)
    assert host.prompts == ['', '', 'first']
    assert host.home['bobbitv.search.last.multi'] == 'legacy-other-profile'
    host.commands.clear()
    host.modal = lambda: setattr(host, 'profile', 'B')
    host.input = 'do not send after switch'
    host.invoke('action=bobbi_search_prompt&section=multi', handle=-1)
    assert not host.commands
    host.input = ''
    host.invoke('action=bobbi_search_prompt&section=multi', handle=-1)
    assert host.prompts[-1] == ''


def accounts(host):
    host.home['trakt_token'] = 'legacy'
    requests = []

    def exercise(user, token, expected):
        from lib.api.trakt.base_cache import lists_cache_object, cache_object
        from lib.api.tmdbv3api.tmdb import TMDb
        from lib.utils.kodi.utils import get_property, set_property
        assert get_property('trakt_token') == expected
        set_property('trakt_token', token)
        assert get_property('trakt_token') == token
        assert not TMDb().has_session and TMDb().language == 'en-US'
        TMDb().session_id = token
        TMDb().language = host.locale
        assert TMDb().session_id == token and TMDb().language == host.locale
        assert os.environ.get('TMDB_SESSION_ID') is None and os.environ.get('TMDB_LANGUAGE') is None
        for fn in (lists_cache_object, cache_object):
            def provider(_params):
                requests.append(user)
                return [user]
            assert fn(provider, 'my-lists', {}, json=False) == [user]

    for user, token, expected in (('alice', 'one', None), ('bob', 'two', 'one'),
                                  ('alice', 'one', 'two'), ('alice', 'new', 'one')):
        host.settings = {'trakt_user': user}
        host.invoke(MENU, before=lambda: exercise(user, token, expected))
    assert requests == ['alice', 'alice', 'bob', 'bob', 'alice', 'alice']
    assert host.home['trakt_token'] == 'legacy'

    def late_response():
        from lib.api.trakt.base_cache import lists_cache_object
        from lib.utils.kodi.utils import set_property
        def switched(_params):
            set_property('trakt_token', 'different')
            return ['old']
        assert lists_cache_object(switched, 'delayed', {}) is None
        assert lists_cache_object(lambda _: ['fresh'], 'delayed', {}) == ['fresh']
    host.invoke(MENU, before=late_response)
    host.profile = 'B'
    host.invoke(MENU, before=lambda: exercise('alice', 'one', None))
    assert len(requests) == 8


def exits(host):
    handles = []
    before = tuple(sys.path)
    provider = host.root / 'temporary-provider'
    provider.mkdir()
    (provider / 'scraper.py').write_text('account = "A"')

    def dirty():
        from lib.db.cached import cache, RuntimeCache
        from lib.db.pickle_db import pickle_db
        from lib.utils.kodi.utils import progressDialog
        from lib.utils.general import ui_helpers
        assert RuntimeCache.get('old') is None and ui_helpers.dialog_update['count'] == -1
        RuntimeCache.set('old', 'profile-A')
        ui_helpers.dialog_update['count'] = 99
        progressDialog.create('test')
        handles.append(cache.db._conn)
        sys.path.insert(0, str(provider))
        import scraper
        assert scraper.account == 'A'
        pickle_db.set_item('jt:lib', 'pending', 'profile-A', commit=False)
        raise RuntimeError('catalog failed')

    try:
        host.invoke(MENU, before=dirty)
    except RuntimeError as exc:
        assert str(exc) == 'catalog failed'
    else:
        raise AssertionError('router exception was swallowed')
    assert host.closed == ['A'] and tuple(sys.path) == before
    assert 'scraper' not in sys.modules and str(provider) not in sys.path_importer_cache
    try:
        handles[0].execute('SELECT 1')
    except sqlite3.ProgrammingError:
        pass
    else:
        raise AssertionError('profile A connection survived')

    def check():
        from lib.db.cached import RuntimeCache
        from lib.db.pickle_db import pickle_db
        from lib.utils.general import ui_helpers
        assert RuntimeCache.get('old') is None and ui_helpers.dialog_update['count'] == -1
        assert pickle_db.get_item('jt:lib', 'pending') == ('profile-A' if host.profile == 'A' else None)
        if host.profile == 'A':
            assert pickle_db.commit()
    host.profile = 'B'
    host.invoke(MENU, before=check)
    host.profile = 'A'
    host.invoke(MENU, before=check)
    host.invoke(MENU, before=check)

    def abort():
        from lib.utils.kodi.utils import progressDialog
        progressDialog.create('test')
        raise SystemExit(7)
    try:
        host.invoke(MENU, before=abort)
    except SystemExit as exc:
        assert exc.code == 7
    else:
        raise AssertionError('Kodi exit was swallowed')
    assert host.closed == ['A', 'A']


def workers(host):
    release = threading.Event()
    receipts = []

    def late():
        from lib.db.cached import cache
        conn = cache.db._conn
        def finish():
            if release.wait(5):
                receipts.append(conn.execute('SELECT 1').fetchone())
        host.worker = threading.Thread(target=finish)
        host.worker.start()
        # A second entry in this same dictionary must not replace the live finder.
        try:
            exec(compile(SCRIPT.read_bytes(), str(SCRIPT), 'exec'), host.main)
        except RuntimeError:
            pass
        else:
            raise AssertionError('recursive plugin entry was allowed')

    try:
        host.invoke(MENU, before=late)
        assert host.worker.is_alive()
        try:
            host.invoke(MENU)
        except RuntimeError:
            pass
        else:
            raise AssertionError('live worker must not share another invocation')
    finally:
        release.set()
        host.worker.join(5)
    assert receipts == [(1,)]
    host.profile = 'B'
    assert host.invoke(MENU)
    assert not host.worker.is_alive()


def installation(host):
    root = host.root / 'deploy'
    lib = root / 'lib'
    lib.mkdir(parents=True)
    sys.path.insert(0, str(root))
    for name in ('__init__.py', 'boot_gate.py', 'router.py'):
        (lib / name).write_bytes((PLUGIN / 'lib' / name).read_bytes())
    nav = lib / 'nav'
    nav.mkdir()
    module = nav / 'playback_actions.py'
    host.journal.parent.mkdir(parents=True)

    def install(revision, phase):
        host.journal.write_text(json.dumps(dict(schema=1, sequence=revision, tx=str(revision)*32,
                                               phase=phase, items=[])), encoding='utf8')
        candidate = module.with_suffix('.new')
        candidate.write_text(f'import xbmc, routing\ndef play_url(params): xbmc.Player().play("{revision}", xbmc.Item(routing.label))\n')
        os.utime(candidate, (1000000000, 1000000000))
        os.replace(candidate, module)
        (root / 'routing.py').write_text(f'label = "v{revision}"')

    sys.modules['xbmc'].Item = Item
    install(1, 'complete')
    host.invoke('action=play_url')
    install(2, 'installing')
    try:
        host.invoke('action=play_url')
    except SystemExit:
        pass
    else:
        raise AssertionError('installation gate was bypassed')
    assert host.played == [('1', 'v1')]
    install(2, 'activation_pending')
    host.invoke('action=play_url')
    install(1, 'restored')
    host.invoke('action=play_url')
    # Legacy installations may replace source without a transaction transition.
    install(3, 'restored')
    host.journal.write_text(json.dumps(dict(schema=1, sequence=1, tx='1'*32, phase='restored', items=[])))
    host.invoke('action=play_url')
    assert host.played == [('1', 'v1'), ('2', 'v2'), ('1', 'v1'), ('3', 'v3')]


def pressure(host):
    # Stock CPython can read existing valid pyc even with -B. Compiled
    # modules must have fresh state on each invocation, across profiles.
    import py_compile
    probes = host.root / 'probes'
    probes.mkdir()
    names = [f'page_{i}' for i in range(110)]
    for name in names:
        path = probes / (name + '.py')
        path.write_text('rows = []\n')
        py_compile.compile(str(path), doraise=True,
                           invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH)

    compiled = []
    def observe(event, args):
        if event == 'compile' and str(args[1]).startswith(str(probes)):
            compiled.append(Path(args[1]).stem)
    sys.addaudithook(observe)
    loaders = tuple(sys.meta_path)
    def load():
        import lib
        assert tuple(sys.meta_path) == loaders
        lib.__path__.append(str(probes))
        for name in names:
            provider = importlib.import_module('lib.' + name)
            assert provider.rows == []
            provider.rows.append(host.profile)

    host.invoke(MENU, before=load)
    assert not compiled
    host.profile = 'B'
    host.invoke(MENU, before=load)
    assert not compiled
    (probes / 'page_0.py').write_text('rows = []\n# changed')
    host.invoke(MENU, before=load)
    assert compiled == ['page_0']


def search_imports(host):
    # Nested imports of picker classes used to keep the entire old module
    # alive through cached typing annotations, even after a full collection.
    import weakref
    classes = []
    def load():
        from lib.search import TorrentStream
        classes.append(weakref.ref(TorrentStream))
    for handle in range(6):
        host.invoke(MENU, handle=handle, before=load)
    gc.collect()
    assert len(classes) == 6 and all(ref() is None for ref in classes)


def repeated(host):
    tracemalloc.start()
    pages = ('', MENU, WALL, SEARCH, 'action=continue_watching_menu')
    def cycle(start, count):
        for n in range(start, start + count):
            host.profile = 'AB'[n % 2]
            query = pages[n % len(pages)]
            seed = host.seed_wall if n < 10 and query == WALL else ignore
            labels = host.invoke(query, handle=n + 1, before=seed)
            if query in (WALL, SEARCH):
                assert labels[0] == host.profile + ' Movie 1'
            assert len(host.ended) == 1
        gc.collect()
        return (set(sys.modules), set(sys.path_importer_cache), threading.active_count(),
                getattr(atexit, '_ncallbacks', lambda: 0)(), tracemalloc.get_traced_memory()[0])

    # Both profiles must have a cached wall before the first search.
    for profile in 'AB':
        host.profile = profile
        host.invoke(WALL, before=host.seed_wall)
    before = cycle(0, 10)
    after = cycle(10, 100)
    assert before[:-1] == after[:-1]
    assert after[-1] - before[-1] < 512 * 1024, (before[-1], after[-1])
    print(f'{after[2]} thread(s), {after[3]} exit callbacks, {after[-1] - before[-1]} bytes after 100 entries')


def public_boot(host):
    import time
    from lib.clients.tmdb import anime_fast_catalog as catalog
    from lib.db.cached import cache
    from lib.public_page import capture, invalidate
    xbmc = sys.modules['xbmc']
    xbmc.ISO_639_1 = 0
    host.home['Bobbi.Public.Visit'] = 'cold'
    host.before = ignore
    monitor = xbmc.Monitor()
    window = sys.modules['xbmcgui'].Window(10000)
    slot = 'Bobbi.Public.Wall.popular_movies'
    host.seed_wall()
    assert not catalog.prime_public_shelves(window, monitor)
    assert slot not in host.home  # A normal listing must still schedule missing metadata.
    for i in range(1, 21):
        v = dict(trailer_yt_id='abcdefgh123', poster_path='/a.jpg', vote_average=7.4, vote_count=30)
        cache.set('bobbi_frontend_v1:movie:'+str(i), dict(refresh_after=time.time()+900, data=v))
    xbmc.getCondVisibility = lambda q: 'BobbiHideRail_popular_movies' in q
    assert not catalog.prime_public_shelves(window, monitor)
    assert slot not in host.home
    xbmc.getCondVisibility = lambda q: False
    assert catalog.prime_public_shelves(window, monitor)
    assert slot in host.home and 'plugin://' not in host.home[slot]
    assert len(host.invoke(WALL)) == 21 and host.directory['Bobbi.PublicPage'] == 'warm'
    stale = capture(sys.argv)
    assert stale and stale.current()
    invalidate(window)
    assert not stale.current() and not stale.rows()
    cache.close()


def public_page(host):
    xbmc = sys.modules['xbmc']
    xbmc.ISO_639_1 = 0
    host.home['Bobbi.Public.Visit'] = 'visit-a'
    rail = WALL + '&rail=popular_movies&revision='
    first = host.invoke(rail, before=host.seed_wall)
    original = list(host.rows)
    assert len(first) == 20
    assert 'Bobbi.PublicPage' not in host.directory
    assert 'Bobbi.FirstCard' not in host.directory
    slot = 'Bobbi.Public.Wall.popular_movies'
    raw = host.home[slot]
    assert not any(s in raw for s in ('127.0.0.1', 'plugin://', 'special://', 'http://', str(host.root)))
    assert host.invoke(WALL) == first + ['下一页']
    assert host.directory['Bobbi.PublicPage'] == 'warm'
    visit = host.directory['Bobbi.FirstCard']
    assert not host.imports.intersection({'lib.clients.tmdb.anime_fast_catalog', 'lib.cinema.video_addons',
                                          'lib.cinema.companion_search'})
    assert host.rows[-1][0].endswith('catalog&section=movie&page=2')
    for (old, item, folder), (target, live, destination) in zip(original, host.rows):
        assert target == old and item is not live and folder == destination
        assert {k:v for k,v in live.props.items() if v} == {k:v for k,v in item.props.items() if v}
    assert host.invoke(WALL) == first + ['下一页']
    assert host.directory['Bobbi.FirstCard'] != visit
    assert host.invoke(rail) == first and 'Bobbi.FirstCard' not in host.directory

    assert not host.invoke(WALL+'&rail=popular_movies&revision=3')
    assert len(host.ended) == 1 and not host.ended[0]['succeeded']
    for query in (WALL+'&text=private', WALL+'&page=2', WALL+'&rail=popular_tv&revision=', SEARCH):
        from lib.public_page import capture
        assert capture(['plugin://plugin.video.bobbi/', '12', '?'+query]) is None
    for field, change in (('poster', 'http://127.0.0.1:10001/secret'),
                          ('id', '1&action=play_url'), ('kind', 'tv')):
        value = json.loads(raw)
        value[3][0][field] = change
        host.home[slot] = json.dumps(value)
        assert host.invoke(WALL)[0] == first[0]
        assert 'Bobbi.PublicPage' not in host.directory
    value = json.loads(raw)
    value[1] -= 181
    host.home[slot] = json.dumps(value)
    assert host.invoke(WALL)[0] == first[0]
    assert 'Bobbi.PublicPage' not in host.directory
    for key in ('Bobbi.Rail.Revision.popular_movies', 'Bobbi.Public.Visit'):
        host.home[key] = 'new'
        assert host.invoke(WALL)[0] == first[0]
        assert 'Bobbi.PublicPage' not in host.directory
    host.profile = 'B'
    assert host.invoke(WALL, before=host.seed_wall)[0] == 'B Movie 1'
    assert 'Bobbi.PublicPage' not in host.directory
    host.home['Bobbi.CancelRead'] = 'true'
    assert not host.invoke(WALL) and len(host.ended) == 1
    host.home['Bobbi.CancelRead'] = ''
    host.profile = 'A'
    assert host.invoke(WALL)[0] == 'A Movie 1'
    assert 'Bobbi.PublicPage' not in host.directory


def cancelled_public_miss(host):
    """The Monitor that sees AbortNotify owns the rest of this invocation."""
    xbmc, gui = sys.modules['xbmc'], sys.modules['xbmcgui']
    xbmc.ISO_639_1 = 0
    host.home['Bobbi.Public.Visit'] = 'same'
    window = gui.Window
    monitors = []

    def monitor():
        state = SimpleNamespace(stopped=False)
        monitors.append(state)
        return SimpleNamespace(abortRequested=lambda: state.stopped)

    def native_window(handle):
        panel = window(handle)
        read = panel.getProperty

        def get(key):
            if key.startswith(point):
                if change_profile:
                    host.profile = 'B'
                else:
                    monitors[0].stopped = True
            return read(key)

        panel.getProperty = get
        return panel

    gui.Window, xbmc.Monitor = native_window, monitor
    for point in ('Bobbi.Public.Wall.', 'Bobbi.Rail.Revision.'):
        for change_profile in (False, True):
            host.profile = 'A'
            monitors.clear()
            assert not host.invoke(WALL)
            assert len(monitors) == 1 and len(host.ended) == 1
            assert host.ended[0]['succeeded'] is False and 'Bobbi.FirstCard' not in host.directory


def first_source(host):
    gui = sys.modules['xbmcgui']
    picks = iter(['cancel', 'paste', 'switched', 'broken'])
    opened, prompts, errors = [], [], []
    class Window:
        def __init__(self, name, *_):
            assert name == 'source-picker.xml'
        def doModal(self):
            opened.append(set(sys.modules))
            key = next(picks)
            if key == 'cancel':
                return
            if key == 'broken':
                self.failed = True
                return
            self.result = ('quick', 'paste')
            if key == 'switched':
                host.profile = 'B'
    gui.WindowXMLDialog = Window
    gui.Dialog = lambda: SimpleNamespace(
        ok=lambda *args: errors.append(args),
        input=lambda title: prompts.append((host.profile,title)) or '',
        select=lambda *a, **kw: -1)
    for _ in range(3):
        host.invoke('action=bobbi_add_source', handle=-1)
    assert host.profile == 'B' and len(opened) == 3
    assert len(prompts) == 1 and prompts[0][0] == 'A' and 'Yatse' in prompts[0][1]
    assert len(errors) == 1 and not host.commands and not list(host.root.rglob('*.sqlite3'))
    # When the skin cannot display the picker, retain ordinary Kodi setup.
    host.invoke('action=bobbi_add_source', handle=-1)
    assert len(opened) == 4 and not host.commands
    for stack in opened:
        assert not stack.intersection({'bobbi_platform.library_ui', 'bobbi_platform.libraries',
                                       'bobbi_platform.server_ui', 'bobbi_platform.source_setup',
                                       'bobbi_platform.t4_ui', 'bobbi_platform.pan_accounts',
                                       'bobbi_platform.local_spider'})


def empty_timeline(host):
    """Read real registered sources without importing networking, players or transfer UI."""
    gui, api, plugin = (sys.modules[k] for k in ('xbmcgui','xbmc','xbmcplugin'))
    gui.getCurrentWindowId = lambda: 10025
    gui.getCurrentWindowDialogId = lambda: 9999
    query = 'action=continue_watching_menu'
    api.getInfoLabel = lambda key: 'plugin://plugin.video.bobbi/?' + query if key == 'Container.FolderPath' else ''
    reads, stacks = [], []
    api.getCondVisibility = lambda expr: reads.append(expr) or False
    def close(*args, **kwargs):
        stacks.append(set(sys.modules))
        return host.end(*args, **kwargs)
    plugin.endOfDirectory = close

    def seed():
        from bobbi_platform.libraries import Registry, Source
        root = host.root/'A/addon_data/script.module.bobbi.platform'
        root.mkdir(parents=True, exist_ok=True)
        (root/'runtime.json').write_text(json.dumps(dict(port=19234, token='a'*64)))
        with closing(Registry(root/'libraries.sqlite3')) as store:
            for char, kind in zip('abc', ('emby', 'jellyfin', 'plex')):
                store.save(Source(char*32, 'Lab ' + kind, 'media_server', 'http://127.0.0.1:19234',
                                  password='fixture', metadata=dict(schema=2 if kind=='plex' else 1,
                                  provider=kind,server_id='lab'+char,user_id='1')))

    from contextlib import closing
    assert host.invoke(query, before=seed) == ['zh-CN/91932 · zh-CN/90200']
    target, item, folder = host.rows[0]
    assert folder and item.props['IsPlayable'] == 'false'
    assert parse_qs(urlsplit(target).query) == dict(action=['emby_rail'], section=['resume'], rail=['emby_resume'])
    assert len(stacks) == 1 and 'Bobbi.Search.State' not in host.directory
    assert len([s for s in reads if 'Skin.HasSetting(' in s]) <= 10
    assert not stacks[0].intersection({'bobbi_platform.cloud115',
        'bobbi_platform.server_emby','bobbi_platform.emby_session','bobbi_platform.emby_ws_client',
        'bobbi_platform.emby_session_reporter','bobbi_platform.runtime','http.server','urllib.request'})
    assert sum('action=bobbi_refresh_resume' in command for command in host.commands) == 1


SCENARIOS = (pages, first_source, empty_timeline, public_boot, public_page, cancelled_public_miss,
             accounts, exits, workers, installation, pressure, search_imports, repeated)

if __name__ == '__main__':
    for name in ('TMDB_LANGUAGE', 'TMDB_API_KEY', 'TMDB_SESSION_ID'):
        os.environ.pop(name, None)
    def offline(event, args):
        if event in ('socket.connect', 'socket.getaddrinfo'):
            raise AssertionError('unexpected network call')
    sys.addaudithook(offline)
    case = next(case for case in SCENARIOS if case.__name__ == sys.argv[1])
    case(Host(Path(sys.argv[2])))
else:
    import pytest

    @pytest.mark.parametrize('case', SCENARIOS, ids=lambda case: case.__name__)
    def test_repeated_plugin_entry(case, tmp_path):
        result = subprocess.run([sys.executable, '-I', '-B', __file__, case.__name__, str(tmp_path)],
                                text=True, capture_output=True, timeout=45)
        assert result.returncode == 0, result.stderr
