import pytest
from bobbi_platform.home_layout_presets import choose_layout
from bobbi_platform.home_preferences import read_home_rail_prefs, read_home_space_prefs


class Dialog:
    def __init__(self, pick, confirm=lambda: True):
        self.pick, self.confirm = pick, confirm
        self.prompts, self.messages = [], []

    def select(self, title, labels, *, preselect):
        self.prompts.append((labels, preselect))
        return self.pick

    def yesno(self, title, body):
        return self.confirm()

    def ok(self, title, text):
        self.messages.append(text)


def access_for(settings, before_write=lambda *_: None):
    def write(key, value):
        before_write(key, value)
        if value:
            settings[key] = value
        else:
            settings.pop(key, None)
    return (lambda k: bool(settings.get(k)), lambda k: settings.get(k, ''),
            write, write, lambda k: write(k, None))


def test_new_profile_can_apply_then_reopen_from_effective_settings():
    settings = {'BobbiReduceMotion': True, 'BobbiSection': 'custom', 'foreign': 'kept'}
    access = access_for(settings)
    first = Dialog(1)
    assert choose_layout(first, access, lambda: True)
    assert first.prompts == [(['标准', '资料库优先', '动漫优先'], 0)]
    rows, hidden = read_home_rail_prefs(*access[:2])
    spaces, visible = read_home_space_prefs(*access[:2])
    assert rows[:2] == ['continue_watching','personal_library'] and not hidden
    assert spaces[:3] == ['home','personal_catalog','media_servers']
    assert {'personal_catalog', 'media_servers', 'settings'} <= visible
    second = Dialog(1, lambda: pytest.fail('same effective layout should not prompt'))
    assert not choose_layout(second, access_for(settings, lambda *_: pytest.fail('unexpected write')), lambda: True, english=True)
    assert second.prompts == [(['Standard', 'Library first', 'Anime first'], 1)]
    assert choose_layout(Dialog(0), access, lambda: True)
    assert settings == {'BobbiReduceMotion': True, 'BobbiSection': 'custom', 'foreign': 'kept'}


def test_manual_layout_back_preserves_edits_and_selection_survives_background_changes():
    prefs = {'BobbiHideRail_popular_tv': True}
    dialog = Dialog(-1)
    access = access_for(prefs)
    assert not choose_layout(dialog, access, lambda: True)
    assert dialog.prompts[0][0][0] == '自定义'
    assert prefs == {'BobbiHideRail_popular_tv': True}

    def select(title, labels, **kw):
        prefs['BobbiHideSpace_mine'] = True
        return labels.index('动漫优先')

    dialog.select = select
    assert choose_layout(dialog, access, lambda: True)
    assert read_home_rail_prefs(*access[:2])[0][0] == 'current_anime'
    assert not dialog.messages


def test_partial_write_error_restores_old_profile_settings():
    data = {'other': 'unchanged'}
    def fail(key, value):
        if key == 'BobbiRailSlot4' and value:
            raise RuntimeError('store busy')
    with pytest.raises(RuntimeError):
        choose_layout(Dialog(2), access_for(data, fail), lambda: True)
    assert data == {'other': 'unchanged'}
