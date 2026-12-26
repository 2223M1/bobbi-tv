"""Stable presentation identities and a window-bound native-list adapter.

Kodi 21 GUIBaseContainer::UpdateListProvider reidentifies the CURRENT item by
path synchronously on the GUI thread. We deliberately do not schedule SetFocus:
directions/select/back issued during a fetch therefore win without a Python
input poller. DirectoryProvider cancels superseded jobs through JobManager.
Existing-window Python wrappers cannot intercept native window key presses.
"""
import hashlib
import json
import re
from urllib.parse import urlencode

from bobbi_core.ui_properties import RailProperties

_ACCOUNT_RAIL_ACTIONS = (
    'action=personal_catalog',
    'action=continue_watching_menu',
    'action=emby_rail',
)
_EMBY_RAIL_ACTION = 'action=emby_rail'
_PERSONAL_115_SCOPE_KEY = RailProperties.scope_key('115.personal')


def _derive_account_rails():
    """Derive account-scoped Home rails authoritatively from home_rails_meta."""
    from bobbi_platform.home_rails_meta import HOME_RAIL_CONTENT, HOME_RAIL_KEYS

    account_rails = tuple(
        key for key in HOME_RAIL_KEYS
        if any(marker in HOME_RAIL_CONTENT.get(key, '') for marker in _ACCOUNT_RAIL_ACTIONS)
    )
    emby_rails = tuple(
        key for key in account_rails
        if _EMBY_RAIL_ACTION in HOME_RAIL_CONTENT.get(key, '')
    )
    general_account_rails = tuple(key for key in account_rails if key not in emby_rails)
    return account_rails, general_account_rails, emby_rails


def opaque(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True,
                                    separators=(',', ':')).encode()).hexdigest()


def public_card(kind, identifier):
    kind = {'movies': 'movie', 'tvshow': 'tv'}.get(kind, kind)
    if kind not in ('movie', 'tv') or not str(identifier).isdecimal() or int(identifier) <= 0:
        raise ValueError('CARD_IDENTITY_INVALID')
    return 'tmdb:%s:%d' % (kind, int(identifier))


def public_target(kind, identifier):
    key = public_card(kind, identifier)
    _, kind, identifier = key.split(':')
    return 'plugin://plugin.video.bobbi/?' + urlencode(dict(action='am6b_open_streaming_item',
        mode='movies' if kind == 'movie' else 'tv', id=identifier, media_type=kind))


def resume_key(data):
    """Only a persisted exact binding may become a stable resume card.

    Old transport-only records retain their original path; never hash a title,
    temporary URL, current progress, or a guessed work identity into a key.
    """
    binding = data.get('file_identity')
    if data.get('prepared_resource_id'):
        binding = ['prepared', data['prepared_resource_id']]
    elif data.get('video_context'):
        try:
            from bobbi_core.video_context import checked_video
            context = checked_video(data['video_context'])
            binding = ['video', context['media_id'], context['release_key'], context['selected']]
        except (ValueError, TypeError, KeyError):
            return ''
    elif not isinstance(binding, str) or not binding or '://' in binding:
        return ''
    return 'resume:' + opaque([data.get('_account') or 'local-profile', binding])


def revision_property(key):
    if not re.fullmatch('[a-z][a-z0-9_]{0,47}', key):
        raise ValueError('RAIL_KEY_INVALID')
    return RailProperties.revision_key(key)


def bump(window, key):
    prop = revision_property(key)
    try:
        previous = int(window.getProperty(prop) or 0)
    except ValueError:
        previous = 0
    window.setProperty(prop, str(previous + 1))


class HomeRailLifecycle:
    """Runs on the existing owner tick, with account changes as push events.

    No focus polling, queue, network, worker, playback ownership or lazy service
    creation. Account callbacks immediately hide old cards; a later owner tick
    publishes only the new scope. Failed presentation cannot stop revocation.
    """
    def __init__(self, host, window, refresh=None):
        from bobbi_platform.pan_accounts import PROVIDERS, SERVER_PROVIDERS
        self.host, self.window = host, window
        self.refresh = refresh
        self.providers = tuple(key for key, _ in PROVIDERS + SERVER_PROVIDERS)
        (
            self._account_rails,
            self._general_account_rails,
            self._emby_rails,
        ) = _derive_account_rails()
        self.pans, self.unsubscribe, self.dirty = None, lambda: None, True
        self._revoked_providers = set()
        self.clear()
        waiting = window.getProperty(RailProperties.RESUME_BOOT)
        if waiting and getattr(host, 'root', None) is not None:
            from bobbi_platform.emby_directory_fence import profile_tag
            if waiting == profile_tag(host.root):
                window.setProperty(RailProperties.RESUME_BOOT, '')
                bump(window, 'continue_watching')
        self.legacy_unsubscribe = host.accounts.subscribe(self.changed)

    def _set_prop(self, key, value):
        changed = self.window.getProperty(key) != value
        self.window.setProperty(key, value)
        return changed

    def _bump_account_rails(self, changed_providers=None):
        if changed_providers is None:
            targets = self._account_rails
        else:
            targets = list(self._general_account_rails)
            from bobbi_core.server_ref import PROVIDERS
            if PROVIDERS.intersection(changed_providers):
                targets.extend(self._emby_rails)
        for rail_key in targets:
            bump(self.window, rail_key)
        # Consult settings only on an account event. Unbound pins have no
        # provider, scope work, or periodic tick of their own.
        from bobbi_platform.home_rails_meta import HOME_PIN_SLOTS
        try:
            from xbmc import getCondVisibility
        except ImportError:
            return
        for key, slot in HOME_PIN_SLOTS.items():
            if getCondVisibility(f'Skin.HasSetting({slot}) + !Skin.HasSetting(BobbiHideRail_{key}) + '
                                 f'[String.IsEqual(Skin.String({slot}Kind),wall) | String.IsEqual(Skin.String({slot}Kind),server)]'):
                bump(self.window, key)

    def clear(self, *, closing=False):
        changed_providers = set(self._revoked_providers)
        self._revoked_providers.clear()
        if self._set_prop(_PERSONAL_115_SCOPE_KEY, ''):
            changed_providers.add('115')
        for provider in self.providers:
            scope_changed = self._set_prop(RailProperties.scope_key(provider), '')
            acct_changed = self._set_prop(RailProperties.account_key(provider), '')
            if scope_changed or acct_changed:
                changed_providers.add(provider)
        # Kodi stops services while changing profiles. Looking up a skin
        # condition here can block on the very lock held by that operation.
        # Revoke the scopes, but never request fresh content on a closing UI.
        if changed_providers and not closing:
            self._bump_account_rails(changed_providers)

    def changed(self, previous, current):
        self.dirty = True
        provider = previous.get('provider', '115')
        self._revoked_providers.add(provider)
        if provider == '115':
            self.window.setProperty(_PERSONAL_115_SCOPE_KEY, '')
        self.window.setProperty(RailProperties.scope_key(provider), '')
        self.window.setProperty(RailProperties.account_key(provider), '')

    def tick(self):
        self._publish_scope()
        if self.refresh is not None:
            self.refresh()

    def _publish_scope(self):
        pans = self.host.pans
        if pans is not self.pans:
            self.unsubscribe()
            self.pans, self.dirty = pans, True
            self.unsubscribe = pans.accounts.subscribe(self.changed) if pans else lambda: None
        if not self.dirty:
            return
        # A callback during this pass leaves dirty=True for the next tick.
        self.dirty = False
        scope_key = None
        changed_providers = set(self._revoked_providers)
        self._revoked_providers.clear()
        for provider in self.providers:
            accounts = self.host.accounts if provider == '115' else pans.accounts if pans else None
            if not accounts:
                scope_changed = self._set_prop(RailProperties.scope_key(provider), '')
                acct_changed = self._set_prop(RailProperties.account_key(provider), '')
                if scope_changed or acct_changed:
                    changed_providers.add(provider)
                continue
            # Commit and publication use the same account lock. Never
            # relabel a captured old reply with a newer account epoch.
            account = accounts.snapshot() if provider == '115' else accounts.snapshot(provider)

            def publish():
                nonlocal scope_key
                if account['authenticated']:
                    if scope_key is None:
                        from lib.utils.views.personal_catalog import scope_key as _scope_key
                        scope_key = _scope_key
                    value = opaque(account) if provider == '115' else scope_key(account)
                    acct = opaque(account['account_id'])
                    personal_115 = scope_key(dict(account, provider='115')) if provider == '115' else None
                else:
                    value = ''
                    acct = ''
                    personal_115 = '' if provider == '115' else None
                updated = self._set_prop(RailProperties.scope_key(provider), value)
                updated = self._set_prop(RailProperties.account_key(provider), acct) or updated
                if provider == '115':
                    # Same original account owner, two explicit scope
                    # shapes. Preserve legacy share-card tokens unchanged.
                    updated = self._set_prop(_PERSONAL_115_SCOPE_KEY, personal_115) or updated
                if updated:
                    changed_providers.add(provider)

            if not account['authenticated']:
                # Clearing grants no authority and needs no live source CAS.
                # A concurrent login callback keeps dirty=True for the next
                # tick; a late clear can only hide, never publish old cards.
                publish()
                continue
            try:
                accounts.run_if_current(account, publish, authenticated=False)
            except (ValueError, RuntimeError):
                self.changed(account, account)
        if changed_providers:
            self._bump_account_rails(changed_providers)

    def close(self):
        self.unsubscribe()
        self.legacy_unsubscribe()
        self.clear(closing=True)
