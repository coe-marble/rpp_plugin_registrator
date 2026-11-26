"""Plan schema imports without invoking Cap'n Proto or a compiler."""

import pytest

from rpp_plugin_registrator.registration_order import schema_registration_order


def schema(root, name, text=""):
    path = root / "plugin_types" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("@0xabcdefabcdefabcd;\n" + text, encoding="utf-8")
    return path


def test_dependencies_precede_dependents_and_unlisted_supporting_schemas(tmp_path):
    root = tmp_path / "examples"
    base = schema(root, "common/base.capnp")
    middle = schema(root, "models/middle.capnp", 'using Base = import "../common/base.capnp";')
    leaf = schema(root, "leaf.capnp", 'using Middle = import "examples/models/middle.capnp";')
    independent = schema(root, "independent.capnp")
    order = schema_registration_order([leaf, middle, independent, leaf], root, "examples", tmp_path / "registered")
    assert order == [base, middle, leaf, independent]


def test_comments_and_system_imports_are_ignored(tmp_path):
    source = schema(tmp_path, "plugin.capnp", '''
        # import "missing-hash.capnp"
        // import "missing-line.capnp"
        /* import "missing-block.capnp" */
        using Cxx = import "/capnp/c++.capnp";
    ''')
    assert schema_registration_order([source], tmp_path, "examples", tmp_path / "registered") == [source]


def test_external_registered_import_is_not_registered_again(tmp_path):
    root = tmp_path / "examples"
    registered = tmp_path / "registered"
    external = registered / "common" / "base.capnp"
    external.parent.mkdir(parents=True)
    external.touch()
    source = schema(root, "plugin.capnp", 'using Base = import "common/base.capnp";')
    assert schema_registration_order([source], root, "examples", registered) == [source]


def test_missing_import_is_reported_before_registration(tmp_path):
    source = schema(tmp_path, "plugin.capnp", 'using Base = import "missing/base.capnp";')
    with pytest.raises(ValueError, match="Missing Cap'n Proto import.*missing/base.capnp"):
        schema_registration_order([source], tmp_path, "examples", tmp_path / "registered")


def test_stale_registered_local_import_cannot_hide_missing_source(tmp_path):
    root = tmp_path / "examples"
    registered = tmp_path / "registered"
    stale = registered / "examples" / "missing.capnp"
    stale.parent.mkdir(parents=True)
    stale.touch()
    source = schema(root, "plugin.capnp", 'using Base = import "examples/missing.capnp";')
    with pytest.raises(ValueError, match="Missing local Cap'n Proto import"):
        schema_registration_order([source], root, "examples", registered)


def test_cycle_reports_the_import_chain(tmp_path):
    first = schema(tmp_path, "first.capnp", 'using Other = import "second.capnp";')
    schema(tmp_path, "second.capnp", 'using Other = import "first.capnp";')
    with pytest.raises(ValueError, match=r"cycle: .*first.capnp -> .*second.capnp -> .*first.capnp"):
        schema_registration_order([first], tmp_path, "examples", tmp_path / "registered")


def test_ambiguous_registered_paths_are_rejected(tmp_path):
    first = schema(tmp_path / "first", "base.capnp")
    second = schema(tmp_path / "second", "base.capnp")
    with pytest.raises(ValueError, match="Multiple schemas map"):
        schema_registration_order([first, second], tmp_path, "examples", tmp_path / "registered")
