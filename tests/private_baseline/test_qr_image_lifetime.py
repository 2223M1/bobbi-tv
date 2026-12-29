from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from lib.gui.qr_progress_dialog import QRProgressDialog
from lib.utils.debrid import qrcode_utils


@pytest.mark.parametrize("finish", ["close", "callback", "back", "cancel"])
def test_dialog_releases_only_its_current_image(monkeypatch, tmp_path, finish):
    monkeypatch.setattr(qrcode_utils, "ADDON_PROFILE_PATH", str(tmp_path))
    window = QRProgressDialog("qr_dialog.xml", "/fixture")
    control = MagicMock()
    monkeypatch.setattr(window, "getControl", lambda _: control)
    url = "https://example.invalid/authorize"
    first = qrcode_utils.make_qrcode(url)
    window.setup("Sign in", first, url, custom_message="Scan")
    window.onInit()
    control.setImage.assert_called_once_with(str(first), False)
    second = qrcode_utils.make_qrcode(url)
    assert Path(first).name != Path(second).name
    assert Path(first).exists() and Path(second).exists()
    window.setup("Retry", second, url, custom_message="Scan")
    assert not Path(first).exists()
    assert Path(second).read_bytes()[24:26] == b"\x08\x02"
    if finish == "close":
        window.close()
    elif finish == "callback":
        window.close_dialog()
    elif finish == "back":
        window.onAction(SimpleNamespace(getId=lambda: 92))
    else:
        window.onClick(12003)
    assert not list(tmp_path.iterdir())
    window.close_dialog()
    external = tmp_path / "drop-fixture.png"
    external.write_bytes(b"sentinel")
    window.setup("Phone", str(external), url, custom_message="Scan")
    window.close_dialog()
    assert external.read_bytes() == b"sentinel"


def test_render_failure_does_not_leave_a_partial_image(monkeypatch, tmp_path):
    def fail(url, image, **kwargs):
        Path(image).write_bytes(b"partial")
        raise OSError("synthetic")

    monkeypatch.setattr(qrcode_utils, "ADDON_PROFILE_PATH", str(tmp_path))
    monkeypatch.setattr(qrcode_utils, "write_png", fail)
    assert qrcode_utils.make_qrcode("https://example.invalid") is None
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("name", ["realdebrid", "alldebrid", "torbox", "debrider"])
def test_expiry_closes_the_dialog_even_when_there_was_no_poll(monkeypatch, tmp_path, name):
    from lib.services.debrid import auth

    monkeypatch.setattr(qrcode_utils, "ADDON_PROFILE_PATH", str(tmp_path))
    monkeypatch.setattr(auth, "copy2clip", lambda _: None)
    monkeypatch.setattr(auth, "translation", lambda key: "%s" if key == 90604 else str(key))
    window = QRProgressDialog("qr_dialog.xml", "/fixture")
    monkeypatch.setattr(auth, "QRProgressDialog", lambda *args: window)
    monkeypatch.setattr(window, "show_dialog", lambda: None)
    url = "https://example.invalid"
    code = dict(user_code="1", device_code="2", code="3", pin="4", check="5", expires_in=0,
                interval=1, user_url=url, direct_verification_url=url, verification_url=url)
    reply = dict(code, data=code, success=True)
    client = SimpleNamespace(get_device_code=lambda: reply, get_ping=lambda: reply,
                             token="", headers={}, initialize_headers=lambda: None)
    getattr(auth, "run_" + name + "_auth")(client)
    assert window.qr_image_path == ""
    assert not list(tmp_path.iterdir())
