import asyncio
from pathlib import Path
import runpy
import shutil

import pytest
import rpp_common

from rpp_plugin_registrator.plugin_descriptors import capnp as descriptor
from rpp_plugin_registrator.plugin_descriptors.core import PluginTypeInfo, PluginTypeRegisterData
from rpp_plugin_registrator.payload_builders import build_plugin_type_info_payload
from rpp_plugin_registrator.plugin_scaffold.cpp_scaffold import (
    generate_plugin_type_foreign_language_adapter_client_hpp,
    generate_plugin_type_foreign_language_adapter_server_hpp,
    generate_plugin_type_hpp,
)
from rpp_plugin_registrator.plugin_scaffold.python_scaffold import (
    generate_plugin_adapter_client,
    generate_plugin_adapter_server,
    generate_plugin_class,
)


@pytest.fixture
def optional_schema(tmp_path, monkeypatch):
    root = tmp_path / "schemas"
    annotations = root / "rpp_common" / "anot.capnp"
    annotations.parent.mkdir(parents=True)
    shutil.copyfile(Path(rpp_common.__file__).parent / "plugin_types/anot.capnp", annotations)
    monkeypatch.setattr(descriptor, "get_app_capnp_interfaces_path", lambda: root)

    def parse(result="status :UInt8"):
        source = tmp_path / "consumer.capnp"
        source.write_text(f'''@0xeaf367f35de2a2a3;
using Anot = import "rpp_common/anot.capnp";

interface Reader {{}}

interface ConsumerBindings {{
  bind @0 (reader :Reader) -> ({result}) $Anot.optional;
}}

interface Consumer extends(ConsumerBindings) $Anot.plugin("Consumer") {{
  getStatus @0 () -> (status :UInt8);
}}
''', encoding="utf-8")
        return descriptor.parse_capnp_plugin(source, None, relative_to_source=False)

    return parse


@pytest.fixture
def consumer(optional_schema):
    parsed = optional_schema()
    assert parsed.is_valid, parsed.message
    data = parsed.data
    info = build_plugin_type_info_payload(
        data.plugins[0], data.interfaces["Consumer"], Path(data.source_file))
    info.update(Library="fixture", PluginTypeName="fixture::Consumer")
    return PluginTypeInfo(
        info, parse_data=data, register_data=PluginTypeRegisterData(data.source_file, ""))


def test_cpp_optional_method_has_default_and_rpc_overrides(consumer, tmp_path):
    methods = {method["Name"]: method for method in consumer.info["Methods"]}
    assert methods["bind"]["Optional"] is True
    assert "Optional" not in methods["getStatus"]

    generate_plugin_type_hpp(consumer, tmp_path)
    generate_plugin_type_foreign_language_adapter_client_hpp(consumer, tmp_path)
    generate_plugin_type_foreign_language_adapter_server_hpp(consumer, tmp_path)

    bindings = tmp_path / "cpp/rpp_plugin_types/fixture"
    plugin = (bindings / "Consumer.hpp").read_text()
    client = (bindings / "Consumer_Adapter_Client.hpp").read_text()
    server = (bindings / "Consumer_Adapter_Server.hpp").read_text()
    assert "virtual uint8_t bind(std::shared_ptr<::fixture::Reader>) { return 11; }" in plugin
    assert "virtual uint8_t getStatus() = 0;" in plugin
    assert "auto request = backend_.bindRequest();" in client
    assert "return backend->bind(std::move(reader));" in server


def test_python_optional_method_has_default_and_dispatches_overrides(consumer, tmp_path):
    plugin_file, _ = generate_plugin_class(consumer, tmp_path)
    base = runpy.run_path(str(plugin_file))["Consumer"]
    plugin = base()
    assert plugin.bind(None) == 11
    assert asyncio.run(plugin.bind_async(None)) == 11
    with pytest.raises(NotImplementedError):
        plugin.getStatus()

    class Implementation(base):
        def bind(self, reader):
            return 0

    assert asyncio.run(Implementation().bind_async(None)) == 0

    client = generate_plugin_adapter_client(consumer, plugin_file)
    server = generate_plugin_adapter_server(consumer, plugin_file)
    assert "client.bind(**wire_arguments)" in client.read_text()
    assert "wire_schema=wire_fields['reader'].schema" in client.read_text()
    assert "await self._invoke_capability_backend('bind', reader=reader)" in server.read_text()


@pytest.mark.parametrize("result", ["", "value :UInt8", "status :UInt16", "status :UInt8, value :UInt8"])
def test_optional_method_requires_one_uint8_status_result(optional_schema, result):
    parsed = optional_schema(result)
    assert not parsed.is_valid
    assert "$optional requires one UInt8 status result" in parsed.message
