"""Evaluate the product skin condition against the three runtime capability states."""
from pathlib import Path
import re
import xml.etree.ElementTree as ET

import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize('host,property_value,expected', [
    ('stock', '', False), ('native_not_enabled', '', False), ('native_configured', 'true', True)])
@pytest.mark.parametrize('password', [False, True])
def test_speech_button_runtime_capability_and_password(host, property_value, expected, password):
    root = ET.parse(ROOT / 'addons/skin.bobbi.cinema/1080p/DialogKeyboard.xml').getroot()
    candidates = [node for node in root.findall('.//include')
        if node.find("param[@name='id']") is not None and node.find("param[@name='id']").text == '315']
    assert len(candidates) == 1
    expression = candidates[0].findtext('visible')
    # Small interpreter for this skin's two Kodi predicates, not simulated ASR.
    expression = expression.replace('String.IsEqual(Window(10103).Property(BobbiVoice.Available),true)',
        str(property_value == 'true'))
    expression = expression.replace('Control.IsVisible(310)', str(password))
    assert re.fullmatch(r'[TrueFals!+ ]+', expression), 'unexpected skin condition grammar'
    expression = expression.replace('!', ' not ').replace('+', ' and ')
    assert bool(eval(expression.strip(), {'__builtins__': {}})) == (expected and not password)
