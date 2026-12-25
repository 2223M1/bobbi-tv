"""Verify lib.navigation decomposition preserves all router targets and facade exports."""
import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "addons/plugin.video.bobbi"


def _defined_or_imported_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                names.add(alias.asname or alias.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
    return names


def test_every_router_navigation_action_is_exported_by_navigation_and_owned_in_nav():
    router_src = (PLUGIN / "lib/router.py").read_text(encoding="utf-8")
    tree = ast.parse(router_src)
    router_nav_targets: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_spec":
            if len(node.args) >= 3 and isinstance(node.args[2], ast.Constant) and node.args[2].value == "lib.navigation":
                targets_node = node.args[1]
                if isinstance(targets_node, ast.Tuple):
                    for elt in targets_node.elts:
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                            router_nav_targets.add(elt.value)
                elif isinstance(targets_node, ast.Dict):
                    for val in targets_node.values:
                        if isinstance(val, ast.Constant) and isinstance(val.value, str):
                            router_nav_targets.add(val.value)

    assert len(router_nav_targets) >= 90
    nav_exports = _defined_or_imported_names(PLUGIN / "lib/navigation.py")
    missing = router_nav_targets - nav_exports
    assert not missing, f"lib/navigation.py missing router targets: {sorted(missing)}"


def test_navigation_domain_submodules_exist_and_stay_modular():
    nav_dir = PLUGIN / "lib/nav"
    expected_modules = (
        "catalog_menus.py",
        "playback_actions.py",
        "trackers_nuvio.py",
        "settings_maintenance.py",
        "debrid.py",
        "library_history.py",
    )
    for name in expected_modules:
        path = nav_dir / name
        assert path.is_file(), name
        ast.parse(path.read_text(encoding="utf-8"))

    nav_lines = len((PLUGIN / "lib/navigation.py").read_text(encoding="utf-8").splitlines())
    assert nav_lines < 500, f"navigation.py facade should stay concise, got {nav_lines}L"
