from __future__ import annotations

from importlib.util import find_spec
from pathlib import Path
from rpp_common.logger import RppLogger
import shutil
from typing import Any, Dict, Iterable, List, Optional
import os

import rpp_common

from rpp_plugin_registrator.plugin_descriptors.core import (
    ParsePluginTypeData,
    PluginTypeInfo,
    PluginTypeValidationResult, \
    apply_library_context_to_plugin_type,
    plugin_id_from_name
)
from rpp_plugin_registrator.plugin_registrator.dispatch import generate_plugin_type_interface
from rpp_plugin_registrator.plugin_validators import validate_plugin_type as validate_plugin_type_dispatch
from rpp_plugin_registrator.plugin_registrator import register_plugin_type as register_plugin_type_dispatch
from rpp_plugin_registrator.plugin_registrator import unregister_plugin_type as unregister_plugin_type_dispatch
from rpp_plugin_registrator.plugin_scaffold import scaffold_plugin

from . import registry_config as rp
from .build_profiles import normalize_build_type
from .utils import load_json, load_json5, write_json
from .registry_config import (
    LIBRARY_MANIFEST_FILENAME,
    LIBRARY_PACKAGE_FILENAME,
    LIBRARY_PLUGINS_FILENAME,
    LIBRARY_PLUGIN_TYPES_KEY,
    LIBRARY_PLUGINS_KEY,
    LIBRARY_REGISTRATOR_VERSION_KEY,
)
from .payload_builders import (
    build_initialization_payload,
    build_library_manifest,
    build_library_manifest_plugin_type_entry,
    build_library_package,
    build_plugin_type_info_payload,
    build_registry_payload,
    build_registry_plugin_type_entry,
)
from .registrator_version import current_registrator_version
from .type_registration import TypeRegistrationBatch

SCAFFOLD_LANGUAGES = ["all"]
logger = RppLogger("rpp_plugin_registrator", use_native=True)

def reset_module() -> None:
    SCAFFOLD_LANGUAGES.clear()
    SCAFFOLD_LANGUAGES.extend(["all"])


def plugin_id_from_plugin_name(plugin_name: str) -> str:
    return plugin_id_from_name(plugin_name)

def default_registry_payload() -> Dict[str, Any]:
    return build_registry_payload(rp.SCHEMA_VERSION)


def load_registry() -> Dict[str, Any]:
    resolved_path = rp.get_app_registry_json_path()
    if not resolved_path.exists():
        return default_registry_payload()
    return load_json(resolved_path)

def library_exists(library_name: str) -> bool:
    libraries_path = rp.get_app_libraries_path()
    library_path = libraries_path / library_name
    if library_path.exists() and library_path.is_dir():
        return True
    library_path_json = f"{library_path}.json"
    if Path(library_path_json).exists():
        return True
    return False


def get_rpp_paths() -> Dict[str, Path]:
    return rp.get_rpp_paths()


def _resolve_common_plugins_dir() -> Path:
    # Colcon installs rpp_common and the registrator into separate prefixes.
    bundled_plugins_dir = Path(rpp_common.__file__).resolve().parent / "plugin_types"
    for schema_name in ("anot.capnp", "msgs.capnp"):
        schema_path = bundled_plugins_dir / schema_name
        if not schema_path.is_file():
            raise ValueError(
                f"The installed rpp_common package is missing its bundled schema: '{schema_path}'"
            )
    return bundled_plugins_dir


def _bundled_plugin_type_sources(common_plugins_dir: Optional[Path] = None) -> dict[str, list[Path]]:
    if common_plugins_dir is not None:
        directory = Path(common_plugins_dir).expanduser().resolve()
        if not directory.is_dir():
            raise ValueError(f"Common plugins directory does not exist or is not a directory: '{directory}'")
        sources = {}
        for source in sorted(directory.rglob("*.capnp")):
            sources.setdefault(source.parent.name, []).append(source)
        return sources

    sources = {"rpp_common": sorted(_resolve_common_plugins_dir().glob("*.capnp"))}
    testing = find_spec("rpp_testing")
    if testing is not None and testing.submodule_search_locations:
        for package in testing.submodule_search_locations:
            schemas = sorted((Path(package) / "plugin_types").glob("*.capnp"))
            if schemas:
                sources["rpp_testing"] = schemas
                break
    return sources


def _ensure_default_library(paths: Dict[str, Path], library_name: str) -> Path:
    library_path = paths["libraries"] / library_name
    library_path.mkdir(parents=True, exist_ok=True)

    package_path = library_path / LIBRARY_PACKAGE_FILENAME
    if not package_path.exists():
        write_json(package_path, build_library_package(library_name))

    plugins_path = library_path / LIBRARY_PLUGINS_FILENAME
    if not plugins_path.exists():
        write_json(
            plugins_path,
            {
                LIBRARY_PLUGINS_KEY: [],
                LIBRARY_PLUGIN_TYPES_KEY: [],
            },
        )

    manifest_path = rp.get_app_library_manifest_path_json(library_name)
    if not manifest_path.exists():
        write_json(manifest_path, build_library_manifest(library_name), indent=2, sort_keys=False)

    return library_path


def copy_bundled_plugin_types(library_path: Path, source_files: Iterable[Path]) -> List[Path]:
    """Give a standalone bundled library its own schemas and source declarations."""
    plugin_types_path = library_path / "plugin_types"
    plugin_types_path.mkdir(parents=True, exist_ok=True)
    copied_sources = []
    for source_file in source_files:
        destination = plugin_types_path / source_file.name
        shutil.copy2(source_file, destination)
        copied_sources.append(destination)

    plugins_path = library_path / LIBRARY_PLUGINS_FILENAME
    plugins = load_json5(plugins_path)
    plugins[LIBRARY_PLUGIN_TYPES_KEY] = [
        {"Path": source.relative_to(library_path).as_posix()}
        for source in copied_sources
    ]
    write_json(plugins_path, plugins, indent=2, sort_keys=False)
    return copied_sources


def _initialize_common_plugins(paths: Dict[str, Path],
        common_plugins_dir: Optional[Path],
        init_anot_only: bool,
        override: bool) -> tuple[list[dict[str, Any]], list[str]]:
    priority_files = ["anot.capnp", "msgs.capnp"]
    def sort_key(file_path: Path) -> int:
        if file_path.name in priority_files:
            return priority_files.index(file_path.name)
        return len(priority_files) + 1


    common_plugin_names = os.getenv("RPP_WHITELIST_PLUGIN_TYPES", None)
    whitelist_plugin_types = common_plugin_names.split(";") if common_plugin_names else None
    whitelist_plugin_types = [name.strip() for name in whitelist_plugin_types] if whitelist_plugin_types else None

    source_files = []
    sources_by_library = {}
    bundled_sources = (
        (library_name, source_file)
        for library_name, sources in _bundled_plugin_type_sources(common_plugins_dir).items()
        for source_file in sources
    )
    for library_name, source_file in sorted(bundled_sources, key=lambda source: sort_key(source[1])):
        source_files.append((library_name, source_file))
        sources_by_library.setdefault(library_name, []).append(source_file)
        if init_anot_only and source_file.name == "anot.capnp":
            break

    # Copy all schemas before parsing so local imports resolve within each library.
    copied_sources = {}
    for library_name, bundled_sources in sources_by_library.items():
        library_path = _ensure_default_library(paths, library_name)
        for source_file in copy_bundled_plugin_types(library_path, bundled_sources):
            copied_sources[(library_name, source_file.name)] = source_file

    initialized_plugin_types = []
    for library_name, source_file in source_files:
        local_source = copied_sources[(library_name, source_file.name)]
        types = register_plugin_type_from_source(local_source,
                library_name, whitelist_plugins=whitelist_plugin_types,
                override=override)
        initialized_plugin_types.extend(types)
    return initialized_plugin_types, list(sources_by_library)


def scaffold_and_generate_from_description(description: PluginTypeInfo, only_stubs: bool = False, *,
                                           compile_cpp: bool = True) -> None:
    class_name = description.info.get("ClassName")
    lib_name = description.info.get("Library")
    if not class_name or not lib_name:
        raise ValueError(
            "Description must include 'ClassName', and 'Library' fields."
        )
    languages = SCAFFOLD_LANGUAGES
    scaffold_plugin(description, rp.get_app_interfaces_path(), languages, only_stubs=only_stubs)
    if not only_stubs:
        generate_plugin_type_interface(description, languages, compile_cpp=compile_cpp)

def ensure_rpp_layout(
        common_plugins_dir: Optional[Path] = None,
        override_initialization: bool = False,
        init_anot_only: bool = False,
) -> List[Any]:
    paths = get_rpp_paths()
    paths["home"].mkdir(parents=True, exist_ok=True)
    paths["descriptions"].mkdir(parents=True, exist_ok=True)
    paths["interfaces"].mkdir(parents=True, exist_ok=True)
    paths["registry"].mkdir(parents=True, exist_ok=True)
    paths["libraries"].mkdir(parents=True, exist_ok=True)

    init_marker_path = paths["home"] / rp.INITIALIZED_MARKER_FILENAME
    if init_marker_path.exists() and not override_initialization:
        return []

    if override_initialization:
        if init_marker_path.exists():
            init_marker_path.unlink()
        # TODO: LETS SEE HOW IT BEHAVES WITHOUT DELETEIND
        for path in [paths["descriptions"], paths["interfaces"], paths["registry"], paths["libraries"]]:
            if path.exists() and path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            if path.exists() and path.is_file():
                path.unlink()
            path.mkdir(parents=True, exist_ok=True)

    print(f"Initializing RPP home at: {paths['home']}. This may take a while...")

    initialized_plugins, initialized_libraries = _initialize_common_plugins(paths,
        common_plugins_dir,
        init_anot_only=init_anot_only,
        override=override_initialization)

    # Complete library registration before marking initialization successful,
    # including when called directly by the init-home CLI.
    # Supporting schemas initialize libraries even without plugin interfaces.
    manifests = {name: load_json(rp.get_app_library_manifest_path_json(name))
                 for name in initialized_libraries}
    for plugin_type in initialized_plugins:
        library_name = plugin_type["Library"]
        manifests[library_name].setdefault(LIBRARY_PLUGIN_TYPES_KEY, {})[
            plugin_type["PluginTypeName"]
        ] = build_library_manifest_plugin_type_entry(plugin_type)
    for library_name, manifest in manifests.items():
        manifest[LIBRARY_REGISTRATOR_VERSION_KEY] = current_registrator_version()
        write_json(rp.get_app_library_manifest_path_json(library_name),
            manifest, indent=4, sort_keys=False)

    plugins_list_str = [plugin["PluginTypeName"] for plugin in initialized_plugins]
    init_payload = build_initialization_payload(rp.SCHEMA_VERSION, plugins_list_str)
    write_json(init_marker_path, init_payload)
    return initialized_plugins


def get_plugin_types_ids() -> List[str]:
    registry = load_registry()
    return list(registry.get(LIBRARY_PLUGIN_TYPES_KEY, {}).keys())


def get_plugin_types() -> Dict[str, Any]:
    registry = load_registry()
    return registry.get(LIBRARY_PLUGIN_TYPES_KEY, {})


def get_plugins() -> Dict[str, Any]:
    registry = load_registry()
    return registry.get(LIBRARY_PLUGINS_KEY, {})


def validate_unique_plugin_id(requested_id: str, plugins: Dict[str, Any]) -> bool:
    if requested_id in plugins:
        return False
    return True

def register_plugin_type(
        desc: PluginTypeInfo, registry: dict[str, Any], *,
        type_builds: TypeRegistrationBatch | None = None) -> dict[str, Any]:

    info = desc.info
    library = info.get("Library")
    if not library:
        raise ValueError("Description does not include Plugin.Library")

    source_file = info["SourceFile"]
    if not source_file:
        raise ValueError("Description does not include Plugin.SourceFile")

    registry_id = info.get("PluginTypeName")
    if not registry_id:
        raise ValueError("Description does not include Plugin.PluginTypeName")

    plugins = registry.setdefault(LIBRARY_PLUGIN_TYPES_KEY, {})

    build_type = normalize_build_type(desc.build_type or rp.get_setting("BUILD_TYPE"))
    desc.build_type = build_type
    logger.info("Registering plugin type %s (%s)", registry_id, build_type)
    register_result = register_plugin_type_dispatch(desc)
    if not register_result.success:
        raise ValueError(f"Plugin registration failed: {register_result.message}")
    desc.register_data = register_result.register_data
    scaffold_and_generate_from_description(desc, compile_cpp=type_builds is None)

    entry = {**desc.info, "BuildType": build_type}
    if desc.validation_data:
        entry = {**entry, **desc.validation_data.as_dict()}
    if desc.register_data:
        entry = {**entry, **desc.register_data.as_dict()}

    def publish():
        plugin_type_path = rp.get_app_registry_plugin_type_json_path(registry_id)
        write_json(plugin_type_path, entry, indent=2, sort_keys=False)
        plugins[registry_id] = build_registry_plugin_type_entry(entry)
        logger.info("Registered plugin type %s (%s)", registry_id, build_type)

    if type_builds is None:
        publish()
    else:
        needs_cpp = "cpp" in SCAFFOLD_LANGUAGES or "all" in SCAFFOLD_LANGUAGES
        type_builds.add(desc, publish, compile_cpp=needs_cpp)
        # Reserve names for later validation without publishing an unfinished type.
        plugins[registry_id] = build_registry_plugin_type_entry(entry)
    return entry


def register_plugin_type_supporting_file(source_file: Path,
        library: str, parse_data: ParsePluginTypeData) -> None:
    data = PluginTypeInfo(
        info={
            "SourceFile": str(source_file),
            "SourceLanguage": "capnp",
            "Library": library,
            "ClassName": source_file.stem,
            "IsSupportingFile": True,
        },
        register_data=None,
        parse_data=parse_data,
        validation_data=None,
    )
    register_data_result = register_plugin_type_dispatch(data, override=True)
    if not register_data_result.success:
        raise ValueError(f"Failed to register plugin type from file '{source_file}': {register_data_result.message}")
    data.register_data = register_data_result.register_data
    scaffold_and_generate_from_description(data, only_stubs=True)

def register_plugin_type_from_source(source_file: Path,
        library: str, whitelist_plugins: List[str] | None = None,
        override: bool = False, *, build_type: str | None = None,
        type_builds: TypeRegistrationBatch | None = None) -> list[dict[str, Any]]:

    """Register a plugin type from a source file and return the registered plugin type information.
    Args:
        source_file (Path): Path to the plugin type source file.
        library (str): Name of the library to which the plugin type belongs.
        whitelist_plugins (List[str], optional): List of plugin type names to register.
            If provided, only plugin types in this list will be registered. Defaults to None.
            Otherwise, all plugin types in the source file will be registered.
        build_type: Override the recorded build profile for every type in the file.
    Returns:
        list[dict[str, Any]]: The registered plugin type information.
    Raises:"""

    from rpp_plugin_registrator.plugin_descriptors import parse_plugin_type_file

    if not library_exists(library):
        raise ValueError(f"Library '{library}' does not exist.")

    source_path = Path(source_file).expanduser().resolve()
    parse_result = parse_plugin_type_file(source_path, plugin_id_override=None)
    if not parse_result.is_valid:
        raise ValueError(f"Failed to parse plugin type file '{source_path}': {parse_result.message}")
    ret_plugins = []

    registry = type_builds.registry if type_builds is not None else load_registry()
    plugin_types = registry.setdefault(LIBRARY_PLUGIN_TYPES_KEY, {})
    plugins_validated = []
    for plugin_desc in parse_result.data.plugins:
        interface = parse_result.data.interfaces.get(plugin_desc.interface_name)
        if not interface:
            raise ValueError(f"Interface '{plugin_desc.interface_name}' not found for plugin '{plugin_desc.plugin_type_name}' in file '{source_path}'.")


        if whitelist_plugins is not None \
                and f"{library}::{plugin_desc.plugin_name}" not in whitelist_plugins:
            continue  # Skip this plugin type if it's not in the whitelist

        info = build_plugin_type_info_payload(plugin_desc, interface, source_path)
        apply_library_context_to_plugin_type(info, library)

        selected_build_type = build_type
        if selected_build_type is None:
            # One schema can declare several types built with different profiles.
            type_name = info["PluginTypeName"]
            selected_build_type = plugin_types.get(type_name, {}).get("BuildType")
            if not selected_build_type:
                record_path = rp.get_app_registry_plugin_type_json_path(type_name)
                if record_path.is_file():
                    selected_build_type = load_json5(record_path).get("BuildType")

        # structs are autogenerated from register_plugin_type_supporting_file bellow
        plugin_type_info = PluginTypeInfo(
            info=info, parse_data=parse_result.data, build_type=selected_build_type)
        exists_ok = True if override else False
        validation_result = validate_plugin_type(plugin_type_info, plugin_types, exists_ok=exists_ok)
        if not validation_result.is_valid:
            raise ValueError(f"Validation failed for plugin type '{plugin_type_info.info.get('PluginTypeName')}': {validation_result.message}")

        plugin_type_info.validation_data = validation_result.validation_data
        plugins_validated.append(plugin_type_info)

    register_plugin_type_supporting_file(source_path, library, parse_result.data)
    for plugin_desc in plugins_validated:
        info = register_plugin_type(plugin_desc, registry=registry, type_builds=type_builds)
        ret_plugins.append(info)

    if type_builds is None:
        write_json(rp.get_app_registry_json_path(), registry)
    return ret_plugins


def unregister_plugin_type(plugin_name: str) -> bool:

    registry = load_json(rp.get_app_registry_json_path())
    plugin_types = registry.get(LIBRARY_PLUGIN_TYPES_KEY, {})
    if plugin_name not in plugin_types:
        return False

    entry = plugin_types[plugin_name]

    unregister_plugin_type_dispatch(entry)
    del plugin_types[plugin_name]
    write_json(rp.get_app_registry_json_path(), registry)
    return True


def validate_plugin_type(plugin_type_info: PluginTypeInfo,
        plugin_types: Dict[str, Any], exists_ok: bool = False) -> PluginTypeValidationResult:

    registry_id = plugin_type_info.info.get("PluginTypeName", "")
    if not exists_ok:
        ok = validate_unique_plugin_id(registry_id, plugin_types)
        if not ok:
            return PluginTypeValidationResult(
                is_valid=False,
                message=f"Plugin type '{registry_id}' is not unique in the registry.",
                validation_data=None
            )

    return validate_plugin_type_dispatch(plugin_type_info)

def list_registered_plugin_types() -> Dict[str, Any]:
    registry_path = rp.get_app_registry_json_path()
    if not registry_path.exists():
        return default_registry_payload()
    return load_json(registry_path)

__all__ = [
    "get_plugin_types_ids",
    "get_plugin_types",
    "load_registry",
    "ensure_rpp_layout",
    "register_plugin_type_from_source",
    "unregister_plugin_type",
    "list_registered_plugin_types",
]
