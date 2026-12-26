"""Compile the maintained diagnostic tools and their literal remote scripts."""
import ast
from pathlib import Path
import pytest

TOOLS = ('ce_attended_player_action.py', 'ce_bt_test_preflight.py',
         'ce_entry_device.py', 'ce_handoff_observe.py', 'check_stock_kodi.py',
         'ce_transport_mode.py', 'ce_playback_log_probe.py', 'ce_preparation_status.py',
         'ce_preparation_diagnose.py', 'ce_preparation_readonly.py', 'ce_startup_logging.py',
         'ce_transport_readiness_probe.py', 'ce_115_direct_start.py', 'ce_115_direct_kodi.py',
         'ce_115_direct_remote.py', 'ce_115_direct_trial.py', 'ce_stock_player.py',
         'ce_stock_control.py', 'ce_torr_fault.py', 'ce_torr_fault_remote.py', 'ce_standard_real_remote.py',
         'ce_subtitle_layout.py', 'ce_lab/ce_runtime_probe.py', 'ce_playback_trial.py',
         'ce_trial_metrics.py', 'ce_trial_remote.py', 'ce_trial_campaign.py')


def test_tools_use_public_player_commands_and_keep_event_server_probe():
    tools = Path(__file__).parents[1] / 'tools'
    for path in tools.rglob('*.py'):
        text = path.read_text(encoding='utf-8-sig')
        for prefix in ('Player.' + 'Bobi', 'Player.On' + 'Bobi', 'System.' + 'Bobi'):
            assert prefix not in text, path
    assert '9777' in (tools / 'ce_incident_remote.py').read_text(encoding='utf-8')


@pytest.mark.parametrize('name', TOOLS)
def test_maintained_local_and_remote_scripts_compile_without_execution(name):
    path = Path(__file__).parents[1] / 'tools' / name
    source = path.read_text(encoding='utf-8')
    compile(source, str(path), 'exec')
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Constant):
            continue
        is_remote = any(isinstance(target, ast.Name) and target.id == 'REMOTE'
                        or isinstance(target, ast.Attribute) and target.attr == 'REMOTE'
                        for target in node.targets)
        if is_remote and isinstance(node.value.value, str):
            compile(node.value.value, name + ':REMOTE', 'exec')
