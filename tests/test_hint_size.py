"""Allocation hints belong to field metadata and must not change field values."""

from pathlib import Path
import shutil

import capnp
import pytest
import rpp_common

from rpp_plugin_registrator.plugin_descriptors import capnp as descriptor
from rpp_plugin_registrator.plugin_scaffold.cpp_scaffold import scaffold_structs


@pytest.fixture
def describe(tmp_path):
    annotations = tmp_path / "rpp_common/anot.capnp"
    annotations.parent.mkdir()
    shutil.copyfile(Path(rpp_common.__file__).parent /
                    "common_plugin_types/rpp_common/anot.capnp", annotations)

    def parse(fields):
        source = tmp_path / "hints.capnp"
        source.write_text('''@0xe287d9bc1f6a5304;
using Rpp = import "rpp_common/anot.capnp";
struct Sample {
''' + fields + "\n}\n")
        parser = capnp.SchemaParser()
        loaded = parser.load(str(source), imports=[str(tmp_path)])
        return descriptor.build_struct_description(
            loaded.Sample, loaded.Sample.schema.node, parser, [])

    return parse


@pytest.mark.parametrize("field_type,hint", [
    ("List(Float64)", 6), ("List(Bool)", 65), ("Text", 15), ("Data", 9),
    ("List(Float64)", 0), ("Text", 0),
])
def test_hint_size_is_parsed_and_preserved_in_field_metadata(describe, field_type, hint):
    sample = describe(f"values @0 :{field_type} $Rpp.hintSize({hint});")

    assert sample.fields[0].hint_size == hint
    assert sample.to_dict()["Fields"][0]["HintSize"] == hint


def test_unannotated_fields_keep_the_existing_metadata_shape(describe):
    sample = describe("values @0 :List(Float64);")

    assert sample.fields[0].hint_size is None
    assert "HintSize" not in sample.fields[0].as_dict()


def test_hint_size_rejects_scalar_fields(describe):
    with pytest.raises(ValueError, match="hintSize requires a list, Text, or Data"):
        describe("value @0 :Float64 $Rpp.hintSize(6);")


@pytest.mark.parametrize("field_type,hint", [
    ("List(Float64)", 1 << 29), ("Data", 1 << 29), ("Text", (1 << 29) - 1),
])
def test_hint_size_rejects_sizes_beyond_wire_limits(describe, field_type, hint):
    with pytest.raises(ValueError, match="hintSize exceeds Cap'n Proto field capacity"):
        describe(f"values @0 :{field_type} $Rpp.hintSize({hint});")


def test_generated_hints_reserve_storage_without_initializing_fields(describe, tmp_path):
    sample = describe('''
values @0 :List(Float64) $Rpp.hintSize(6);
name @1 :Text $Rpp.hintSize(15);
payload @2 :Data $Rpp.hintSize(9);
flags @3 :List(Bool) $Rpp.hintSize(65);
''')

    scaffold_structs({sample.name: sample}, "hints.capnp", "hints", tmp_path)

    header = (tmp_path / "cpp/rpp_schema/hints/Sample.hpp").read_text()
    assert "rpp::list_message_segment_words<double>(6) - 1" in header
    assert "rpp::list_message_segment_words<std::uint8_t>(16) - 1" in header
    assert "rpp::list_message_segment_words<std::uint8_t>(9) - 1" in header
    assert "rpp::list_message_segment_words<bool>(65) - 1" in header
    assert "std::uint64_t{capnp::sizeInWords<CapnpType>()}" in header
    assert ".resize(6)" not in header
    assert ".resize(65)" not in header
