"""Migration planning and rollback without invoking generators or compilers."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from rpp_plugin_registrator import migration, registry_config as rp
from rpp_plugin_registrator.library_manager import LibraryManager


@pytest.fixture
def registry(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "libraries").mkdir(parents=True)
    (home / rp.INITIALIZED_MARKER_FILENAME).write_text("{}", encoding="utf-8")
    monkeypatch.setattr(rp, "RPP_HOME", home)
    monkeypatch.setattr(rp, "load_and_set_config", Mock())
    native = tmp_path / "native" / "rpp_common"
    native.mkdir(parents=True)
    (native / "anot.capnp").write_text("# Native schema\n", encoding="utf-8")
    monkeypatch.setattr(migration.types, "_bundled_plugin_type_sources",
                        lambda: {"rpp_common": [native / "anot.capnp"]})
    manager = LibraryManager(rpp_home=home, skip_layout_check=True)
    yield manager
    rp.reset_module()


def add_library(manager, name, dependencies=()):
    library = manager.get_or_create_plugin_library(name)
    package = Path(library.path) / "package.json"
    data = json.loads(package.read_text(encoding="utf-8"))
    data["Dependencies"] = list(dependencies)
    package.write_text(json.dumps(data), encoding="utf-8")
    return library


def snapshot(root):
    result = {}
    for path in root.rglob("*"):
        if path.is_symlink():
            result[str(path.relative_to(root))] = ("link", str(path.readlink()))
        elif path.is_file():
            result[str(path.relative_to(root))] = ("file", path.read_bytes())
    return result


def test_plan_orders_dependencies_and_includes_current_libraries(registry):
    add_library(registry, "AConsumer", ["ZDependency"])
    dependency = add_library(registry, "ZDependency", ["rpp_common"])
    registry._record_completed_library_registration_version(dependency.path)
    before = snapshot(rp.RPP_HOME)

    plan = migration.plan_registry_migration(registry)

    assert plan.libraries == ("rpp_common", "ZDependency", "AConsumer")
    assert snapshot(rp.RPP_HOME) == before


@pytest.mark.parametrize("dependencies, message", [
    (["Missing"], "Missing dependency"),
    (["Consumer"], "dependency cycle"),
])
def test_invalid_graph_is_rejected_before_backup(registry, dependencies, message):
    add_library(registry, "Consumer", ["Dependency"])
    add_library(registry, "Dependency", dependencies)
    before = snapshot(rp.RPP_HOME)

    with pytest.raises(ValueError, match=message):
        migration.migrate_registry(registry)

    assert snapshot(rp.RPP_HOME) == before
    assert not list(rp.RPP_HOME.parent.glob("home-before-migration-*"))


@pytest.mark.parametrize("failure", [RuntimeError("generator failed"), KeyboardInterrupt()])
@pytest.mark.parametrize("restore_on_error", [True, False])
def test_failure_honors_restore_option_and_retains_backup(
        registry, monkeypatch, failure, restore_on_error):
    add_library(registry, "Consumer", ["rpp_common"])
    interfaces = rp.RPP_HOME / "interfaces"
    interfaces.mkdir()
    (interfaces / "original.py").write_text("original", encoding="utf-8")
    (interfaces / "self").symlink_to(interfaces, target_is_directory=True)
    before = snapshot(rp.RPP_HOME)

    def generate(*args, **kwargs):
        (interfaces / "original.py").write_text("changed", encoding="utf-8")
        (interfaces / "partial.py").write_text("partial", encoding="utf-8")

    monkeypatch.setattr(registry, "register_plugin_type_from_source", generate)
    monkeypatch.setattr(registry, "refresh_plugin_library", Mock(side_effect=failure))

    restore = Mock(wraps=migration._restore_registry)
    monkeypatch.setattr(migration, "_restore_registry", restore)
    with pytest.raises(type(failure)) as caught:
        migration.migrate_registry(
            registry, progress=lambda _: None, restore_on_error=restore_on_error)

    assert caught.value is failure
    if restore_on_error:
        restore.assert_called_once()
        assert snapshot(rp.RPP_HOME) == before
    else:
        restore.assert_not_called()
        assert (interfaces / "original.py").read_text(encoding="utf-8") == "changed"
        assert (interfaces / "partial.py").is_file()
    backups = list(rp.RPP_HOME.parent.glob("home-before-migration-*/home"))
    assert len(backups) == 1
    assert snapshot(backups[0]) == before


@pytest.mark.parametrize("restore_on_error", [True, False])
def test_success_regenerates_native_then_refreshes_users_and_keeps_backup(
        registry, monkeypatch, restore_on_error):
    add_library(registry, "Consumer", ["rpp_common"])
    before = snapshot(rp.RPP_HOME)
    operations = []
    registered_sources = []
    progress = []

    def register_type(source, name, **kwargs):
        operations.append(name)
        registered_sources.append(source)

    monkeypatch.setattr(registry, "register_plugin_type_from_source", register_type)
    refresh = registry.refresh_plugin_library

    def record_refresh(name):
        operations.append(name)
        refresh(name)

    monkeypatch.setattr(registry, "refresh_plugin_library", record_refresh)
    backup = migration.migrate_registry(
        registry, progress=progress.append, restore_on_error=restore_on_error)

    assert operations == ["rpp_common", "Consumer"]
    assert progress[1] == "[1/2] Starting rpp_common"
    assert progress[2].startswith("[1/2] Finished rpp_common in ")
    assert progress[3] == "[2/2] Starting Consumer"
    assert progress[4].startswith("[2/2] Finished Consumer in ")
    assert snapshot(backup) == before
    native_library = Path(registry.get_library_path("rpp_common"))
    assert registered_sources == [native_library / "plugin_types" / "anot.capnp"]
    assert registered_sources[0].read_text(encoding="utf-8") == "# Native schema\n"
    sources = json.loads((native_library / "plugins.json").read_text(encoding="utf-8"))
    assert sources["PluginTypes"] == [{"Path": "plugin_types/anot.capnp"}]
    for name in operations:
        assert registry.load_lib_manifest(name)[rp.LIBRARY_REGISTRATOR_VERSION_KEY] == (
            migration.current_registrator_version())


def test_missing_source_is_rejected_before_regeneration(registry):
    library = add_library(registry, "Consumer")
    (Path(library.path) / "plugins.json").write_text(json.dumps({
        "Plugins": [{"Path": "missing.py"}],
    }), encoding="utf-8")

    with pytest.raises(ValueError, match="Missing or unsupported registration source"):
        migration.plan_registry_migration(registry)


@pytest.mark.parametrize("build_type,expected", [
    (None, ["Debug", "OptimizedRelease", "Release"]),
    ("RelWithDebInfo", ["RelWithDebInfo"] * 3),
])
def test_type_registration_selects_profiles_by_type_in_a_shared_schema(
        registry, monkeypatch, build_type, expected):
    from rpp_plugin_registrator import plugin_descriptors
    from rpp_plugin_registrator.plugin_descriptors.core import PluginTypeMetadata

    library = add_library(registry, "Consumer")
    source = Path(library.path) / "interfaces.capnp"
    names = ("First", "Second", "New")
    parsed = SimpleNamespace(
        plugins=[PluginTypeMetadata("capnp", name, name) for name in names],
        interfaces={name: SimpleNamespace(methods=[], lifecycle_state=None) for name in names},
    )
    monkeypatch.setattr(plugin_descriptors, "parse_plugin_type_file",
                        Mock(return_value=SimpleNamespace(is_valid=True, data=parsed)))
    monkeypatch.setattr(migration.types, "register_plugin_type_supporting_file", Mock())
    monkeypatch.setattr(migration.types, "validate_plugin_type", Mock(
        return_value=SimpleNamespace(is_valid=True, validation_data=None)))
    monkeypatch.setattr(migration.types, "register_plugin_type_dispatch", Mock(
        return_value=SimpleNamespace(success=True, register_data=None)))
    scaffold = Mock()
    monkeypatch.setattr(migration.types, "scaffold_and_generate_from_description", scaffold)
    monkeypatch.setattr(rp, "get_setting", lambda name: "Release")

    registry_path = rp.get_app_registry_json_path()
    registry_path.parent.mkdir(parents=True, exist_ok=True)
    registry_path.write_text(json.dumps({"PluginTypes": {"Consumer::First": {"BuildType": "Debug"}}}))
    second_type_record = rp.get_app_registry_plugin_type_json_path("Consumer::Second")
    second_type_record.parent.mkdir(parents=True, exist_ok=True)
    second_type_record.write_text(json.dumps({"BuildType": "OptimizedRelease"}))

    entries = migration.types.register_plugin_type_from_source(
        source, "Consumer", override=True, build_type=build_type)

    assert [call.args[0].build_type for call in scaffold.call_args_list] == expected
    assert [entry["BuildType"] for entry in entries] == expected
    registered_types = migration.types.load_registry()["PluginTypes"]
    assert [registered_types[f"Consumer::{name}"]["BuildType"] for name in names] == expected
    assert json.loads(second_type_record.read_text())["BuildType"] == expected[1]
