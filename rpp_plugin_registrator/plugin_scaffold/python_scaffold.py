from __future__ import annotations

from dbm.ndbm import library
from pathlib import Path
from typing import Any, Dict

from rpp_plugin_registrator.plugin_descriptors.core import (
    OPTIONAL_METHOD_UNSUPPORTED_STATUS,
    FieldInfo, MethodInfo, PluginTypeInfo, TypeInfo, describe_capability_interface, interface_library,
)
from rpp_plugin_registrator.schema_paths import schema_relative_path


_PRIMITIVE_TYPE_MAP = {
    "int8": ("int", 0),
    "int16": ("int", 0),
    "int32": ("int", 0),
    "int64": ("int", 0),
    "uint8": ("int", 0),
    "uint16": ("int", 0),
    "uint32": ("int", 0),
    "uint64": ("int", 0),
    "float32": ("float", 0.0),
    "float64": ("float", 0.0),
    "string": ("str", '""'),
    "text": ("str", '""'),
    "bool": ("bool", False),
    "data": ("bytes", "b''"),
}

def update_init_file(directory: Path, class_name: str) -> None:
    """Ensure that an __init__.py file exists in the given directory."""
    init_file = directory / "__init__.py"
    if not init_file.exists():
        init_file.write_text("# Auto-generated __init__.py\n", encoding="utf-8")
    line = f"from .{class_name} import {class_name}\n"
    with init_file.open("r+", encoding="utf-8") as f:
        lines = f.readlines()
        if line not in lines:
            f.write(line)


def ensure_python_package(directory: Path) -> None:
    """Create a regular package so generated schemas override installed ones."""
    directory.mkdir(parents=True, exist_ok=True)
    init_file = directory / "__init__.py"
    if not init_file.exists():
        init_file.write_text("# Auto-generated package\n", encoding="utf-8")


def parse_field_type(field_type: Dict[str, Any] | TypeInfo,
        library_name: str, imports=None, import_as_private=False) -> str:

    if isinstance(field_type, TypeInfo):
        field_type = field_type.as_dict()
    kind = field_type.get("Kind")
    if kind == "primitive":
        type_name = field_type.get("Name")
        primitive = _PRIMITIVE_TYPE_MAP.get(type_name)
        if primitive is None:
            # A bound generic struct must already have been resolved by the
            # descriptor parser. Report unexpected types (such as AnyPointer)
            # by name rather than hiding the cause behind a None indexing error.
            raise ValueError(f"Unsupported primitive type {type_name!r} in Python scaffold")
        return primitive[0]
    elif kind == "struct":
        splits = field_type.get("CapnpTypeDisplayName", "").split("/")
        if len(splits) == 2:
            library_name_in_msg, _ = splits
        else:
            library_name_in_msg = library_name
        splits2 = field_type.get("CapnpTypeDisplayName", "").split(":")
        struct_name = splits2[-1]
        if import_as_private:
            import_statement = f"from rpp_schema.{library_name_in_msg}." \
                + f"{struct_name} import {struct_name} as _{struct_name}"
        else:
            import_statement = f"from rpp_schema.{library_name_in_msg}" \
                + f".{struct_name} import {struct_name}"
        if imports is not None and import_statement not in imports:
            imports.append(import_statement)
        return struct_name
    elif kind == "list":
        element_type = parse_field_type(
            field_type.get("ElementType", {}), library_name, imports,
            import_as_private=import_as_private)
        return f"List[{element_type}]"
    elif kind == "interface":
        return f"{field_type['Name']} | None"


def generate_structs(description: PluginTypeInfo, output_path: Path) -> None:
    """Generate Python classes for the structs defined in the plugin description."""
    library_name = description.info["Library"]
    if description.parse_data is None or description.parse_data.structs is None:
        return
    schema_root = output_path / "python" / "rpp_schema"
    library_path = schema_root / library_name
    # Without these initializers, Python may resolve an installed rpp_schema
    # package first and never search this generated library directory.
    ensure_python_package(schema_root)
    ensure_python_package(library_path)
    for struct_name, struct in description.parse_data.structs.items():
        imports = ["from typing import List, Dict, Any, Tuple"]
        field_lines = []
        for field in struct.fields:
            if (field.carries_borrowed_data and field.type.kind == "primitive"
                    and field.type.name == "data"):
                borrowed_data_import = "from rpp_py.borrowed_data import BorrowedData"
                if borrowed_data_import not in imports:
                    imports.append(borrowed_data_import)
                field_lines.append(f"{field.name}: BorrowedData = b''")
                continue
            field_type_parsed = parse_field_type(field.type, library_name, imports)
            if field.type.kind == "struct":
                field_lines.append(f"{field.name}: {field_type_parsed}"
                    + f" = Field(default_factory={field_type_parsed})")
            elif field.type.kind == "list":
                field_lines.append(
                    f"{field.name}: {field_type_parsed} = Field(default_factory=list)")
            else:
                type_name = field.type.name
                if type_name not in _PRIMITIVE_TYPE_MAP:
                    raise ValueError(
                        f"Unsupported primitive type '{type_name}' for field "
                        + f"'{field.name}' in struct '{struct_name}'.")
                default_value = _PRIMITIVE_TYPE_MAP.get(field.type.name)[1]
                field_lines.append(
                    f"{field.name}: {field_type_parsed} = {default_value}")
        field_str = "\n    ".join(field_lines)

        imports_str = "\n".join(imports)

        content = f'''
from typing import List, Dict, Any, Tuple
from pydantic import (
    BaseModel, ConfigDict, RootModel,
    ValidationError, Field
)
from pydantic.dataclasses import dataclass
{imports_str}

@dataclass(config=ConfigDict(extra="forbid", validate_assignment=True))
class {struct_name}:

    def as_dict(self) -> Dict[str, Any]:

        return RootModel(self).model_dump()

    {field_str}
    '''
        struct_file_path = library_path / f"{struct_name}.py"
        struct_file_path.write_text(content, encoding="utf-8")
        update_init_file(library_path, struct_name)

def create_method_prototype_string(method: MethodInfo,
        library_name: str, type_aliases=None,
        imports=None, parameter_value_transform=None) -> str:
    param_types_with_names = []
    params_call_backend = []
    for param in method.params:
        field_type = param.type
        parsed_type = parse_field_type(field_type,
                library_name, imports, import_as_private=True)
        param_types_with_names.append(f"{param.name}: {parsed_type}")

        if parameter_value_transform is not None:
            params_call_backend.append(
                f"{param.name}={parameter_value_transform}({param.name})")
        else:
            params_call_backend.append(f"{param.name}={param.name}")
        if type_aliases is not None:
            type_alias = f"{parsed_type} = _{parsed_type}"
            if field_type.kind == "struct":
                if type_alias not in type_aliases:
                    type_aliases.append(type_alias)
            elif field_type.kind == "list" and field_type.element_type.kind == "struct":
                element_type_parsed = parse_field_type(field_type.element_type,
                    library_name, imports, import_as_private=True)
                type_alias = f"{element_type_parsed} = _{element_type_parsed}"
                if type_alias not in type_aliases:
                    type_aliases.append(type_alias)

    result_types_with_names = []
    for output in method.results:
        field_type = output.type
        parsed_type = parse_field_type(field_type,
                library_name, imports, import_as_private=True)

        result_types_with_names.append(f"{parsed_type}")
        if type_aliases is not None:
            type_alias = f"{parsed_type} = _{parsed_type}"
            if field_type.kind == "struct":
                if type_alias not in type_aliases:
                    type_aliases.append(type_alias)
            elif field_type.kind == "list" and field_type.element_type.kind == "struct":
                element_type_parsed = parse_field_type(field_type.element_type,
                    library_name, imports, import_as_private=True)
                type_alias = f"{element_type_parsed} = _{element_type_parsed}"
                if type_alias not in type_aliases:
                    type_aliases.append(type_alias)
    param_types_with_names_str = \
        ', '.join(param_types_with_names) + ', ' if param_types_with_names else ''
    if len(result_types_with_names) == 0:
        result_types_with_names_str = "None"
    elif len(result_types_with_names) == 1:
        result_types_with_names_str = result_types_with_names[0]
    else:
        result_types_with_names_str = f"Tuple[{', '.join(result_types_with_names)}]"
    return f"def {method.name}(self, {param_types_with_names_str}**kwargs)" \
        + f"-> {result_types_with_names_str}", ", ".join(params_call_backend)



def create_plugin_methods_string_with_type_alisases_and_imports(
        description: PluginTypeInfo, imports=None) -> str:
    """Generate type aliases for the plugin class based on the description."""
    type_aliases = []

    methods_str = ""
    methods = description.get_interface().methods if description.get_interface() else []
    for method in methods:
        prototype, params_call = create_method_prototype_string(method,
                description.info["Library"], type_aliases, imports)
        async_prototype = prototype.replace(f"def {method.name}", f"async def {method.name}_async", 1)
        call_arguments = f"{params_call}, **kwargs" if params_call else "**kwargs"
        body = (
            f"return {OPTIONAL_METHOD_UNSUPPORTED_STATUS}" if method.optional else
            'raise NotImplementedError("This method should be implemented in the plugin class.")'
        )
        methods_str += f'''
    {prototype}:
        {body}

    {async_prototype}:
        result = self.{method.name}({call_arguments})
        if inspect.isawaitable(result):
            return await result
        return result
'''
    return methods_str, type_aliases, imports


def create_adapter_server_methods_string_with_type_alisases_and_imports(
        description: PluginTypeInfo, imports=None) -> str:
    """Generate type aliases for the plugin adapter server class based on the description."""
    def needs_payload_conversion(field: FieldInfo) -> bool:
        return field.type.kind in ("struct", "list") or field.type.name == "data"

    type_aliases = []
    methods_str = ""
    methods = description.get_interface().methods if description.get_interface() else []
    library = description.info["Library"]
    for method in methods:
        prototype, params_call_backend = create_method_prototype_string(method,
            description.info["Library"], type_aliases, imports)
        capability_inputs = []
        for field in method.params:
            if field.type.kind != "interface":
                continue
            owner = interface_library(field.type.as_dict(), library)
            capability_inputs.append(
                f"{field.name} = self._import_input_capability({field.name}, {owner!r}, "
                f"{field.type.name!r}) if kwargs['_context'].params._has({field.name!r}) else None"
            )
        input_setup = "\n        ".join(capability_inputs)
        arguments = f", {params_call_backend}" if params_call_backend else ""
        invocation = (
            "if self._exported_reference:\n"
            f"            result = await self._invoke_capability_backend({method.name!r}{arguments})\n"
            "        else:\n"
            f"            result = await invoke_capability_provider("
            f"self._backend, {method.name!r}, False{arguments})"
        )
        if description.has_interface_inputs():
            invocation = f"result = await self._invoke_capability_backend({method.name!r}{arguments})"
        result_return = (
            "return capnp_schema.to_capnp_value(result)"
            if any(needs_payload_conversion(field) for field in method.results)
            else "return result"
        )
        if any(field.type.kind == "interface" for field in method.results):
            assignments = ['reply = kwargs["_context"].results']
            for index, field in enumerate(method.results):
                value = "result" if len(method.results) == 1 else f"result[{index}]"
                if field.type.kind == "interface":
                    owner = interface_library(field.type.as_dict(), library)
                    assignments.extend((
                        f"if {value} is not None:",
                        f"    reply.{field.name} = export_capability("
                        f"{value}, {owner!r}, {field.type.name!r}, self._logger, "
                        f"wire_schema=reply.schema.fields[{field.name!r}].schema)",
                    ))
                else:
                    if needs_payload_conversion(field):
                        value = f"capnp_schema.to_capnp_value({value})"
                    assignments.append(f"reply.{field.name} = {value}")
            result_return = "\n        ".join(assignments)
        methods_str += f'''
    async {prototype}:
        if self._backend is None:
            raise RuntimeError("Backend is not configured. Please call configure_adapter_server__() first.")
        self._logger.debug(
            f"Received request: component={{self._adapter_server_info.name!r}}, "
            f"method='{method.name}'.")
        {input_setup}
        {invocation}
        if inspect.isawaitable(result):
            result = await result
        self._logger.debug(
            f"Backend completed: component={{self._adapter_server_info.name!r}}, "
            f"method='{method.name}'.")
        {result_return}
'''

    return methods_str, type_aliases, imports

def create_adapter_client_methods_string_with_type_alisases_and_imports(
        description: PluginTypeInfo, imports=None) -> str:
    """Generate type aliases for the plugin adapter client class based on the description."""
    type_aliases = []
    methods_str = ""
    methods = description.get_interface().methods if description.get_interface() else []
    library = description.info["Library"]
    for method in methods:
        prototype, params_call = create_method_prototype_string(method,
            description.info["Library"], type_aliases, imports)
        async_prototype, params_call_backend = create_method_prototype_string(method,
            description.info["Library"], type_aliases, imports,
            parameter_value_transform="_to_capnp_value")
        public_async_prototype = async_prototype.replace(
            f"def {method.name}", f"def {method.name}_async", 1)
        on_executor_prototype = async_prototype.replace(
            f"def {method.name}", f"def _{method.name}_on_executor__", 1)
        result_values = [
            f"self._import_returned_capability(response.{field.name}, "
            f"{interface_library(field.type.as_dict(), library)!r}, {field.type.name!r})"
            f" if response._has({field.name!r}) else None"
            if field.type.kind == "interface" else f"response.{field.name}"
            for field in method.results
        ]
        if not result_values:
            result_return = "return None"
        elif len(result_values) == 1:
            result_return = f"return {result_values[0]}"
        else:
            result_return = f"return ({', '.join(result_values)})"
        if any(field.type.kind == "interface" for field in method.params):
            wire_arguments = [
                f"{field.name!r}: _to_capnp_value({field.name})"
                for field in method.params if field.type.kind != "interface"
            ]
            wire_setup = ["wire_arguments = {" + ", ".join(wire_arguments) + "}"]
            wire_setup.append(
                f"wire_fields = client.schema.methods_inherited[{method.name!r}].param_type.fields")
            for field in method.params:
                if field.type.kind == "interface":
                    owner = interface_library(field.type.as_dict(), library)
                    wire_setup.extend((
                        f"if {field.name} is not None:",
                        f"    wire_arguments[{field.name!r}] = export_capability("
                        f"{field.name}, {owner!r}, {field.type.name!r}, self._logger, "
                        f"wire_schema=wire_fields[{field.name!r}].schema)",
                    ))
            parameter_setup = "\n        ".join(wire_setup)
            params_call_backend = "**wire_arguments"
        else:
            parameter_setup = ""
        methods_str += f'''
    {prototype}:
        if self._component_call_executor is None:
            if self._caller_loop is not None:
                raise RuntimeError("Use {method.name}_async for a client owned by an asyncio loop.")
            raise RuntimeError(
                "Client is not connected. Call connect_adapter_client__() first.")
        return self._component_call_executor.call(
            self._{method.name}_on_executor__({params_call}))

    async {public_async_prototype}:
        if self._component_call_executor is None:
            if self._caller_loop is not None:
                if asyncio.get_running_loop() is not self._caller_loop:
                    if self._returned_capability is None:
                        raise RuntimeError("Use the asyncio loop that owns this component client.")
                    return await asyncio.wrap_future(
                        CallbackExecutor(self._caller_loop).submit(
                            self._{method.name}_on_executor__({params_call})))
                return await self._{method.name}_on_executor__({params_call})
            raise RuntimeError(
                "Client is not connected. Call connect_adapter_client__() first.")
        executor = self._component_call_executor
        # Only async callers on the connection loop can skip the handoff.
        if isinstance(executor, ComponentCallExecutor) and executor.owns_current_loop():
            return await self._{method.name}_on_executor__({params_call})
        return await asyncio.wrap_future(
            executor.submit(self._{method.name}_on_executor__({params_call})))

    async {on_executor_prototype}:
        client = self._wire_client()
        if client is None:
            raise RuntimeError("Client is not configured. Please call configure_adapter_client__() first.")
        self._logger.debug(
            f"Calling component: component={{self._adapter_client_info.name!r}}, "
            f"method='{method.name}'.")
        {parameter_setup}
        response = await client.{method.name}({params_call_backend})
        self._logger.debug(
            f"Component call completed: component={{self._adapter_client_info.name!r}}, "
            f"method='{method.name}'.")
        {result_return}
'''

    return methods_str, type_aliases, imports


def generate_python_lifecycle_state_codec(description: PluginTypeInfo) -> str:
    """Bridge a generic RPC envelope to the plugin's declared lifecycle-state type."""
    state = description.info.get("LifecycleState")
    if state is None:
        return '''def decode_lifecycle_state__(self, schema_id, payload):
        if schema_id:
            return CallbackResult.failure("This plugin does not accept lifecycle state"), None
        return CallbackResult(), None

    def encode_lifecycle_state__(self, state, wire):
        if state is not None:
            return CallbackResult.failure("This plugin does not accept lifecycle state")
        wire.schemaId = 0
        return CallbackResult()'''

    state_name = state["Name"]
    schema_id = state["SchemaId"]
    display_name = state.get("CapnpTypeDisplayName", "")
    state_library = display_name.split("/")[0] if "/" in display_name else description.info["Library"]
    return f'''def _lifecycle_state_schema__(self):
        return capnp_schema.get_struct_class("{state_library}", "{state_name}")

    def decode_lifecycle_state__(self, schema_id, payload):
        if not schema_id:
            return CallbackResult(), None
        if int(schema_id) != int({schema_id}):
            return CallbackResult.failure("Unexpected lifecycle state schema ID"), None
        reader = payload.as_struct(self._lifecycle_state_schema__())
        return CallbackResult(), {state_name}(**reader.to_dict())

    def encode_lifecycle_state__(self, state, wire):
        if state is None:
            wire.schemaId = 0
            return CallbackResult()
        if not isinstance(state, {state_name}):
            return CallbackResult.failure("Unexpected lifecycle state type")
        wire.schemaId = int({schema_id})
        wire.payload.as_struct(self._lifecycle_state_schema__()).from_dict(
            capnp_schema.to_capnp_value(state))
        return CallbackResult()'''


def generate_plugin_adapter_client(
        description: PluginTypeInfo, scaffolded_file_path: Path) -> None:
    """Generate a Python class for the plugin adapter client based on the description."""
    class_name = description.info["ClassName"]
    plugin_type_name = description.info["PluginTypeName"]
    lib_name = description.info["Library"]
    imports = []
    methods_str, type_aliases, imports = \
        create_adapter_client_methods_string_with_type_alisases_and_imports(
            description, imports)
    state = description.info.get("LifecycleState")
    activation_argument = ""
    failure = 'CallbackResult.failure("Remote lifecycle callbacks must be invoked through the runtime")'
    if state is not None:
        state_name = parse_field_type(state, lib_name, imports)
        activation_argument = f", state: {state_name} | None = None"
    lifecycle_codec = generate_python_lifecycle_state_codec(description)
    type_aliases_str = "\n    ".join(type_aliases) if type_aliases else ""
    schema_file = (description.register_data.registry_plugin_type_file
                   if description.register_data else description.info["SourceFile"])
    file_name = schema_relative_path(schema_file, lib_name).as_posix()
    imports_str = "\n".join(imports)

    content = f'''
from __future__ import annotations

from typing import List, Dict, Any, Tuple
import capnp
import rpp_py.capnp_schema as capnp_schema
from rpp_py.rpp_runtime_client_context import RppRuntimeClientContext
from rpp_py.component_call_executor import ComponentCallExecutor
from rpp_py.adapter_info import AdapterClientParams, AdapterClientInfo
from rpp_py.interface_capability import CallbackExecutor, export_capability, import_capability
from rpp_py.logger import RppLogger
from rpp_plugin_types.{lib_name}.{class_name} import {class_name}
from rpp_py.plugin_runtime import RuntimeConstants
from rpp_py.lifecycle import CallbackResult
import asyncio
{imports_str}

def _to_capnp_value(value):
    return capnp_schema.to_capnp_value(value, convert_readers=True)

class {class_name}_AdapterClient({class_name}):
    {type_aliases_str}

    def on_configure(self, context) -> CallbackResult:
        return {failure}

    def on_cleanup(self) -> CallbackResult:
        return {failure}

    def on_activate(self{activation_argument}) -> CallbackResult:
        return {failure}

    def on_deactivate(self) -> CallbackResult:
        return {failure}

    def __init__(self, logger: RppLogger | None = None):
        self._adapter_client_params: AdapterClientParams = None
        self._logger = logger
        self._client = None
        self._runtime = None
        self._component_call_executor = None
        self._owned_component_call_executor = None
        self._runtime_client_context = None
        self._owns_runtime_client_context = False
        self._caller_loop = None
        self._returned_capability = None

    def configure_adapter_client__(self, adapter_client_params: AdapterClientParams):
        self._adapter_client_params = adapter_client_params
        self._adapter_client_info = AdapterClientInfo()
        self._adapter_client_info.plugin_name = adapter_client_params.plugin_name
        self._adapter_client_info.name = adapter_client_params.name \\
            if adapter_client_params.name else \\
                f"{{adapter_client_params.plugin_name}}_adapter_client"
        self._adapter_client_info.connection_name = adapter_client_params.connection_name \\
            if adapter_client_params.connection_name else \\
                f"{{adapter_client_params.plugin_name}}_connection"
        if self._logger is None:
            self._logger = RppLogger(self._adapter_client_info.name)

    def connect_adapter_client__(
            self, context: RppRuntimeClientContext, executor=None):
        if self._adapter_client_params is None:
            raise RuntimeError("Adapter client params is not configured. Please call configure_adapter_client__() first.")
        owns_runtime_client_context = executor is None
        owned_executor = None
        if owns_runtime_client_context:
            if context.is_started:
                raise RuntimeError(
                    "An adapter-owned executor requires an unstarted runtime context.")
            owned_executor = ComponentCallExecutor()
            owned_executor.start()
            executor = owned_executor

        self._configure_adapter_client_connection__(
            context, executor, owns_runtime_client_context, owned_executor)
        try:
            return executor.call(self._connect_adapter_client_on_executor__())
        except Exception:
            try:
                executor.call(self._disconnect_adapter_client_on_executor__())
            finally:
                if owned_executor is not None:
                    owned_executor.stop()
            raise

    async def _connect_adapter_client_with_executor__(
            self, context: RppRuntimeClientContext, executor):
        if self._adapter_client_params is None:
            raise RuntimeError("Adapter client params is not configured. Please call configure_adapter_client__() first.")
        self._configure_adapter_client_connection__(
            context, executor, False, None)
        return await self._connect_adapter_client_on_executor__()

    async def connect_adapter_client_async(self, context: RppRuntimeClientContext):
        if self._adapter_client_params is None:
            raise RuntimeError("Configure adapter client parameters before connecting.")
        self._configure_adapter_client_connection__(context, None, not context.is_started, None)
        self._caller_loop = asyncio.get_running_loop()
        try:
            return await self._connect_adapter_client_on_executor__()
        except Exception:
            try:
                await self._disconnect_adapter_client_on_executor__()
            except Exception as error:
                self._logger.error(f"Async component connection rollback failed: {{error!r}}")
            raise

    async def disconnect_adapter_client_async(self):
        if self._caller_loop is None:
            raise RuntimeError("This component client is not owned by the calling asyncio loop.")
        if asyncio.get_running_loop() is not self._caller_loop:
            raise RuntimeError("Use the asyncio loop that owns this component client.")
        await self._disconnect_adapter_client_on_executor__()

    def _configure_adapter_client_connection__(
            self, context: RppRuntimeClientContext, executor,
            owns_runtime_client_context: bool, owned_executor):
        self._runtime_client_context = context
        self._component_call_executor = executor
        self._owns_runtime_client_context = owns_runtime_client_context
        self._owned_component_call_executor = owned_executor
        self._caller_loop = None

    async def _connect_adapter_client_on_executor__(self):
        if self._owns_runtime_client_context:
            connected, error = await self._runtime_client_context.start()
            if not connected:
                raise RuntimeError("Failed to connect adapter client runtime.") from error
        self._runtime = self._runtime_client_context.get_runtime()

        runtime_class = RuntimeConstants.get_capnp_schema().PluginRuntime
        self._runtime_client = self._runtime_client_context.get_client().cast_as(runtime_class)
        interface_class = capnp_schema.get_client_class("{plugin_type_name}", "{file_name}")
        try:
            capability = await self._runtime_client.getComponentCapability(
                self._adapter_client_info.connection_name)
            # Cap'n Proto represents an ``AnyPointer`` capability result as a
            # dynamic object reader. Convert that reader to the concrete
            # interface first; ``cast_as()`` is only available once it is a
            # capability client.
            self._client = capability.pluginRef.as_interface(interface_class)
        except capnp.KjException:
            # Standalone adapter servers expose the typed capability as their
            # bootstrap interface; component hosts expose PluginRuntime.
            self._logger.warning(
                "Runtime capability request failed; using direct adapter client.")
            self._runtime_client = None
            self._client = self._runtime_client_context.get_client().cast_as(
                interface_class)
        return True

    def disconnect_adapter_client__(self):
        if self._caller_loop is not None:
            raise RuntimeError("Use disconnect_adapter_client_async for an asyncio-owned client.")
        executor = self._component_call_executor
        if executor is None:
            return
        owned_executor = self._owned_component_call_executor
        try:
            executor.call(self._disconnect_adapter_client_on_executor__())
        finally:
            if owned_executor is not None:
                owned_executor.stop()

    async def _disconnect_adapter_client_on_executor__(self):
        if self._returned_capability is not None:
            self._returned_capability.close()
            self._returned_capability = None
        self._adapter_client_params = None
        self._client = None
        self._runtime = None
        self._component_call_executor = None
        if self._owns_runtime_client_context and \\
                self._runtime_client_context is not None:
            await self._runtime_client_context.stop()
        self._runtime_client_context = None
        self._owns_runtime_client_context = False
        self._owned_component_call_executor = None
        self._caller_loop = None


    {lifecycle_codec}

    def _wire_client(self):
        if self._returned_capability is not None:
            return self._returned_capability.get()
        return self._client

    def _attach_wire_capability(self, lease, executor, loop):
        self._returned_capability = lease
        self._component_call_executor = executor
        self._caller_loop = loop

    def _borrow_wire_capability(self):
        if self._returned_capability is not None:
            return self._returned_capability.borrow()
        if (self._runtime_client_context is not None
                and asyncio.get_running_loop() is self._runtime_client_context._loop):
            return self._client
        return None

    def _import_returned_capability(self, wire_client, library, interface):
        if self._returned_capability is not None:
            lease = self._returned_capability.retain_related(wire_client)
        else:
            lease = self._runtime_client_context.retain_returned_capability(wire_client)
        return import_capability(lease, library, interface, logger=self._logger,
                                 executor=self._component_call_executor, loop=self._caller_loop)

    {methods_str}
'''

    name = Path(scaffolded_file_path).stem
    adapter_client_file_path = scaffolded_file_path.parent / f"{name}_AdapterClient.py"

    adapter_client_file_path.write_text(content, encoding="utf-8")
    return adapter_client_file_path

def generate_plugin_adapter_server(description: PluginTypeInfo, scaffolded_file_path: Path) -> None:
    """Generate a Python class for the plugin adapter server based on the description."""
    class_name = description.info["ClassName"]
    plugin_type_name = description.info["PluginTypeName"]
    lib_name = description.info["Library"]
    imports = []
    methods_str, type_aliases, imports = \
        create_adapter_server_methods_string_with_type_alisases_and_imports(description, imports)
    if description.info.get("LifecycleState") is not None:
        parse_field_type(description.info["LifecycleState"], lib_name, imports)
    lifecycle_codec = generate_python_lifecycle_state_codec(description)
    type_aliases_str = "\n    ".join(type_aliases) if type_aliases else ""
    schema_file = (description.register_data.registry_plugin_type_file
                   if description.register_data else description.info["SourceFile"])
    file_name = schema_relative_path(schema_file, lib_name).as_posix()
    imports_str = "\n".join(imports)
    capability_init = ""
    capability_methods = ""
    capability_stop = ""
    if description.has_interface_inputs():
        capability_init = "        self._capability_inputs = CapabilityScope()"
        capability_stop = "        self._capability_inputs.clear()"
        capability_methods = """
    def _import_input_capability(self, wire, library, interface):
        executor = CallbackExecutor(asyncio.get_running_loop())
        return import_capability(self._capability_inputs.retain(wire), library, interface,
                                 logger=self._logger, executor=executor)

"""

    content = f'''
from __future__ import annotations

from typing import List, Dict, Any, Tuple
{imports_str}
import capnp
import rpp_py.capnp_schema as capnp_schema
import asyncio
import inspect
from rpp_py.capnp_runtime import CapnpRuntime
from rpp_py.context import ComponentContext
from rpp_py.adapter_info import AdapterServerParams, AdapterServerInfo
from rpp_py.interface_capability import (
    CallbackExecutor, export_capability, import_capability, invoke_capability_provider,
)
from rpp_py.rpp_runtime_client_context import CapabilityScope
from rpp_py.logger import RppLogger
from rpp_py.lifecycle import CallbackResult
from rpp_plugin_types.{lib_name}.{class_name} import {class_name}

class {class_name}_AdapterServer(capnp_schema.get_server_class("{plugin_type_name}", "{file_name}")):
    {type_aliases_str}

    def __init__(self, logger: RppLogger | None = None):
        super().__init__()
        self._adapter_server_params: AdapterServerParams = None
        self._logger = logger
        self._backend : {class_name} = None
        self._asyncio_server = None
        self._rpc_server = None
        self.is_running = False
        self._runtime = None
        self._adapter_server_info = AdapterServerInfo()
        self._adapter_server_info.plugin_type = "{plugin_type_name}"
        self._adapter_server_info.created_at = ""
        self._exported_reference = False
        self._capability_calls = asyncio.Lock()
{capability_init}

    def configure_adapter_server__(self, adapter_server_params: AdapterServerParams):
        self._adapter_server_params = adapter_server_params
        self._adapter_server_info.plugin_name = adapter_server_params.plugin_name
        self._adapter_server_info.name = adapter_server_params.name \\
            if adapter_server_params.name else \\
                f"{{adapter_server_params.plugin_name}}_adapter_server"
        self._adapter_server_info.connection_name = adapter_server_params.connection_name \\
            if adapter_server_params.connection_name else \\
                f"{{adapter_server_params.plugin_name}}_connection"
        self._backend = adapter_server_params.backend
        if self._logger is None:
            self._logger = RppLogger(self._adapter_server_info.name)

    def create_capability_adapter_server__(self, *, exported_reference=False):
        self._exported_reference = exported_reference
        return self

    async def _invoke_capability_backend(self, method, /, **kwargs):
        async with self._capability_calls:
            return await invoke_capability_provider(self._backend, method, True, **kwargs)

    async def handle_connection_adapter_server__(self, stream):
        self._rpc_server = capnp.TwoPartyServer(stream, bootstrap=self)
        await self._rpc_server.on_disconnect()

    async def start_adapter_server__(self, runtime: CapnpRuntime, host: str, port: int):
        self._runtime = runtime
        if self._adapter_server_params is None:
            raise RuntimeError("Adapter server params are not configured. " \\
                + "Please call configure_adapter_server__() first.")

        self._asyncio_server = await capnp.AsyncIoStream.create_server( \\
                self.handle_connection_adapter_server__, host, port)
        self.is_running = True


    async def stop_adapter_server__(self):
{capability_stop}
        if self._asyncio_server:
            self._asyncio_server.close()
            await self._asyncio_server.wait_closed()
        self._asyncio_server = None
        self._rpc_server = None
        self._runtime = None
        self.is_running = False

    def get_info_adapter_server__(self) -> AdapterServerInfo:
        return self._adapter_server_info

    {lifecycle_codec}

{capability_methods}

    {methods_str}
'''

    name = Path(scaffolded_file_path).stem
    adapter_server_file_path = scaffolded_file_path.parent / f"{name}_AdapterServer.py"

    adapter_server_file_path.write_text(content, encoding="utf-8")
    return adapter_server_file_path


def generate_plugin_class(description: PluginTypeInfo, output_path: Path) -> None:
    class_name = description.info["ClassName"]
    imports = []
    methods_str, type_aliases, imports = \
        create_plugin_methods_string_with_type_alisases_and_imports(description, imports)
    lifecycle_methods = ""
    state = description.info.get("LifecycleState")
    if state is not None:
        state_name = parse_field_type(state, description.info["Library"], imports)
        lifecycle_methods = f'''
    HANDOVER_STATE_TYPE = {state_name}

    # The application constructs this state before activation.
    def on_activate(self, state: {state_name} | None = None) -> CallbackResult:
        raise NotImplementedError("Implement activation for this stateful plugin type.")

    def on_deactivate(self) -> CallbackResult:
        raise NotImplementedError("Implement deactivation for this stateful plugin type.")
'''
    type_aliases_str = "\n    ".join(type_aliases) if type_aliases else ""
    imports_str = "\n".join(imports)
    content = f'''
from __future__ import annotations

from typing import List, Dict, Any, Tuple
from rpp_py.plugin import Plugin
from rpp_py.context import ComponentContext
from rpp_py.lifecycle import CallbackResult
import inspect
{imports_str}

class {class_name}(Plugin):

    {type_aliases_str}

    {methods_str}
{lifecycle_methods}

    def on_configure(self, context: ComponentContext) -> CallbackResult:
        return CallbackResult()
'''

    lib_name = description.info["Library"]
    if output_path.is_dir():
        file_path = output_path / "python" / "rpp_plugin_types" / lib_name / f"{class_name}.py"
    else:
        file_path = output_path

    if not file_path.parent.exists():
        file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(content, encoding="utf-8")
    return file_path, class_name


def scaffold_python_from_capnp(description: PluginTypeInfo,
        output_path: Path, only_stubs: bool = False) -> None:

    generate_structs(description, output_path)

    if only_stubs:
        for interface in description.parse_data.interfaces.values():
            # A capability type may be imported by another schema even when
            # this file does not register it as a plugin.
            capability = describe_capability_interface(description, interface)
            file_path, class_name = generate_plugin_class(capability, output_path)
            generate_plugin_adapter_server(capability, file_path)
            generate_plugin_adapter_client(capability, file_path)
            update_init_file(file_path.parent, class_name)
        return

    file_path, class_name = generate_plugin_class(description, output_path)
    generate_plugin_adapter_server(description, file_path)
    generate_plugin_adapter_client(description, file_path)
    update_init_file(file_path.parent, class_name)
