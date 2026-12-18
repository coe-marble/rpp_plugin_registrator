from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from string import Template
from typing import Dict

from rpp_plugin_registrator.plugin_descriptors.core import (
    OPTIONAL_METHOD_UNSUPPORTED_STATUS,
    PluginTypeInfo, StructInfo, TypeInfo, describe_capability_interface, interface_library,
)
from rpp_plugin_registrator.schema_paths import schema_relative_path

from .scaffold_capnp_stubs import scaffold_capnp_stubs

from .templates.utils import to_pascal_case, adapt_capnp_field_name
from .templates import cpp_language_adapter_client_template_cpp as client_template
from .templates import cpp_language_adapter_server_template_cpp as server_template




PRIMITIVE_TYPE_MAP = {
    "bool": "bool",
    "int8": "int8_t",
    "int16": "int16_t",
    "int32": "int32_t",
    "int64": "int64_t",
    "uint8": "uint8_t",
    "uint16": "uint16_t",
    "uint32": "uint32_t",
    "uint64": "uint64_t",
    "float32": "float",
    "float64": "double",
    "text": "std::string",
    "data": "rpp::Data",
}


def parse_type_name_from_type_info(type_info: TypeInfo,
        type_aliases: list = None, include_types: list = None, lib_name: str = None,
        *, fully_qualified: bool = False) -> str:
    """Extract the type name from a TypeInfo dictionary."""

    if isinstance(type_info, TypeInfo):
        type_info = type_info.as_dict()
    if type_info["Kind"] == "primitive":
        return PRIMITIVE_TYPE_MAP.get(type_info["Name"], type_info["Name"])
    elif type_info["Kind"] == "interface":
        name = type_info["Name"]
        library = interface_library(type_info, lib_name)
        if include_types is not None:
            include = f'#include "rpp_plugin_types/{library}/{name}.hpp"'
            if include not in include_types:
                include_types.append(include)
        qualified = f"::{library}::{name}" if library else name
        return f"std::shared_ptr<{qualified}>"
    elif type_info["Kind"] == "list":
        element_type_name = parse_type_name_from_type_info(
            type_info["ElementType"], type_aliases, include_types,
            lib_name=lib_name, fully_qualified=fully_qualified)
        return f"{element_type_name}::List>"
    elif type_info["Kind"] == "struct":
        capnp_type_display_name = type_info.get("CapnpTypeDisplayName", "")
        splits = capnp_type_display_name.split('/')
        # Imports can live below a library's common/reference/etc. directories.
        # The leading path component is still the C++ library namespace.
        if len(splits) == 1:
            library_name = lib_name
        else:
            library_name = splits[0]
        alias = f"    using {type_info['Name']} = rpp_schema::{library_name}::{type_info['Name']};"
        alias_native = f"    using {type_info['Name']}_S = rpp_schema::{library_name}::{type_info['Name']}_Native;"
        include_type = f'#include "rpp_schema/{library_name}/{type_info["Name"]}.hpp"'
        if type_aliases is not None and alias not in type_aliases:
            type_aliases.append(alias)
            type_aliases.append(alias_native)
        if include_types is not None and include_type not in include_types:
            include_types.append(include_type)
        if fully_qualified:
            # Including a header does not import its namespace. Standalone struct
            # headers cannot rely on aliases declared inside plugin classes.
            return f"::rpp_schema::{library_name}::{type_info['Name']}"
        return f"{type_info['Name']}"
    else:
        raise ValueError(f"Unsupported type kind: {type_info['Kind']}")


def _render_template(source_content: str, **values: str) -> str:
    return Template(source_content).substitute(**values)


def capability_types(methods: list, library: str | None) -> dict:
    return {
        (interface_library(field["Type"], library), field["Type"]["Name"]): field["Type"]
        for method in methods
        for field in method["Params"] + method["Results"]
        if field["Type"]["Kind"] == "interface"
    }


def capability_adapter_includes(methods: list, library: str) -> str:
    return "\n".join(
        f'#include "rpp_plugin_types/{owner}/{name}_Capability.hpp"'
        for owner, name in capability_types(methods, library)
    )


def capability_module_member(enabled: bool) -> str:
    if not enabled:
        return ""
    return """    static void capability_module_marker() {}
    std::shared_ptr<void> capability_module_ = rpp::retain_capability_module(
        reinterpret_cast<const void *>(&capability_module_marker));"""


def capability_function(field_type: dict, library: str, operation: str) -> str:
    return f"::{interface_library(field_type, library)}::hidden::{operation}_{field_type['Name']}"


def capability_forward_declarations(methods: list, library: str) -> str:
    return "\n".join(
        f"namespace {owner} {{ class {name}; }}" for owner, name in capability_types(methods, library)
    )


def write_rpc_field(target: str, field: str, value: str, field_type: dict) -> str:
    setter = f"{target}.set{field}({value});"
    if field_type["Kind"] == "primitive" and field_type["Name"] == "data":
        return (
            f"if (!rpp::try_write_rpc_data({target}, {value}, "
            f"[&](auto bytes) {{{target}.adopt{field}(kj::mv(bytes));}})) {{{setter}}}")
    if field_type["Kind"] != "struct":
        return setter
    return (
        f"if (!rpp::try_write_rpc_struct({value}, [&] {{return {target}.init{field}();}})) {{"
        f"{setter}}}")


def write_rpc_result(field: dict, value: str, library: str, *, with_capabilities: bool) -> str:
    wire_name = adapt_capnp_field_name(field["Name"])
    if field["Type"]["Kind"] == "interface":
        export = capability_function(field["Type"], library, "export_capability")
        return (f"if ({value}) {{context.getResults().set{wire_name}("
                f"{export}(std::move({value}), capability_module_));}}")
    if with_capabilities:
        value = write_capability_payload(field["Type"], value)
        return f"context.getResults().set{wire_name}({value});"
    return write_rpc_field("context.getResults()", wire_name, value, field["Type"])


def validate_capability_signature(method: dict, *, allow_references: bool) -> None:
    for field in method["Params"] + method["Results"]:
        field_type = field["Type"]
        kind = field_type["Kind"]
        if kind == "interface" and allow_references:
            continue
        if kind == "struct" or (kind == "primitive" and field_type["Name"] in PRIMITIVE_TYPE_MAP):
            continue
        if kind == "list":
            element = field_type["ElementType"]
            if element["Kind"] == "struct" or (
                element["Kind"] == "primitive" and element["Name"] in PRIMITIVE_TYPE_MAP
                and element["Name"] != "data"
            ):
                continue
        raise ValueError(f"{method['Name']}.{field['Name']}: "
                         "unsupported payload type for a C++ capability call")


def capability_payload_types(field_type: dict, library: str) -> tuple[str, str] | None:
    """Return the RPP wrapper and Cap'n Proto type for a borrowed payload."""
    kind = field_type["Kind"]
    if kind == "struct":
        name = parse_type_name_from_type_info(field_type, lib_name=library, fully_qualified=True)
        return f"{name}::Const", f"{name}::CapnpType"
    if kind == "list":
        element = field_type["ElementType"]
        name = parse_type_name_from_type_info(element, lib_name=library, fully_qualified=True)
        if element["Kind"] == "struct":
            return f"{name}::Const::List", f"capnp::List<{name}::CapnpType>"
        wire_element = "capnp::Text" if element["Name"] == "text" else name
        return f"rpp::ListConst<{name}>", f"capnp::List<{wire_element}>"
    if kind == "primitive" and field_type["Name"] == "data":
        return "rpp::DataConst", "capnp::Data"
    return None


def read_capability_payload(field_type: dict, reader: str, library: str) -> str:
    types = capability_payload_types(field_type, library)
    if types:
        return f"rpp::copy_capability_payload<{types[0]}>({reader})"
    if field_type["Kind"] == "primitive" and field_type["Name"] == "text":
        return f"rpp::copy_capability_text({reader})"
    return reader


def copy_capability_result(field_type: dict, value: str, library: str) -> str:
    types = capability_payload_types(field_type, library)
    if types:
        wrapper, wire_type = types
        return f"rpp::copy_capability_payload<{wrapper}>(static_cast<{wire_type}::Reader>({value}))"
    return f"std::move({value})"


def write_capability_payload(field_type: dict, value: str) -> str:
    if field_type["Kind"] == "primitive" and field_type["Name"] == "text":
        return f"kj::StringPtr({value}.data(), {value}.size())"
    return value


def scaffold_capability_interface(description, interface, output_path: Path, *, plugin: bool):
    library = description.info["Library"]
    name = interface.name
    native = f"::{library}::{name}"
    wire = f"::schema::{library}::{name}"
    generated_header = schema_relative_path(
        description.register_data.registry_plugin_type_file, library).as_posix() + ".h"
    directory = output_path / "cpp" / "rpp_plugin_types" / library
    directory.mkdir(parents=True, exist_ok=True)
    methods = [method.as_dict() for method in interface.methods]
    for method in methods:
        validate_capability_signature(method, allow_references=True)
    refs = [(owner, target) for owner, target in capability_types(methods, library)
            if (owner, target) != (library, name)]
    declarations, aliases, data_includes = generate_type_aliases_and_methods_for_plugin_hpp(
        methods, library)
    if not plugin:
        interface_includes = {f'#include "rpp_plugin_types/{owner}/{target}.hpp"' for owner, target in refs}
        referenced_headers = "\n".join(sorted(interface_includes))
        data_includes = "\n".join(line for line in data_includes.splitlines()
                                  if line not in interface_includes
                                  and line != f'#include "rpp_plugin_types/{library}/{name}.hpp"')
        (directory / f"{name}.hpp").write_text(f"""#pragma once
#include <cstdint>
#include <memory>
#include <string>
#include <tuple>
#include "rpp_cpp/list_definitions.hpp"
{data_includes}
{capability_forward_declarations(methods, library)}
namespace {library} {{
class {name} {{
public:
    virtual ~{name}() = default;
{aliases}
{declarations}
}};
}}  // namespace {library}
{referenced_headers}
""", encoding="utf-8")

    (directory / f"{name}_Capability_fwd.hpp").write_text(f"""#pragma once
#include <memory>
#include "capnp_gen/{library}/{generated_header}"
#include "rpp_cpp/capability_input.hpp"
namespace {library} {{ class {name}; }}
namespace {library}::hidden {{
inline {wire}::Client export_capability_{name}(
    std::shared_ptr<{native}> provider, std::shared_ptr<void> module);
inline std::shared_ptr<{native}> import_input_{name}(
    {wire}::Client client, std::shared_ptr<rpp::CapabilityInputScope> scope,
    std::shared_ptr<void> module);
inline std::shared_ptr<{native}> import_result_{name}(
    {wire}::Client client, const kj::AsyncIoContext * io,
    rpp::ComponentCallExecutor * executor, std::shared_ptr<void> module);
}}
""", encoding="utf-8")

    exports = [
        generate_capability_consumer_method(method, library, name, backend="provider_")
        for method in methods
    ]
    imports = []
    for method in methods:
        prototype, _ = create_function_prototype(method, lib_name=library)
        method_name = method["Name"]
        setters = []
        captures = ["this"] if any(field["Type"]["Kind"] == "interface"
                                  for field in method["Params"] + method["Results"]) else []
        for field in method["Params"]:
            param = field["Name"]
            field_type = field["Type"]
            captures.append(f"&{param}")
            wire_name = adapt_capnp_field_name(param)
            if field_type["Kind"] == "interface":
                export = capability_function(field_type, library, "export_capability")
                setters.append(f"            if ({param}) {{request.set{wire_name}("
                               f"{export}({param}, capability_module_));}}")
            else:
                value = write_capability_payload(field_type, param)
                setters.append(f"            request.set{wire_name}({value});")
        values = []
        for field in method["Results"]:
            wire_name = adapt_capnp_field_name(field["Name"])
            value = f"response.get{wire_name}()"
            field_type = field["Type"]
            if field_type["Kind"] == "interface":
                incoming = capability_function(field_type, library, "import_input")
                outgoing = capability_function(field_type, library, "import_result")
                value = (f"response.has{wire_name}() ? (scope_ ? "
                         f"{incoming}({value}, scope_, capability_module_) : "
                         f"{outgoing}({value}, io_, executor_, capability_module_)) : nullptr")
            else:
                value = read_capability_payload(field_type, value, library)
            values.append(value)
        send = "return request.send().ignoreResult();"
        if values:
            returned = values[0] if len(values) == 1 else f"std::make_tuple({', '.join(values)})"
            response_capture = "this" if "this" in captures else ""
            send = f"return request.send().then([{response_capture}](auto response) {{return {returned};}});"
        imports.append(f"""    {prototype} override {{
        return transport_.call([{', '.join(captures)}](auto & client) {{
            auto request = client.{method_name}Request();
{chr(10).join(setters)}
            {send}
        }});
    }}""")
    state_override = ""
    if interface.lifecycle_state is not None:
        state_override = """    rpp::CallbackResult on_activate(const std::optional<HandoverState::Const> &) override {
        return rpp::CallbackResult::failure("Manage lifecycle through the component runtime");
    }
    rpp::CallbackResult on_deactivate() override {
        return rpp::CallbackResult::failure("Manage lifecycle through the component runtime");
    }
"""
    def headers(suffix):
        return "\n".join(f'#include "rpp_plugin_types/{owner}/{target}_Capability{suffix}.hpp"'
                         for owner, target in refs)

    (directory / f"{name}_Capability.hpp").write_text(f"""#pragma once
#include <typeinfo>
#include "{name}.hpp"
#include "{name}_Capability_fwd.hpp"
{headers("_fwd")}

namespace {library}::hidden {{
class {name}_CapabilityServer final : public {wire}::Server {{
    std::shared_ptr<void> capability_module_;
    std::shared_ptr<{native}> provider_;
    std::shared_ptr<rpp::CapabilityInputScope> capability_inputs_ =
        std::make_shared<rpp::CapabilityInputScope>();
    rpp::CapabilityCallQueue capability_calls_;
public:
    {name}_CapabilityServer(std::shared_ptr<{native}> provider, std::shared_ptr<void> module)
    : capability_module_(std::move(module)), provider_(std::move(provider)) {{}}
    ~{name}_CapabilityServer() noexcept {{capability_inputs_->clear();}}
{chr(10).join(exports)}
}};

class {name}_CapabilityProxy final : public {native} {{
    using Transport = rpp::CapabilityClient<{wire}::Client>;
    std::shared_ptr<void> capability_module_;
    std::shared_ptr<rpp::CapabilityInputScope> scope_;
    const kj::AsyncIoContext * io_{{nullptr}};
    rpp::ComponentCallExecutor * executor_{{nullptr}};
    Transport transport_;
public:
    {name}_CapabilityProxy({wire}::Client client,
        std::shared_ptr<rpp::CapabilityInputScope> scope, std::shared_ptr<void> module)
    : capability_module_(std::move(module)), scope_(std::move(scope)),
      transport_(scope_->retain(kj::mv(client))) {{}}

    {name}_CapabilityProxy({wire}::Client client, const kj::AsyncIoContext * io,
        rpp::ComponentCallExecutor * executor, std::shared_ptr<void> module)
    : capability_module_(std::move(module)), io_(io), executor_(executor),
      transport_(kj::mv(client), io_, executor_) {{}}

    // The transport owns a KJ executor whose destructor is potentially throwing.
    // The proxy must preserve the native interface's noexcept destructor.
    ~{name}_CapabilityProxy() noexcept override = default;

    auto wire_client() {{return transport_.wire_client();}}
{state_override}
{chr(10).join(imports)}
}};

inline {wire}::Client export_capability_{name}(
    std::shared_ptr<{native}> provider, std::shared_ptr<void> module) {{
    if (auto * proxy = dynamic_cast<{name}_CapabilityProxy *>(provider.get())) {{
        if (auto wire_client = proxy->wire_client()) {{return std::move(*wire_client);}}
    }}
    // The exported object's implementation can live in a different plugin DSO.
    module = rpp::keep_capability_module(std::move(module),
        rpp::retain_capability_module(&typeid(*provider)));
    return rpp::export_capability_input(module,
        kj::heap<{name}_CapabilityServer>(std::move(provider), module)).castAs<{wire}>();
}}

inline std::shared_ptr<{native}> import_input_{name}(
    {wire}::Client client, std::shared_ptr<rpp::CapabilityInputScope> scope,
    std::shared_ptr<void> module) {{
    std::shared_ptr<{native}> proxy =
        std::make_shared<{name}_CapabilityProxy>(kj::mv(client), std::move(scope), module);
    return std::static_pointer_cast<{native}>(rpp::keep_capability_module(module, std::move(proxy)));
}}

inline std::shared_ptr<{native}> import_result_{name}(
    {wire}::Client client, const kj::AsyncIoContext * io,
    rpp::ComponentCallExecutor * executor, std::shared_ptr<void> module) {{
    std::shared_ptr<{native}> proxy =
        std::make_shared<{name}_CapabilityProxy>(kj::mv(client), io, executor, module);
    return std::static_pointer_cast<{native}>(
        rpp::retain_returned_capability(module, std::move(proxy), executor));
}}
}}  // namespace {library}::hidden

{headers("")}
""", encoding="utf-8")


def create_function_prototype(method: dict, type_aliases: list = None,
        include_types: list = None, lib_name: str = None, *, name_parameters: bool = True) -> str:
    """Create a C++ function prototype from a method dictionary."""
    # make params const reference
    param_types_and_names = []
    for param in method["Params"]:
        type_name = parse_type_name_from_type_info(
            param["Type"], type_aliases, include_types, lib_name=lib_name)
        if param["Type"]["Kind"] == "struct":
            type_name += "::Const"
        elif param["Type"]["Kind"] == "list":
            element_type_name = parse_type_name_from_type_info(
                param["Type"]["ElementType"], type_aliases, include_types, lib_name=lib_name)
            element_type_kind = param["Type"]["ElementType"]["Kind"]
            if element_type_kind == "struct":
                type_name = f"{element_type_name}::Const::List"
            elif element_type_kind == "primitive":
                type_name = f"rpp::ListConst<{element_type_name}>"
        elif param["Type"]["Kind"] == "primitive" and param["Type"]["Name"] == "data":
            type_name = "rpp::DataConst"

        param_types_and_names.append(f"{type_name} {param['Name']}" if name_parameters else type_name)
    params = ", ".join(param_types_and_names)

    result_types = []
    for result in method["Results"]:
        type_name = parse_type_name_from_type_info(
            result["Type"], type_aliases, include_types, lib_name=lib_name)
        if result["Type"]["Kind"] == "struct":
            type_name += "::Const"
        elif result["Type"]["Kind"] == "list":
            element_type_name = parse_type_name_from_type_info(
                result["Type"]["ElementType"], type_aliases, include_types, lib_name=lib_name)
            element_type_kind = result["Type"]["ElementType"]["Kind"]
            if element_type_kind == "struct":
                type_name = f"{element_type_name}::Const::List"
            else:
                type_name = f"rpp::ListConst<{element_type_name}>"
        elif result["Type"]["Kind"] == "primitive" and result["Type"]["Name"] == "data":
            type_name = "rpp::DataConst"
        result_types.append(type_name)


    if len(method["Results"]) == 0:
        results = "void"
    elif len(method["Results"]) == 1:
        results = result_types[0]
    else:
        results = "std::tuple<" + ", ".join(result_types) + ">"
    return f"{results} {method['Name']}({params})", results

def generate_type_aliases_and_methods_for_plugin_hpp(methods: list, lib_name:str) -> str:
    """Generate a string representation of methods for C++ code generation."""
    method_strings = []
    type_aliases = []
    include_types = []
    for method in methods:
        optional = method.get("Optional", False)
        prototype, _ = create_function_prototype(
            method, type_aliases, include_types, lib_name=lib_name, name_parameters=not optional)
        if optional:
            method_strings.append(
                f"    virtual {prototype} {{ return {OPTIONAL_METHOD_UNSUPPORTED_STATUS}; }}\n")
        else:
            method_strings.append(f"    virtual {prototype} = 0;\n")
    return "\n".join(method_strings), "\n".join(type_aliases), "\n".join(include_types)


def generate_methods_for_foreign_language_adapter_client(methods: list, lib_name: str = "") -> str:
    method_strings = []
    with_capability_inputs = any(
        param["Type"]["Kind"] == "interface" for method in methods for param in method["Params"])
    with_capability_results = any(
        result["Type"]["Kind"] == "interface" for method in methods for result in method["Results"])
    for method in methods:
        prototype, return_type = create_function_prototype(method, lib_name=lib_name or None)
        method_name = method["Name"]

        param_setters = []
        capture_params = ["this"]
        indent = " " * 8
        for param in method["Params"]:
            capture_params.append(f"&{param['Name']}")
            capnp_field_name = adapt_capnp_field_name(param["Name"])
            value = param["Name"]
            if param["Type"]["Kind"] == "interface":
                export = capability_function(param["Type"], lib_name, "export_capability")
                param_setters.append(
                    f"        if ({value}) {{request.set{capnp_field_name}("
                    f"{export}({value}, capability_module_));}}")
                continue
            elif with_capability_inputs or with_capability_results:
                value = write_capability_payload(param["Type"], value)
                param_setters.append(f"        request.set{capnp_field_name}({value});")
            else:
                param_setters.append(indent + write_rpc_field(
                    "request", capnp_field_name, value, param["Type"]))

        param_setters = "\n".join(param_setters)
        result_getters = []
        borrowed_results = not with_capability_inputs and any(
            result["Type"]["Kind"] in ("struct", "list")
            or (result["Type"]["Kind"] == "primitive" and result["Type"]["Name"] == "data")
            for result in method["Results"])
        managed_wait = "rpp::wait_for_rpc_response(request.send(), io.waitScope)"
        assignment = "" if return_type == "void" else "auto response = "
        response_handling = f"{indent}{assignment}{managed_wait};\n"
        if borrowed_results:
            response_handling += (
                f"{indent}auto response_owner = executor_->get().retain(std::move(response));\n")
        response_access = "response_owner->" if borrowed_results else "response."
        for result in method["Results"]:
            result_type = result["Type"]
            reader = f"{response_access}get{adapt_capnp_field_name(result['Name'])}()"
            if result_type["Kind"] == "interface":
                wire_name = adapt_capnp_field_name(result['Name'])
                import_result = capability_function(result_type, lib_name, "import_result")
                result_getters.append(
                    f"{response_access}has{wire_name}() ? {import_result}({reader}, io_, "
                    "executor_ ? &executor_->get() : nullptr, capability_module_) : nullptr")
            elif with_capability_inputs or (
                with_capability_results and result_type["Kind"] == "primitive"
                and result_type["Name"] == "text"
            ):
                result_getters.append(read_capability_payload(result_type, reader, lib_name))
            elif result_type["Kind"] == "struct":
                type_name = parse_type_name_from_type_info(result_type)
                result_getters.append(f"{type_name}::Const({reader}, response_owner)")
            elif result_type["Kind"] == "list":
                element_type_name = parse_type_name_from_type_info(result_type["ElementType"])
                if result_type["ElementType"]["Kind"] == "struct":
                    wrapper = f"{element_type_name}::Const::List"
                else:
                    wrapper = f"rpp::ListConst<{element_type_name}>"
                result_getters.append(f"{wrapper}({reader}, response_owner)")
            elif result_type["Kind"] == "primitive" and result_type["Name"] == "data":
                result_getters.append(f"rpp::DataConst({reader}, response_owner)")
            else:
                result_getters.append(reader)
        response_handling += (
            f'{indent}RPP_LOG_DEBUG(*logger_, '
            f'"Component call completed: component=%s method={method_name}.", '
            'info_.name.c_str());\n'
        )
        if len(method["Results"]) == 1:
            response_handling += f"        return {result_getters[0]};"
        elif len(method["Results"]) > 1:
            response_handling += f"        return std::make_tuple({', '.join(result_getters)});"
        direct_response_handling = response_handling.replace(
            managed_wait, "request.send().wait(io_->waitScope)").replace(
                "executor_->get().retain(std::move(response))",
                "std::make_shared<decltype(response)>(std::move(response))")
        if return_type == "void":
            direct_response_handling += f"{indent}return;"

        method_strings.append(
            _render_template(
                client_template.METHOD_TEMPLATE,
                prototype=prototype,
                method_name=method_name,
                capture_params=", ".join(capture_params),
                param_setters=param_setters,
                response_handling=response_handling,
                direct_response_handling=direct_response_handling,
            )
        )
    return "\n".join(method_strings)


def generate_capability_consumer_method(
        method: dict, lib_name: str, class_name: str, *, backend: str | None = None) -> str:
    method_name = method["Name"]
    _, return_type = create_function_prototype(method)
    lines = []
    captures = ["backend"]
    arguments = []
    for param in method["Params"]:
        name = param["Name"]
        wire_name = adapt_capnp_field_name(name)
        value = f"context.getParams().get{wire_name}()"
        if param["Type"]["Kind"] == "interface":
            import_input = capability_function(param["Type"], lib_name, "import_input")
            value = (
                f"context.getParams().has{wire_name}() ? {import_input}({value}, "
                "capability_inputs_, capability_module_) : nullptr"
            )
        else:
            value = read_capability_payload(param["Type"], value, lib_name)
        lines.append(f"        auto {name} = {value};")
        captures.append(f"{name} = std::move({name})")
        arguments.append(f"std::move({name})")
    if backend is None:
        backend = f"std::dynamic_pointer_cast<{lib_name}::{class_name}>(params_->backend)"
    lines.append(f"        auto backend = {backend};")
    lines.append('        if (!backend) {throw KJ_EXCEPTION(FAILED, "Capability consumer is unavailable");}')
    lines.append(
        f"        auto completion = capability_calls_.submit(capability_module_, "
        f"[{', '.join(captures)}]() mutable {{")
    call = f"backend->{method_name}({', '.join(arguments)})"
    if any(capability_payload_types(result["Type"], lib_name) for result in method["Results"]):
        lines.append(f"            auto result = {call};")
        # Snapshot borrowed results on the serial worker before the next
        # backend invocation can reuse the storage.
        values = [copy_capability_result(
            result["Type"], "result" if len(method["Results"]) == 1 else f"std::get<{index}>(result)",
            lib_name,
        ) for index, result in enumerate(method["Results"])]
        result = values[0] if len(values) == 1 else f"std::make_tuple({', '.join(values)})"
        lines.append(f"            return {result};")
    else:
        lines.append(f"            return {call};")
    if return_type != "void":
        captures = ["context = kj::mv(context)"]
        if any(result["Type"]["Kind"] == "interface" for result in method["Results"]):
            captures.append("capability_module_ = capability_module_")
        lines.append(f"        }}).then([{', '.join(captures)}](auto result) mutable {{")
        for index, result in enumerate(method["Results"]):
            value = "result" if len(method["Results"]) == 1 else f"std::get<{index}>(result)"
            lines.append("            " + write_rpc_result(result, value, lib_name, with_capabilities=True))
    lines.append("        });")
    lines.append("        return rpp::retain_capability_call(capability_module_, kj::mv(completion));")
    return _render_template(
        server_template.METHOD_TEMPLATE,
        method_name=method_name,
        context_type=f"{adapt_capnp_field_name(method_name)}Context",
        context_if_arguments="context" if method["Params"] or method["Results"] else "/* context */",
        body="\n".join(lines),
    )


def generate_methods_for_foreign_language_adapter_server(
        lib_name: str, class_name: str, methods: list, *, with_capability_inputs: bool = False,
        with_capability_results: bool = False) -> str:
    if with_capability_inputs:
        return "\n".join(
            generate_capability_consumer_method(method, lib_name, class_name) for method in methods
        )
    method_strings = []
    for method in methods:
        _, return_type = create_function_prototype(method)
        method_name = method["Name"]

        # Cap'n Proto capitalizes the first character and preserves underscores.
        method_name_capital = adapt_capnp_field_name(method_name)
        context_type = f"{method_name_capital}Context"

        body_lines = []
        indent = " " * 8
        for param in method["Params"]:
            body_lines.append(f"{indent}auto {param['Name']} = context.getParams().get{adapt_capnp_field_name(param['Name'])}();\n")
        params_expr = ", ".join([f"{param['Name']}" for param in method["Params"]])

        body_lines.append(
            f'{indent}RPP_LOG_DEBUG(*logger_, '
            f'"Received request: component=%s method={method_name}.", '
            'info_.name.c_str());\n')
        body_lines.append(f"{indent}// Call the backend method and set the results in the context\n")
        if return_type == "void":
            body_lines.append(f"{indent}backend_->{method_name}({params_expr});")
            body_lines.append(
                f'{indent}RPP_LOG_DEBUG(*logger_, '
                f'"Backend completed: component=%s method={method_name}.", '
                'info_.name.c_str());\n')
            body_lines.append(f"{indent}return ::kj::READY_NOW;")

        else:
            # If has return values, handle them
            body_lines.append(f"{indent}auto result = backend_->{method_name}({params_expr});\n")

            if len(method["Results"]) == 1:
                result = method["Results"][0]
                statement = write_rpc_result(
                    result, "result", lib_name, with_capabilities=with_capability_results)
                body_lines.append(f"{indent}{statement}\n")
            else:
                for index, result in enumerate(method["Results"]):
                    statement = write_rpc_result(
                        result, f"std::get<{index}>(result)", lib_name,
                        with_capabilities=with_capability_results)
                    body_lines.append(f"{indent}{statement}\n")
            body_lines.append(
                f'{indent}RPP_LOG_DEBUG(*logger_, '
                f'"Backend completed: component=%s method={method_name}.", '
                'info_.name.c_str());\n')
            body_lines.append(f"{indent}return ::kj::READY_NOW;\n")
        if params_expr or len(method["Results"]) > 0:
            context_if_arguments = "context"
        else:
            context_if_arguments = "/* context */"
        method_strings.append(
            _render_template(
                server_template.METHOD_TEMPLATE,
                method_name=method_name,
                context_type=context_type,
                context_if_arguments=context_if_arguments,
                body="".join(body_lines),
            )
        )
    return "\n".join(method_strings)


def generate_plugin_type_hpp(description: PluginTypeInfo, output_path: Path) -> None:
    """Generate a C++ header file for a plugin type based on the provided description."""
    class_name = description.info["ClassName"]
    lib_name = description.info["Library"]
    methods_string, type_aliases, include_types = \
        generate_type_aliases_and_methods_for_plugin_hpp(description.info["Methods"], lib_name)
    interface_headers = {
        f'#include "rpp_plugin_types/{owner}/{name}.hpp"'
        for owner, name in capability_types(description.info["Methods"], lib_name)
    }
    include_types = "\n".join(
        header for header in include_types.splitlines() if header not in interface_headers)
    interface_headers.discard(f'#include "rpp_plugin_types/{lib_name}/{class_name}.hpp"')
    interface_includes = "\n".join(sorted(interface_headers))
    forward_declarations = capability_forward_declarations(description.info["Methods"], lib_name)
    state = description.info.get("LifecycleState")
    lifecycle_type = "void"
    lifecycle_alias = ""
    if state is not None:
        state_name = state["Name"]
        lifecycle_type = f"rpp_schema::{lib_name}::{state_name}::Const"
        lifecycle_alias = f"    using HandoverState = rpp_schema::{lib_name}::{state_name};"
        state_include = f'#include "rpp_schema/{lib_name}/{state_name}.hpp"'
        if state_include not in include_types.splitlines():
            include_types += "\n" + state_include

    content = f'''#pragma once
#include <string>
#include <tuple>
#include "rpp_cpp/plugin.hpp"
#include "rpp_cpp/context.hpp"
#include "map"
#include <type_traits>
#include <memory>
{include_types}

{forward_declarations}


namespace {lib_name}{{

namespace hidden {{
    class {class_name}_Adapter_Client;
    class {class_name}_Adapter_Server;
}}

class {class_name} : public rpp::LifecyclePlugin<{lifecycle_type}> {{


public:
    {class_name}() = default;
    virtual ~{class_name}() = default;

    using AdapterClient = hidden::{class_name}_Adapter_Client;
    using AdapterServer = hidden::{class_name}_Adapter_Server;
{lifecycle_alias}

{type_aliases}

{methods_string}

}};

}}  // namespace
{interface_includes}

// Include the adapter headers explicitly when constructing communication adapters.
// Keeping their implementations separate prevents optimized native calls from
// acquiring references to the schema RPC implementations.
'''

    if output_path.is_dir():
        file_path = output_path / "cpp" / "rpp_plugin_types" / lib_name / f"{class_name}.hpp"
    else:
        file_path = output_path
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(content, encoding="utf-8")


def generate_lifecycle_state_adapter_code(description: PluginTypeInfo) -> str:
    """Bridge a generic RPC envelope to the plugin's declared lifecycle-state type."""
    state = description.info.get("LifecycleState")
    if state is None:
        return ""
    lib_name = description.info["Library"]
    state_name = state["Name"]
    schema_id = state["SchemaId"]
    capnp_type = f"::schema::{lib_name}::{state_name}"
    wrapper_type = f"::rpp_schema::{lib_name}::{state_name}::Const"
    return f'''
    rpp::CallbackResult decode_lifecycle_state__(
        uint64_t schema_id, capnp::AnyPointer::Reader payload,
        rpp::HandoverState & state) const override {{
        if (schema_id == 0 && payload.isNull()) {{
            state = rpp::HandoverState{{}};
            return {{}};
        }}
        if (schema_id != static_cast<uint64_t>({schema_id}) || payload.isNull()) {{
            return rpp::CallbackResult::failure("Unexpected or missing lifecycle state payload");
        }}
        state = rpp::HandoverState({wrapper_type}::from_wire(payload.getAs<{capnp_type}>()));
        return {{}};
    }}

    rpp::CallbackResult encode_lifecycle_state__(
        const rpp::HandoverState & state, uint64_t & schema_id,
        capnp::AnyPointer::Builder payload) const override {{
        if (!state.has_value()) {{
            schema_id = 0;
            return {{}};
        }}
        if (!state.holds<{wrapper_type}>()) {{
            return rpp::CallbackResult::failure("Unexpected lifecycle state type");
        }}
        schema_id = static_cast<uint64_t>({schema_id});
        payload.setAs<{capnp_type}>(state.get<{wrapper_type}>());
        return {{}};
    }}
'''


def generate_plugin_type_foreign_language_adapter_client_hpp(description: PluginTypeInfo, output_path: Path) -> None:
    """Generate a C++ header file for a foreign language adapter client for a plugin type."""
    class_name = description.info["ClassName"]
    plugin_type_name = description.info["PluginTypeName"]
    lib_name = description.info["Library"]

    methods = description.info["Methods"]
    methods_string = generate_methods_for_foreign_language_adapter_client(methods, lib_name)
    stateful = description.info.get("LifecycleState") is not None
    activation_argument = "const std::optional<HandoverState::Const> &" if stateful else ""
    failure = 'rpp::CallbackResult::failure("Remote lifecycle callbacks must be invoked through the runtime")'
    lifecycle_callbacks = f'''
    rpp::CallbackResult on_configure(const rpp::ComponentContext &) override {{
        return {failure};
    }}

    rpp::CallbackResult on_cleanup() override {{
        return {failure};
    }}

    rpp::CallbackResult on_activate({activation_argument}) override {{
        return {failure};
    }}

    rpp::CallbackResult on_deactivate() override {{
        return {failure};
    }}
'''

    content = _render_template(
        client_template.SOURCE_CONTENT,
        lib_name=lib_name,
        class_name=class_name,
        plugin_type_name=plugin_type_name,
        generated_h=schema_relative_path(
            description.register_data.registry_plugin_type_file, lib_name).as_posix() + ".h",
        methods_string=methods_string,
        lifecycle_callbacks=lifecycle_callbacks,
        lifecycle_state_codec=generate_lifecycle_state_adapter_code(description),
        capability_includes=capability_adapter_includes(methods, lib_name),
        capability_module=capability_module_member(
            description.has_interface_inputs() or description.has_interface_results()),
    )

    if output_path.is_dir():
        file_path = output_path / "cpp" / "rpp_plugin_types" / lib_name / f"{class_name}_Adapter_Client.hpp"
    else:
        file_path = output_path
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(content, encoding="utf-8")


def generate_plugin_type_foreign_language_adapter_server_hpp(description: PluginTypeInfo, output_path: Path) -> None:
    """Generate a C++ header file for a foreign language adapter server for a plugin type."""
    class_name = description.info["ClassName"]
    plugin_type_name = description.info["PluginTypeName"]
    lib_name = description.info["Library"]

    methods_string = generate_methods_for_foreign_language_adapter_server(
        lib_name,
        class_name,
        description.info["Methods"],
        with_capability_inputs=description.has_interface_inputs(),
        with_capability_results=description.has_interface_results(),
    )

    content = _render_template(
        server_template.SOURCE_TEMPLATE,
        lib_name=lib_name,
        class_name=class_name,
        plugin_type_name=plugin_type_name,
        generated_h=schema_relative_path(
            description.register_data.registry_plugin_type_file, lib_name).as_posix() + ".h",
        methods_string=methods_string,
        lifecycle_state_codec=generate_lifecycle_state_adapter_code(description),
        capability_includes=capability_adapter_includes(description.info["Methods"], lib_name),
        capability_module=capability_module_member(
            description.has_interface_inputs() or description.has_interface_results()),
        capability_members=(
            "    std::shared_ptr<rpp::CapabilityInputScope> capability_inputs_ = "
            "std::make_shared<rpp::CapabilityInputScope>();\n"
            "    rpp::CapabilityCallQueue capability_calls_;"
            if description.has_interface_inputs() else ""
        ),
        capability_reset=(
            "        capability_inputs_->clear();"
            if description.has_interface_inputs() else ""
        ),
        capability_rebind=(
            "        if (backend_ && backend_ != params->backend.get()) {capability_inputs_->clear();}"
            if description.has_interface_inputs() else ""
        ),
    )

    if output_path.is_dir():
        file_path = output_path / "cpp" / "rpp_plugin_types" / lib_name / f"{class_name}_Adapter_Server.hpp"
    else:
        file_path = output_path
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(content, encoding="utf-8")


def make_as_struct_method_string(struct_name : str,
        fields: list, lib_name: str, indent:str, accessor_name: str,
        accessor_setup: str = "") -> str:
    # Match the qualified field types emitted by scaffold_structs(), including
    # wrappers used to convert imported structs and lists to their native forms.
    list_types = [field for field in fields if \
        field.type.kind == "list"]
    data_types = [field for field in fields if \
        field.type.kind == "primitive" and field.type.name == "data"]
    content = f"""
{indent}{struct_name}_Native as_struct() const {{
"""
    if fields and accessor_setup:
        content += f"{indent}    {accessor_setup}\n"
    for list_type in list_types:
        element_type = list_type.type.element_type
        element_reader_type = parse_type_name_from_type_info(element_type, lib_name=lib_name, fully_qualified=True)
        if element_type.kind == "struct":
            content += f'''
    {indent}std::vector<{element_reader_type}_Native> {list_type.name}_vec;
    {indent}auto capnp_{list_type.name} = {accessor_name}.get{to_pascal_case(list_type.name)}();
    {indent}{list_type.name}_vec.reserve(capnp_{list_type.name}.size());
    {indent}for (size_t i = 0; i < capnp_{list_type.name}.size(); ++i) {{
        {indent}{list_type.name}_vec.push_back({element_reader_type}::Const(capnp_{list_type.name}[i]).as_struct());
    {indent}}}\n
'''
        else:
            content += f'''
    {indent}std::vector<{element_reader_type}> {list_type.name}_vec;
    {indent}auto capnp_{list_type.name} = {accessor_name}.get{to_pascal_case(list_type.name)}();
    {indent}{list_type.name}_vec.reserve(capnp_{list_type.name}.size());
    {indent}for (size_t i = 0; i < capnp_{list_type.name}.size(); ++i) {{
        {indent}{list_type.name}_vec.push_back(capnp_{list_type.name}[i]);
    {indent}}}\n
'''

    content += f"""
    {indent}return {struct_name}_Native{{
"""

    for field in fields:
        field_name = field.name
        field_type = field.type
        if field_type.kind == "struct":
            field_type_name = parse_type_name_from_type_info(field_type, lib_name=lib_name, fully_qualified=True)
            content += f"        {indent}{field_type_name}::Const({accessor_name}.get{to_pascal_case(field_name)}()).as_struct(),\n"
        elif field_type.kind == "list":
            content += f"        {indent}std::move({field_name}_vec),\n"
        else:
            if field_type.kind == "primitive" and field_type.name == "data":
                content += f'''
        {indent}std::vector<uint8_t>({accessor_name}.get{to_pascal_case(field_name)}().begin(), {accessor_name}.get{to_pascal_case(field_name)}().end()),\n
                '''
            else:
                content += f"        {indent}{accessor_name}.get{to_pascal_case(field_name)}(),\n"

    content = content.rstrip(",\n")  # Remove the trailing comma and newline
    content += f"\n    {indent}}};\n{indent}}}\n" # end of as_struct method

    return content

def _capnp_list_element_type(field_type: TypeInfo, lib_name: str) -> str:
    if field_type.kind == "struct":
        wrapper = parse_type_name_from_type_info(field_type, lib_name=lib_name, fully_qualified=True)
        return f"{wrapper}::CapnpType"
    if field_type.kind == "list":
        return f"capnp::List<{_capnp_list_element_type(field_type.element_type, lib_name)}>"
    if field_type.kind == "primitive":
        return {"text": "capnp::Text", "data": "capnp::Data"}.get(
            field_type.name, PRIMITIVE_TYPE_MAP.get(field_type.name, field_type.name))
    raise ValueError(f"Unsupported list element kind for hintSize: {field_type.kind}")


def _struct_allocation_content(struct: StructInfo, lib_name: str) -> str:
    terms = ["std::uint64_t{capnp::sizeInWords<CapnpType>()}"]
    for field in struct.fields:
        if field.hint_size is None:
            continue
        if field.type.kind == "list":
            element = _capnp_list_element_type(field.type.element_type, lib_name)
            size = field.hint_size
        elif field.type.kind == "primitive" and field.type.name in ("text", "data"):
            element = "std::uint8_t"
            size = field.hint_size + (1 if field.type.name == "text" else 0)
        else:
            raise ValueError(f"Field {field.name}: hintSize requires a list, Text, or Data field")
        # The parent's fixed section already contains this field's pointer.
        terms.append(f"(rpp::list_message_segment_words<{element}>({size}) - 1)")
    return " + ".join(terms)


def scaffold_structs(structs: Dict[str, StructInfo],
        registry_plugin_type_file: str, lib_name: str, output_path: Path) -> None:

    generated_h_name = schema_relative_path(registry_plugin_type_file, lib_name).as_posix() + ".h"

    for struct_name, struct in structs.items():
        allocation_content = _struct_allocation_content(struct, lib_name)
        borrowed_fields = [field for field in struct.fields if field.carries_borrowed_data]
        struct_file_name = f"{struct_name}.hpp"
        if output_path.is_dir():
            file_path = output_path / "cpp" / "rpp_schema" / lib_name / struct_file_name
        else:
            file_path = output_path

        type_aliases = []
        include_types = []
        for field in struct.fields:
            field_type = parse_type_name_from_type_info(field.type,
                    lib_name=lib_name, type_aliases=type_aliases, include_types=include_types)
        include_types_str = "\n".join(include_types)

        content = f'''#pragma once
#include <rpp_cpp/list_definitions.hpp>
#include <string>
#include <string_view>
#include <vector>
#include <map>
#include "capnp_gen/{lib_name}/{generated_h_name}"
#include <capnp/message.h>
#include <capnp/serialize-packed.h>
#include <memory>
#include <utility>

{include_types_str}

namespace rpp_schema::{lib_name}{{
'''
        content += f"""\n
struct {struct_name}_Native {{

"""
        list_types = []
        # This header lives in rpp_schema::<lib_name>, while fields can belong
        # to another library (e.g. rpp_common::FloatMatrix). Qualify both wrapper
        # and _Native names here and in the accessors below; includes alone do
        # not make those names visible in the current namespace.
        for field in struct.fields:
            field_type = parse_type_name_from_type_info(field.type, lib_name=lib_name, fully_qualified=True)
            field_name = field.name
            if field.type.kind == "list":
                element_type_name = parse_type_name_from_type_info(field.type.element_type, lib_name=lib_name, fully_qualified=True)
                if field.type.element_type.kind == "struct":
                    element_type_name += "_Native"
                content += f"    std::vector<{element_type_name}> {field_name};\n"
                list_types.append(field)
            elif field.type.kind == "struct":
                content += f"    {field_type}_Native {field_name};\n"
            else:
                if field_type == "rpp::Data":
                    content += f"    std::vector<uint8_t> {field_name};\n"
                else:
                    content += f"    {field_type} {field_name};\n"

        content += f'\n    static constexpr const char* struct_name() noexcept {{ return "{struct_name}"; }}\n'
        content += "    template<typename Visitor>\n    void reflect(Visitor&& visitor) {\n"
        for field in struct.fields:
            content += f'        visitor("{field.name}", {field.name});\n'
        content += "    }\n};\n"

        content += f'''

class {struct_name} {{
public:
'''

        if borrowed_fields:
            content += "    struct Fields {\n"
            for index, field in enumerate(struct.fields):
                if field.carries_borrowed_data:
                    schema_index = field.schema_index if field.schema_index is not None else index
                    content += (
                        f"        static constexpr rpp::BorrowedFieldIndex "
                        f"{field.name}{{{schema_index}}};\n"
                    )
            content += "    };\n"

        borrowed_factory = ""
        wire_reader = "reader_"
        list_wrapper = "ListConst"
        if borrowed_fields:
            borrowed_factory = """
            static Const construct_with_borrowed(
                Wire::Reader reader, std::shared_ptr<void> lifetime,
                std::unique_ptr<rpp::BorrowedDataFields> fields)
            {
                return Const(reader, rpp::BorrowedMessageBacking::attach(
                    std::move(lifetime), std::move(fields)));
            }"""
            wire_reader = (
                "rpp::BorrowedMessageBacking::wire_reader<Wire>(reader_, message_backing_owner_)"
            )
            list_wrapper = "BorrowedListConst"

        content += f'''

    class Const {{

        private:
            using Wire = schema::{lib_name}::{struct_name};
            Wire::Reader reader_;
            std::unique_ptr<capnp::MallocMessageBuilder> orphaned_msg_builder_;
            std::shared_ptr<void> message_backing_owner_;
        public:
            Const(Wire::Reader reader, std::shared_ptr<void> lifetime = nullptr)
            : reader_(reader), message_backing_owner_(std::move(lifetime)) {{}}
            virtual ~Const() = default;
            Const(const {struct_name}& main_wrapper);
            Const({struct_name}&& main_wrapper)
            : reader_(main_wrapper.builder_.asReader()),
              orphaned_msg_builder_(std::move(main_wrapper.msg_builder_)) {{}}

            Const(Const&& other) noexcept = default;
            Const& operator=(Const&& other) noexcept = default;
            Const(const Const& other) = delete;
            Const& operator=(const Const& other) = delete;

            operator Wire::Reader() const {{ return {wire_reader}; }}
            Const shallow_copy() const {{
                return Const(reader_, message_backing_owner_);
            }}
            static Const from_wire(Wire::Reader reader) {{
                // The reader can include child data and fields from newer schemas.
                const auto words = rpp::message_segment_words(reader.totalSize().wordCount);
                auto message = std::make_unique<capnp::MallocMessageBuilder>(words);
                message->setRoot(reader);
                Const result(message->getRoot<Wire>().asReader());
                result.orphaned_msg_builder_ = std::move(message);
                return result;
            }}{borrowed_factory}
        using List = rpp::{list_wrapper}<{struct_name}>;
'''

        # FIELD ACCESSORS
        field_names = {field.name for field in struct.fields}
        for field in struct.fields:
            field_type = parse_type_name_from_type_info(field.type, lib_name=lib_name, fully_qualified=True)
            field_name = field.name
            field_name_pascal = to_pascal_case(field_name)
            field_backing_owner = (
                f"rpp::BorrowedMessageBacking::child(message_backing_owner_, Fields::{field_name})"
                if field.carries_borrowed_data else "message_backing_owner_"
            )
            if field.type.kind == "struct":
                content += f'''
            inline {field_type}::Const {field_name}() const {{
                return {field_type}::Const(
                    reader_.get{field_name_pascal}(), {field_backing_owner});
            }}\n
'''
            elif field.type.kind == "list":
                element_type = parse_type_name_from_type_info(field.type.element_type, lib_name=lib_name, fully_qualified=True)
                if field.type.element_type.kind == "struct":
                    list_type = f"{element_type}::Const::List"
                else:
                    list_type = f"rpp::ListConst<{element_type}>"
                content += f'''
            inline {list_type} {field_name}() const {{
                return {list_type}{{reader_.get{field_name_pascal}(), {field_backing_owner}}};
            }}\n
'''
            else:
                if field_type == "rpp::Data":
                    content += f'''
            inline rpp::DataConst {field_name}() const {{
'''
                    if field.carries_borrowed_data:
                        content += f'''                return rpp::BorrowedMessageBacking::data(
                    reader_.get{field_name_pascal}(), message_backing_owner_, Fields::{field_name});
'''
                    else:
                        content += f'''
                return rpp::DataConst(reader_.get{field_name_pascal}(), message_backing_owner_);
'''
                    content += '''
            }\n
'''
                else:
                    getter_suffix = ""
                    if field_type == "std::string":
                        getter_suffix = ".cStr()"
                        if f"{field_name}View" not in field_names:
                            content += f'''
            // Borrows text for the lifetime of the backing message.
            inline std::string_view {field_name}View() const {{
                const auto text = reader_.get{field_name_pascal}();
                return {{text.begin(), text.size()}};
            }}
'''
                    content += f'''
            inline {field_type} {field_name}() const {{ return reader_.get{field_name_pascal}(){getter_suffix}; }}\n
'''

        content += make_as_struct_method_string(struct_name, struct.fields,
                lib_name, indent="            ",
                accessor_name="wire" if borrowed_fields else "reader_",
                accessor_setup="const auto wire = static_cast<Wire::Reader>(*this);" if borrowed_fields else "")
        content += '    };\n'  # Close the Const class definition
        content += f'''

    private:
        friend class Const;
        std::unique_ptr<capnp::MallocMessageBuilder> msg_builder_;
        schema::{lib_name}::{struct_name}::Builder builder_;

    public:
        using List = rpp::List<{struct_name}>;
'''
        for field in struct.fields:
            if field.type.kind == "primitive":
                name = field.name
                type_name = parse_type_name_from_type_info(field.type, lib_name=lib_name, fully_qualified=True)
                getter_suffix = ""
                if type_name == "std::string":
                    getter_suffix = ".cStr()"
                content += f'''
        struct {name}_Proxy {{
            private:
                schema::{lib_name}::{struct_name}::Builder& builder_;
            public:
                {name}_Proxy(schema::{lib_name}::{struct_name}::Builder& builder) : builder_(builder) {{}}
                operator {type_name}() const {{ return builder_.get{to_pascal_case(name)}(){getter_suffix}; }}
                {name}_Proxy& operator=({type_name} value) {{
                    builder_.set{to_pascal_case(name)}(value);
                    return *this;
                }}
        }};
'''

        content += f'''
    public:
        using IsRppStruct = void;
        using CapnpType = schema::{lib_name}::{struct_name};
        {struct_name}() : {struct_name}(0) {{}}
        // The hint includes the root pointer and any anticipated child storage.
        explicit {struct_name}(std::uint64_t initial_segment_words)
            : msg_builder_(std::make_unique<capnp::MallocMessageBuilder>(
                  rpp::message_segment_words(
                      default_content_words(), initial_segment_words))),
              builder_(msg_builder_->initRoot<schema::{lib_name}::{struct_name}>()) {{}}
        {struct_name}(schema::{lib_name}::{struct_name}::Builder builder)
            : msg_builder_(nullptr), builder_(builder) {{}}

        virtual ~{struct_name}() = default;

        // Move constructor and move assignment operator
        {struct_name}({struct_name}&&) = default;
        {struct_name}& operator=({struct_name}&&) = default;
        // Delete copy constructor and copy assignment operator
        {struct_name}(const {struct_name}&) = delete;
        {struct_name}& operator=(const {struct_name}&) = delete;

    private:
        static std::uint64_t default_content_words() {{
            return {allocation_content};
        }}
    public:
'''

        # Resize callbacks can outlive a temporary nested wrapper (e.g.
        # input.state().values()). Copy the Cap'n Proto builder handle instead
        # of capturing that wrapper's `this`; the parent message must stay alive.
        for field in struct.fields:
            name = field.name
            type_name = parse_type_name_from_type_info(field.type, lib_name=lib_name, fully_qualified=True)
            if field.type.kind == "primitive":
                if type_name == "rpp::Data":
                    content += f'''
        rpp::Data {name}() {{
            return rpp::Data{{builder_.get{to_pascal_case(name)}(),
                [builder = builder_](size_t new_size) mutable {{
                    return builder.init{to_pascal_case(name)}(new_size);
                }}
            }};
        }}
        rpp::DataConst {name}() const {{ return rpp::DataConst{{builder_.asReader().get{to_pascal_case(name)}()}}; }}
'''
                else:
                    content += f'''
        {name}_Proxy {name}() {{ return {name}_Proxy{{builder_}}; }}
        {type_name} {name}() const {{ return builder_.asReader().get{to_pascal_case(name)}(); }}
'''
            elif field.type.kind == "list":
                element_type_name = parse_type_name_from_type_info(field.type.element_type, lib_name=lib_name, fully_qualified=True)
                if field.type.element_type.kind == "struct":
                    list_type = f"{element_type_name}::List"
                    const_list_type = f"{element_type_name}::Const::List"
                else:
                    list_type = f"rpp::List<{element_type_name}>"
                    const_list_type = f"rpp::ListConst<{element_type_name}>"
                content += f'''
        {list_type} {name}() {{ return {list_type}{{builder_.get{to_pascal_case(name)}(),
                [builder = builder_](size_t new_size) mutable {{
                    return builder.init{to_pascal_case(name)}(new_size);
                }}
            }};
        }}
        {const_list_type} {name}() const {{ return {const_list_type}{{builder_.asReader().get{to_pascal_case(name)}()}}; }}
'''
            else:
                content += f'''
        {type_name} {name}() {{ return {type_name}(builder_.get{to_pascal_case(name)}()); }}
        {type_name}::Const {name}() const {{ return {type_name}::Const(builder_.asReader().get{to_pascal_case(name)}()); }}
'''


        content += make_as_struct_method_string(struct_name,
                struct.fields, lib_name, indent="        ", accessor_name="builder_.asReader()")

        content += f"""
        {struct_name}::Const as_const() const {{
            return {struct_name}::Const(builder_.asReader());
        }}\n
"""
        content += "};\n"  # Close the Builder struct definition


        content += f'''
inline {struct_name}::Const::Const(const {struct_name}& main_wrapper)
    : reader_(const_cast<schema::{lib_name}::{struct_name}::Builder&>(main_wrapper.builder_).asReader()) {{}}

'''

        content += f"}}  // namespace {lib_name}\n"

        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(content, encoding="utf-8")

def scaffold_cpp(description: PluginTypeInfo, output_path: Path, only_stubs: bool = False) -> None:

    lib_name = description.info["Library"]
    registry_plugin_type_file = description.register_data.registry_plugin_type_file

    capnp_dir = scaffold_capnp_stubs(Path(registry_plugin_type_file),
            lib_name, output_path, capnp_language="c++", language_dir_name="cpp")

    # make symlink to capnp generated files in the cpp directory
    symlink_path = capnp_dir / lib_name
    if not symlink_path.exists():
        symlink_path.symlink_to(capnp_dir, target_is_directory=True)

    if any(description.parse_data.structs):
        scaffold_structs(description.parse_data.structs, registry_plugin_type_file, lib_name, output_path)

    if only_stubs:
        plugin_names = {plugin.interface_name for plugin in description.parse_data.plugins}
        for interface in description.parse_data.interfaces.values():
            if interface.name in plugin_names:
                generate_plugin_type_hpp(
                    describe_capability_interface(description, interface), output_path)
            scaffold_capability_interface(
                description, interface, output_path, plugin=interface.name in plugin_names)
        return

    generate_plugin_type_hpp(description, output_path)
    generate_plugin_type_foreign_language_adapter_client_hpp(description, output_path)
    generate_plugin_type_foreign_language_adapter_server_hpp(description, output_path)
