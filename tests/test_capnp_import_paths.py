"""Keep library-style source imports working in nested registered schemas."""

from pathlib import Path
from types import SimpleNamespace

import capnp

from rpp_plugin_registrator import schema_paths
from rpp_plugin_registrator.plugin_registrator import capnp as registration
from rpp_plugin_registrator.plugin_scaffold import scaffold_capnp_stubs as scaffold


def test_fresh_registries_keep_the_source_interface_identities(tmp_path, monkeypatch):
    source = tmp_path / "plugin_types" / "controller.capnp"
    source.parent.mkdir()
    source.write_text('''@0xa6a4c6f624885b6a;
struct State { value @0 :Float64; }
interface Controller(T) { validate @0 (state :T) -> (ok :Bool); }
interface MotionController2D extends(Controller(State)) {}
''', encoding="utf-8")
    description = SimpleNamespace(info={"Library": "testlib", "SourceFile": str(source)})

    def interface_ids(path):
        parser = capnp.SchemaParser()
        loaded = parser.load(str(path), imports=["/usr/local/include", "/usr/include"])
        return loaded.Controller.schema.node.id, loaded.MotionController2D.schema.node.id

    expected_ids = interface_ids(source)
    for registry_name in ("first", "second"):
        import_root = tmp_path / registry_name / "registry" / "capnp"
        monkeypatch.setattr(registration, "get_app_capnp_interfaces_path", lambda: import_root)
        monkeypatch.setattr(schema_paths, "get_app_capnp_interfaces_path", lambda: import_root)

        result = registration.register_capnp_plugin_type(description)

        assert result.success
        assert result.register_data.registry_plugin_type_file_id == 0xa6a4c6f624885b6a
        registered = Path(result.register_data.registry_plugin_type_file)
        assert interface_ids(registered) == expected_ids


def test_refresh_preserves_an_existing_legacy_registry_identity(tmp_path, monkeypatch):
    import_root = tmp_path / "registry" / "capnp"
    monkeypatch.setattr(registration, "get_app_capnp_interfaces_path", lambda: import_root)
    monkeypatch.setattr(schema_paths, "get_app_capnp_interfaces_path", lambda: import_root)
    source = tmp_path / "plugin_types" / "controller.capnp"
    source.parent.mkdir()
    source.write_text('''@0xa6a4c6f624885b6a;
interface Controller { validate @0 () -> (ok :Bool); }
''', encoding="utf-8")
    registered = import_root / "testlib" / source.name
    registered.parent.mkdir(parents=True)
    registered.write_text('''@0xec6dfc63306422d7;
interface Controller {}
''', encoding="utf-8")

    result = registration.register_capnp_plugin_type(SimpleNamespace(info={
        "Library": "testlib", "SourceFile": str(source),
    }), override=True)

    assert result.success
    assert result.register_data.registry_plugin_type_file_id == 0xec6dfc63306422d7
    updated = registered.read_text(encoding="utf-8")
    assert registration.read_capnp_schema_id(updated) == "ec6dfc63306422d7"
    assert "validate @0" in updated


def test_registration_preserves_source_imports_and_resolves_registered_siblings(tmp_path, monkeypatch):
    import_root = tmp_path / "registry" / "capnp"
    registered_directory = import_root / "rpp_interfaces" / "common"
    registered_directory.mkdir(parents=True)
    monkeypatch.setattr(registration, "get_app_capnp_interfaces_path", lambda: import_root)
    monkeypatch.setattr(schema_paths, "get_app_capnp_interfaces_path", lambda: import_root)
    source = tmp_path / "source" / "plugin_types" / "common" / "descriptions.capnp"
    source.parent.mkdir(parents=True)
    source_text = '''@0xdcb7621438f6c59b;
using C = import "rpp_interfaces/common/constants.capnp";
struct Description { kind @0 :UInt8 = C.kind; }
'''
    source.write_text(source_text, encoding="utf-8")
    constants = registered_directory / "constants.capnp"
    constants.write_text("@0x91d6932b25db92af; const kind :UInt8 = 1;", encoding="utf-8")

    result = registration.register_capnp_plugin_type(SimpleNamespace(info={
        "Library": "rpp_interfaces", "SourceFile": str(source),
    }))

    assert result.success
    registered = Path(result.register_data.registry_plugin_type_file)
    assert registered == registered_directory / "descriptions.capnp"
    assert 'import "constants.capnp"' in registered.read_text(encoding="utf-8")
    assert source.read_text(encoding="utf-8") == source_text


def test_nested_cross_library_imports_use_relative_registered_paths(tmp_path, monkeypatch):
    import_root = tmp_path / "registry" / "capnp"
    (import_root / "rpp_common").mkdir(parents=True)
    (import_root / "rpp_interfaces" / "control").mkdir(parents=True)
    monkeypatch.setattr(schema_paths, "get_app_capnp_interfaces_path", lambda: import_root)
    registered = import_root / "rpp_interfaces" / "control" / "control_law.capnp"
    source_text = '''using Anot = import "rpp_common/anot.capnp";
using D = import "rpp_interfaces/common/descriptions.capnp";
using Local = import "../common/local.capnp";
'''

    rewritten = schema_paths.relative_registered_imports(source_text, registered)

    assert 'import "../../rpp_common/anot.capnp"' in rewritten
    assert 'import "../common/descriptions.capnp"' in rewritten
    assert 'import "../common/local.capnp"' in rewritten


def test_scaffolding_compiles_registered_tree_and_preserves_relative_includes(tmp_path, monkeypatch):
    import_root = tmp_path / "registry" / "capnp"
    (import_root / "rpp_common").mkdir(parents=True)
    source = import_root / "rpp_interfaces" / "control" / "control_law.capnp"
    source.parent.mkdir(parents=True)
    source.write_text('@0xb481b931d22d80e4;\n', encoding="utf-8")
    monkeypatch.setattr(scaffold, "get_app_capnp_interfaces_path", lambda: import_root)
    monkeypatch.setattr(schema_paths, "get_app_capnp_interfaces_path", lambda: import_root)
    output = tmp_path / "interfaces"
    generated_root = output / "cpp" / "capnp_gen"
    header = generated_root / "rpp_interfaces" / "control" / "control_law.capnp.h"

    def compile_stub(command, **kwargs):
        assert command[-1] == str(source)
        assert command[command.index("--src-prefix") + 1] == str(import_root)
        assert f"-oc++:{generated_root}" in command
        header.write_text('''#include "../common/descriptions.capnp.h"
#include "rpp_common/msgs.capnp.h"
#include "local.capnp.h"
''', encoding="utf-8")

    monkeypatch.setattr("subprocess.run", compile_stub)
    scaffold.scaffold_capnp_stubs(source, "rpp_interfaces", output, "c++", "cpp")

    generated = header.read_text(encoding="utf-8")
    assert '#include "../common/descriptions.capnp.h"' in generated
    assert '#include "capnp_gen/rpp_common/msgs.capnp.h"' in generated
    assert '#include "local.capnp.h"' in generated
