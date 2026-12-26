"""Interface-level tests for EmbyDirectoryFence, VisiblePageHandoff, and EmbyHomeRailFence.

Exercises cancellation fencing, Kodi profile checks, source-account revision
revalidation, single-shot visible-page recovery, and Home rail boot resilience
behind pure in-memory adapters without Kodi globals.
"""
from pathlib import Path
from types import SimpleNamespace

import pytest

from bobbi_core.library_contract import LibraryError, Source
from bobbi_platform.emby_directory_fence import (
    EmbyDirectoryFence,
    EmbyHomeRailFence,
    FOCUS_TICKET_PROPERTY,
    HOME_REGISTRY_TIMEOUT_SECONDS,
    VISIBLE_PAGE_HANDOFF,
    VisiblePageHandoff,
    directory_cancelled,
    profile_tag,
    resolve_emby_source,
)
from bobbi_platform.libraries import RegistryBusy
from bobbi_platform.pan_accounts import PanError

ROOT = Path(__file__).resolve().parents[1]


class FakeCard:
    def __init__(self, label):
        self.label = label
        self.properties = {}

    def setProperty(self, key, value):
        self.properties[key] = value


class FakeListing:
    """In-memory adapter satisfying the EmbyDirectoryFence / EmbyHomeRailFence listing port."""

    def __init__(self, *, has_handle=True):
        self.has_handle = has_handle
        self.aborted = False
        self.cancel_read = False
        self.handle_rejected = False
        self.focus = ''
        self.category = None
        self.content = None
        self.rows = []
        self.ended = []
        self.probes = 0
        self.on_set_content = None

    def is_aborted(self):
        return self.aborted

    def cancel_read_active(self):
        return self.cancel_read

    def dismissed(self):
        return self.aborted or self.cancel_read

    def make_cancel_probe(self, stopped, clock):
        if not self.has_handle:
            return stopped

        def probe():
            self.probes += 1
            return not self.handle_rejected

        return directory_cancelled(probe, stopped, clock=clock)

    def focus_ticket(self):
        return self.focus

    @staticmethod
    def set_item_property(card, key, value):
        card.setProperty(key, value)

    def set_category(self, category):
        self.category = category

    def set_content(self, content):
        self.content = content
        if self.on_set_content is not None:
            self.on_set_content()

    def submit_items(self, rows):
        if self.handle_rejected:
            return False
        self.rows.extend(rows)
        return True

    def end_directory(self, *, succeeded, cache_to_disc=False):
        self.ended.append(dict(succeeded=succeeded, cacheToDisc=cache_to_disc))


class FakeProfile:
    def __init__(self, root: Path):
        self._root = root
        self.current = True

    def root(self, addon=None):
        return self._root / addon if addon else self._root

    def is_current(self):
        return self.current


class FakeStore:
    def __init__(self, sources, *, binding='bind-1'):
        self._sources = {s.id: (s, rev) for s, rev in sources}
        self._binding = binding
        self.closed = False

    def server_selections(self):
        return self._binding

    def directory_rows(self, *, servers_only):
        assert servers_only
        return [(source, rev, index == 0) for index, (source, rev) in enumerate(self._sources.values())]

    def sources(self, *, kind=None):
        return [s for s, _ in self._sources.values() if kind is None or s.kind == kind]

    def source_snapshot(self, source_id):
        if source_id not in self._sources:
            raise LibraryError('SOURCE_NOT_FOUND')
        return self._sources[source_id]

    def source_session_snapshot(self, source_id, revision):
        src, rev = self.source_snapshot(source_id)
        return src, rev == revision

    def close(self):
        self.closed = True


def _source(letter='a', rev='rev-1'):
    return Source(
        letter * 32,
        f'Emby {letter.upper()}',
        'media_server',
        f'https://emby-{letter}.example.test',
        password=f'secret-token-{letter}',
        metadata=dict(schema=1, provider='emby', server_id='srv1', user_id=f'u-{letter}'),
    ), rev


def test_library_default_has_no_sys_modules_emby_dynamic_reach_in():
    src = (ROOT / 'addons/plugin.video.bobbi.library/default.py').read_text(encoding='utf-8')
    assert "sys.modules.get('bobbi_platform.emby_dynamic')" not in src
    assert 'VISIBLE_PAGE_HANDOFF' in src


def test_visible_page_handoff_hashes_token_and_enforces_single_shot_restore(tmp_path):
    handoff = VisiblePageHandoff()
    source, rev = _source('a')
    scope = handoff.page_scope(tmp_path, tmp_path / 'plugin', 'raw-runtime-secret', source, rev, 7)
    assert scope is not None
    assert 'raw-runtime-secret' not in repr(scope)

    card = FakeCard('Season 1')
    rows = [('plugin://plugin.video.bobbi.library/?action=emby_page&parent=folder:s1', card, True)]
    targets = handoff.assign_folder_tickets(rows, lambda c, k, v: c.setProperty(k, v))
    ticket = card.properties[FOCUS_TICKET_PROPERTY]
    assert targets[ticket] == {'action': 'emby_page', 'parent': 'folder:s1'}

    parent_req = {'action': 'emby_page', 'parent': 'folder:show'}
    handoff.remember(scope, parent_req, [('card',)], 1, targets, expires=130.0)
    previous = handoff.take()
    assert previous is not None and handoff.peek() is None

    # Arm restore only when Back occurs on matching focus/child request
    assert not handoff.arm_restore(previous, focus=ticket, request={'action': 'other'}, now=105.0)
    assert handoff.arm_restore(previous, focus=ticket, request=targets[ticket], now=105.0)
    assert handoff.peek() is previous
    assert previous.restore_until == 106.0

    armed = handoff.take()
    assert handoff.can_restore(armed, scope=scope, focus=ticket, request=parent_req, now=105.5)
    assert not handoff.can_restore(armed, scope=scope, focus=ticket, request=parent_req, now=106.5)
    assert not handoff.can_restore(armed, scope=scope, focus='wrong', request=parent_req, now=105.5)


def test_emby_directory_fence_browse_cancel_and_parent_recovery_in_memory(tmp_path):
    now = [100.0]
    handoff = VisiblePageHandoff()
    source, rev = _source('a')
    store = FakeStore([(source, rev)])
    profile = FakeProfile(tmp_path)
    invalidation = [7]
    confirmed = []
    token = ['a' * 64]

    def make_fence(listing):
        aborted = listing.make_cancel_probe(listing.is_aborted, lambda: now[0])
        return EmbyDirectoryFence(
            listing=listing,
            binding=profile,
            store=store,
            source=source,
            revision=rev,
            browsing=True,
            aborted=aborted,
            clock=lambda: now[0],
            runtime_token_reader=lambda: token[0],
            invalidation_reader=lambda sid, g: invalidation[0],
            invalidation_confirmer=lambda sid, g, r: confirmed.append((sid, g, r)),
            handoff=handoff,
        )

    # 1. Parent browse publishes rows, assigns tickets, remembers page, confirms revision
    parent_req = {'action': 'emby_page', 'source': source.id, 'revision': rev, 'parent': 'folder:show'}
    listing1 = FakeListing()
    fence1 = make_fence(listing1)
    assert fence1.prepare_browse_scope(handoff.take(), 'folder:show', rev)
    assert fence1.evaluate_restore_after_identity(None, parent_req)
    assert not fence1.restoring
    child_card = FakeCard('Season 1')
    child_url = f'plugin://plugin.video.bobbi.library/?action=emby_page&source={source.id}&revision={rev}&parent=folder:s1'
    rows = [(child_url, child_card, True)]
    targets = fence1.assign_tickets(rows)
    assert fence1.publish_browse(
        rows, category='Emby A · Emby', content='seasons', targets=targets,
        request=parent_req, cards=[('s1-card',)], total=1, previous=None,
    )
    assert not fence1.finish_browse(succeeded=True, previous=None, request=parent_req)
    assert listing1.ended == [dict(succeeded=True, cacheToDisc=False)]
    assert confirmed == [(source.id, rev, 7)]
    ticket = child_card.properties[FOCUS_TICKET_PROPERTY]

    # 2. Child open is cancelled via Bobbi.CancelRead -> arms parent restore, skips ack
    child_req = targets[ticket]
    listing2 = FakeListing()
    listing2.focus = ticket
    previous = handoff.take()
    fence2 = make_fence(listing2)
    assert fence2.prepare_browse_scope(previous, 'folder:s1', rev)
    listing2.cancel_read = True
    assert fence2.finish_browse(succeeded=False, previous=previous, request=child_req) is True
    assert listing2.ended == [dict(succeeded=False, cacheToDisc=False)]
    assert len(confirmed) == 1
    assert handoff.peek() is previous

    # 3. Parent reopens within 1s window -> restores without server fetch, skips duplicate ack
    now[0] += 0.2
    listing3 = FakeListing()
    listing3.focus = ticket
    armed = handoff.take()
    fence3 = make_fence(listing3)
    assert fence3.prepare_browse_scope(armed, 'folder:show', rev)
    assert fence3.evaluate_restore_after_identity(armed, parent_req)
    assert fence3.restoring is True
    assert fence3.publish_browse(
        rows, category='Emby A · Emby', content='seasons', targets=fence3.assign_tickets(rows),
        request=parent_req, cards=armed.cards, total=armed.total, previous=armed,
    )
    assert not fence3.finish_browse(succeeded=True, previous=armed, request=parent_req)
    assert listing3.ended == [dict(succeeded=True, cacheToDisc=False)]
    assert len(confirmed) == 1  # Restore never re-acks an already confirmed revision

    # 4. Profile switch immediately revokes require_current()
    profile.current = False
    with pytest.raises(PanError, match='PAN_ACCOUNT_CHANGED'):
        fence3.require_current()


def test_resolve_emby_source_validates_profile_tag_and_revision(tmp_path):
    source, rev = _source('a')
    store = FakeStore([(source, rev)])
    tag = profile_tag(tmp_path)
    resolved_src, resolved_rev, cleaned = resolve_emby_source(
        store, 'emby_page', {'action': 'emby_page', 'source': source.id, 'revision': rev, 'profile': tag}, tag
    )
    assert resolved_src == source and resolved_rev == rev and 'profile' not in cleaned
    with pytest.raises(PanError, match='PAN_ACCOUNT_CHANGED'):
        resolve_emby_source(store, 'emby_page', {'action': 'emby_page', 'source': source.id, 'revision': rev, 'profile': 'wrong'}, tag)
    with pytest.raises(PanError, match='PAN_ROUTE_REJECTED'):
        resolve_emby_source(store, 'browse', {'action': 'browse', 'source': source.id, 'extra': '1'}, tag)


def test_home_rail_fence_boot_lock_and_runtime_rotation_fixes(tmp_path):
    assert HOME_REGISTRY_TIMEOUT_SECONDS == 0.3

    # 1. Boot SQLite lock contention (RegistryBusy / STORAGE_UNAVAILABLE) -> empty succeeded=True, zero GetDirectory error
    listing_locked = FakeListing()
    observed = []
    fence_locked = EmbyHomeRailFence(
        listing=listing_locked,
        binding_factory=lambda: FakeProfile(tmp_path),
        registry_opener=lambda root: (_ for _ in ()).throw(RegistryBusy('STORAGE_UNAVAILABLE')),
        cache_factory=lambda *a: None,
        origin_fetcher=lambda *a, **kw: pytest.fail('no network on locked registry'),
        card_renderer=lambda *a, **kw: None,
        content_type_fn=lambda _: 'videos',
        observer=lambda *a: observed.append(a),
    )
    assert fence_locked.execute({'section': 'recent', 'rail': 'emby_recent', 'revision': '1'}) == 'unavailable'
    assert listing_locked.ended == [dict(succeeded=True, cacheToDisc=False)]
    assert listing_locked.rows == []

    # 2. Live fetch succeeds even if host runtime.json rotates mid-fetch at Kodi boot
    # (cache write is still skipped when cache.current() is False), while genuine
    # revision supersession still exits with succeeded=False.
    source, rev = _source('a')
    store = FakeStore([(source, rev)])
    runtime_rotated = [False]
    revision_prop = ['1']
    cache_writes = []

    class BootCache:
        def __init__(self, revision):
            self.revision = revision
            self.ticket = b'ticket'

        def matches_revision(self):
            return revision_prop[0] == self.revision

        def current(self, now):
            return self.matches_revision() and not runtime_rotated[0]

        def read(self, now):
            return None  # Live fetch miss

        def write(self, created, partial, pages, store_arg, stopped):
            if self.current(created):
                cache_writes.append(pages)

    listing_live = FakeListing()

    def fetch_live(*args, **kwargs):
        # Host starts up mid-fetch and rotates runtime.json token
        runtime_rotated[0] = True
        return [{'Id': '1', 'Name': 'Boot Movie', 'Type': 'Movie'}]

    fence_live = EmbyHomeRailFence(
        listing=listing_live,
        binding_factory=lambda: FakeProfile(tmp_path),
        registry_opener=lambda root: (store, False, False),
        cache_factory=lambda binding, rail, r, b, s: BootCache(r),
        origin_fetcher=fetch_live,
        card_renderer=lambda root, st, rec, src, r, tag, **kw: (('url', FakeCard(rec['Name']), False), 'movie'),
        content_type_fn=lambda _: 'movies',
    )
    assert fence_live.execute({'section': 'recent', 'rail': 'emby_recent', 'revision': '1'}) == 'ok'
    assert listing_live.ended == [dict(succeeded=True, cacheToDisc=False)]
    assert len(listing_live.rows) == 1
    assert cache_writes == []  # Skipped writing under rotated runtime key

    # 3. Genuine revision supersession still exits with succeeded=False (cancel-preservation contract)
    runtime_rotated[0] = False
    revision_prop[0] = '2'
    listing_stale = FakeListing()
    fence_stale = EmbyHomeRailFence(
        listing=listing_stale,
        binding_factory=lambda: FakeProfile(tmp_path),
        registry_opener=lambda root: (store, False, False),
        cache_factory=lambda binding, rail, r, b, s: BootCache(r),
        origin_fetcher=lambda *a, **kw: pytest.fail('stale revision must not fetch'),
        card_renderer=lambda *a, **kw: None,
        content_type_fn=lambda _: 'videos',
    )
    assert fence_stale.execute({'section': 'recent', 'rail': 'emby_recent', 'revision': '1'}) == 'changed'
    assert listing_stale.ended == [dict(succeeded=False, cacheToDisc=False)]
