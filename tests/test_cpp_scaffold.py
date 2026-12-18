import pytest

from rpp_plugin_registrator.plugin_descriptors.core import FieldInfo, StructInfo, TypeInfo
from rpp_plugin_registrator.plugin_scaffold.cpp_scaffold import (
    create_function_prototype,
    generate_methods_for_foreign_language_adapter_client,
    generate_methods_for_foreign_language_adapter_server,
    scaffold_structs,
)


def test_capability_input_uses_native_handle_and_rpc_bridge():
    methods = [
        {"Name": "bindReader", "Params": [
            {"Name": "reader", "Type": {"Kind": "interface", "Name": "ValueReader"}},
        ], "Results": []},
        {"Name": "readBoundValue", "Params": [], "Results": [
            {"Name": "value", "Type": {"Kind": "primitive", "Name": "uint32"}},
        ]},
    ]

    signature, _ = create_function_prototype(methods[0])
    assert signature == "void bindReader(std::shared_ptr<ValueReader> reader)"
    client = generate_methods_for_foreign_language_adapter_client(methods, "test_capability")
    assert "request.setReader(::test_capability::hidden::export_capability_ValueReader" in client
    server = generate_methods_for_foreign_language_adapter_server(
        "test_capability", "CapabilityConsumer", methods, with_capability_inputs=True)
    assert "::test_capability::hidden::import_input_ValueReader" in server
    assert server.count("capability_calls_.submit(") == 2
    assert "return backend->readBoundValue();" in server


def test_capability_dispatch_copies_borrowed_payloads_at_thread_boundaries():
    sample = {
        "Name": "Sample",
        "Kind": "struct",
        "CapnpTypeDisplayName": "capability.capnp:Sample",
    }
    values = {"Kind": "list", "ElementType": {"Kind": "primitive", "Name": "uint32"}}
    fields = [
        {"Name": "sample", "Type": sample},
        {"Name": "values", "Type": values},
        {"Name": "cells", "Type": {"Kind": "primitive", "Name": "data"}},
        {"Name": "label", "Type": {"Kind": "primitive", "Name": "text"}},
    ]
    methods = [
        {"Name": "bindReader", "Params": [
            {"Name": "reader", "Type": {"Kind": "interface", "Name": "ValueReader"}},
        ], "Results": []},
        {"Name": "readSample", "Params": fields, "Results": fields},
    ]

    client = generate_methods_for_foreign_language_adapter_client(methods, "test_capability")
    assert "copy_capability_payload<rpp::DataConst>(response.getCells())" in client
    assert "copy_capability_text(response.getLabel())" in client
    assert "request.setLabel(kj::StringPtr(label.data(), label.size()))" in client
    server = generate_methods_for_foreign_language_adapter_server(
        "test_capability", "CapabilityConsumer", methods, with_capability_inputs=True)
    sample_wrapper = "::rpp_schema::test_capability::Sample::Const"
    assert f"copy_capability_payload<{sample_wrapper}>(context.getParams().getSample())" in server
    assert "copy_capability_payload<rpp::ListConst<uint32_t>>(context.getParams().getValues())" in server
    assert f"copy_capability_payload<{sample_wrapper}>(static_cast<" in server
    assert "copy_capability_payload<rpp::DataConst>(static_cast<capnp::Data::Reader>" in server


def test_cpp_adapters_export_and_import_a_self_typed_interface_return():
    method = {
        "Name": "funcWithInterfaceReturn",
        "Params": [],
        "Results": [
            {"Name": "result", "Type": {"Kind": "interface", "Name": "TestInterfaceAll"}},
        ],
    }

    signature, _ = create_function_prototype(method)
    assert signature == "std::shared_ptr<TestInterfaceAll> funcWithInterfaceReturn()"
    client = generate_methods_for_foreign_language_adapter_client([method], "rpp_testing")
    assert "response.hasResult() ? ::rpp_testing::hidden::import_result_TestInterfaceAll(" in client
    server = generate_methods_for_foreign_language_adapter_server(
        "rpp_testing", "TestInterfaceAll", [method], with_capability_results=True)
    assert "context.getResults().setResult(::rpp_testing::hidden::export_capability_TestInterfaceAll(" in server
@pytest.mark.parametrize("method_name, context_name", [
    ("commandMap", "CommandMapContext"),
    ("feedbackMap", "FeedbackMapContext"),
    ("read_state", "Read_stateContext"),
])
def test_generated_adapter_server_preserves_rpc_context_names(method_name, context_name):
    methods = [{"Name": method_name, "Params": [], "Results": []}]

    generated = generate_methods_for_foreign_language_adapter_server(
        "rpp_interfaces", "ActuationMapper", methods)

    assert f"{method_name}({context_name}" in generated


def test_generated_adapter_client_captures_noncopyable_parameters_by_reference():
    methods = [{
        "Name": "validate",
        "Params": [{
            "Name": "state",
            "Type": {
                "Kind": "struct",
                "Name": "Pose2D",
                "CapnpTypeDisplayName": "rpp_common/Pose2D",
            },
        }],
        "Results": [{
            "Name": "ok",
            "Type": {"Kind": "primitive", "Name": "bool"},
        }],
    }]

    generated = generate_methods_for_foreign_language_adapter_client(methods)

    assert "executor_->get().call([this, &state]" in generated


def test_generated_rpc_writes_preserve_copy_fallback_on_both_sides():
    fields = [
        {"Name": "packet", "Type": {"Kind": "struct", "Name": "Packet",
                                    "CapnpTypeDisplayName": "bench/Packet"}},
        {"Name": "blob", "Type": {"Kind": "primitive", "Name": "data"}},
    ]
    methods = [{"Name": "exchange", "Params": fields, "Results": fields}]
    client = generate_methods_for_foreign_language_adapter_client(methods)
    server = generate_methods_for_foreign_language_adapter_server("bench", "Endpoint", methods)
    for code, target in ((client, "request"), (server, "context.getResults()")):
        assert "rpp::try_write_rpc_struct" in code
        assert "rpp::try_write_rpc_data" in code
        assert f"{target}.adoptBlob" in code
        assert f"{target}.setBlob" in code
        assert f"{target}.setPacket" in code


def test_generated_adapter_client_retains_borrowed_results():
    """Returned Cap'n Proto readers must keep their response alive for the caller."""
    pose = {
        "Kind": "struct",
        "Name": "Pose2D",
        "CapnpTypeDisplayName": "rpp_common/Pose2D",
    }
    methods = [{
        "Name": "read_state",
        "Params": [],
        "Results": [
            {"Name": "pose", "Type": pose},
            {"Name": "history", "Type": {"Kind": "list", "ElementType": pose}},
            {"Name": "payload", "Type": {"Kind": "primitive", "Name": "data"}},
        ],
    }]

    generated = generate_methods_for_foreign_language_adapter_client(methods)

    assert "auto response_owner = executor_->get().retain(std::move(response));" in generated
    assert "auto response = rpp::wait_for_rpc_response(request.send(), io.waitScope);" in generated
    assert "auto response = request.send().wait(io_->waitScope);" in generated
    assert "Pose2D::Const(response_owner->getPose(), response_owner)" in generated
    assert "Pose2D::Const::List(response_owner->getHistory(), response_owner)" in generated
    assert "rpp::DataConst(response_owner->getPayload(), response_owner)" in generated
    # Direct clients do not have an executor, but must give the returned readers
    # equivalent shared ownership of their response.
    assert "std::make_shared<decltype(response)>(std::move(response))" in generated


def test_struct_const_scaffold_propagates_response_lifetime(tmp_path):
    pose = TypeInfo(name="Pose2D", kind="struct",
                    capnp_type_display_name="rpp_common/Pose2D")
    envelope = StructInfo(name="StateEnvelope", fields=[
        FieldInfo(name="pose", type=pose),
        FieldInfo(name="history", type=TypeInfo(name=None, kind="list", element_type=pose)),
        FieldInfo(name="payload", type=TypeInfo(name="data", kind="primitive")),
    ])

    scaffold_structs({envelope.name: envelope}, "state.capnp", "rpp_testing", tmp_path)

    header = (tmp_path / "cpp/rpp_schema/rpp_testing/StateEnvelope.hpp").read_text()
    assert "#include <rpp_cpp/list_definitions.hpp>" in header
    assert "std::shared_ptr<void> message_backing_owner_;" in header
    assert "std::shared_ptr<void> lifetime = nullptr" in header
    assert "message_backing_owner_(std::move(lifetime))" in header
    assert "return Const(reader_, message_backing_owner_);" in header
    assert (
        "::rpp_schema::rpp_common::Pose2D::Const(\n"
        "                    reader_.getPose(), message_backing_owner_)"
        in header
    )
    assert (
        "::rpp_schema::rpp_common::Pose2D::Const::List{reader_.getHistory(), "
        "message_backing_owner_}"
        in header
    )
    assert "rpp::DataConst(reader_.getPayload(), message_backing_owner_)" in header


@pytest.mark.parametrize("dependency_library", ["rpp_common", "rpp_control"])
def test_struct_headers_qualify_nested_wrappers_and_native_types(tmp_path, dependency_library):
    matrix = TypeInfo(name="FloatMatrix", kind="struct",
                      capnp_type_display_name=f"{dependency_library}/msgs.capnp:FloatMatrix")
    struct = StructInfo(name="ControllerHandoverState", fields=[
        FieldInfo(name="state", type=matrix),
        FieldInfo(name="history", type=TypeInfo(name=None, kind="list", element_type=matrix)),
    ])

    scaffold_structs({struct.name: struct}, "controllers.capnp", "rpp_control", tmp_path)

    header = (tmp_path / "cpp/rpp_schema/rpp_control/ControllerHandoverState.hpp").read_text()
    qualified = f"::rpp_schema::{dependency_library}::FloatMatrix"
    assert f'#include "rpp_schema/{dependency_library}/FloatMatrix.hpp"' in header
    assert f"{qualified}_Native state;" in header
    assert f"std::vector<{qualified}_Native> history;" in header
    assert f"inline {qualified}::Const state() const" in header
    assert f"{qualified} state()" in header
    assert f"{qualified}::List history()" in header
    assert f"{qualified}::Const::List history() const" in header
    assert f"{qualified}::Const(reader_.getState()).as_struct()" in header
    assert f"{qualified}::Const(builder_.asReader().getState()).as_struct()" in header
    assert f"{qualified}::Const(capnp_history[i]).as_struct()" in header


def test_generated_struct_sizes_owned_storage_and_accepts_capacity_hints(tmp_path):
    scalar = TypeInfo(name="float64", kind="primitive")
    fixed = StructInfo(name="FixedSample", fields=[
        FieldInfo(name=name, type=scalar) for name in ("a", "b", "c", "d", "e", "f")
    ])

    scaffold_structs({fixed.name: fixed}, "allocation.capnp", "allocation_test", tmp_path)

    header = (tmp_path / "cpp/rpp_schema/allocation_test/FixedSample.hpp").read_text()
    assert "FixedSample() : FixedSample(0) {}" in header
    assert "explicit FixedSample(std::uint64_t initial_segment_words)" in header
    assert "default_content_words(), initial_segment_words)" in header
    assert "return std::uint64_t{capnp::sizeInWords<CapnpType>()};" in header
    assert "rpp::message_segment_words(reader.totalSize().wordCount)" in header
    assert "std::make_unique<capnp::MallocMessageBuilder>()" not in header
    # A borrowed child must keep using the parent's builder rather than owning a message.
    assert "msg_builder_(nullptr), builder_(builder)" in header
