from __future__ import annotations

from typing import Any, Union
import json5
import os, sys
import shutil
import warnings
from pathlib import Path
from dataclasses import dataclass
from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed
from threading import Event, Lock
from time import monotonic
from rpp_plugin_registrator.build_profiles import normalize_build_type
from rpp_plugin_registrator.registration_order import schema_registration_order
from rpp_plugin_registrator.registration_progress import RegistrationProgress
from rpp_plugin_registrator.type_registration import TypeRegistrationBatch
from rpp_plugin_registrator.plugin_registrator.cpp import prepare_cpp_plugin
from rpp_common.helpers import restore_on_failure
from rpp_common.logger import RppLogger
import rpp_plugin_registrator.registry_config as rp
from rpp_plugin_registrator import plugin_type_registrator as ptyp_reg_api
from rpp_plugin_registrator import plugin_registrator as p_reg_api
from rpp_plugin_registrator.plugin_descriptors.core import PluginInfo, PluginTypeInfo, apply_library_context_to_plugin
from rpp_plugin_registrator.utils import to_pascal_case
from rpp_plugin_registrator.plugin_descriptors import parse_plugin_file
from rpp_plugin_registrator.plugin_descriptors import plugin_id_from_name as plugin_id_from_name_util
from rpp_plugin_registrator.plugin_validators import validate_plugin
from rpp_plugin_registrator.utils import import_module_from_path, load_json5, write_json
from rpp_plugin_registrator.supported_plugins_and_types import (
    get_supported_plugin_type_extensions,
    get_supported_plugin_extensions
)

from rpp_plugin_registrator.registry_config import (
    LIBRARY_MANIFEST_FILENAME,
    LIBRARY_PACKAGE_FILENAME,
    LIBRARY_PLUGINS_FILENAME,
    LIBRARY_PLUGIN_TYPES_KEY,
    LIBRARY_PLUGINS_KEY,
    LIBRARY_REGISTERED_VERSION_KEY,
    LIBRARY_REGISTRATOR_VERSION_KEY,
)
from rpp_plugin_registrator.payload_builders import (
    build_library_manifest,
    build_library_manifest_plugin_entry,
    build_library_manifest_plugin_type_entry,
    build_library_package,
    build_library_plugin_file_plugin_type_entry,
    build_plugin_info_payload,
)
from rpp_plugin_registrator.registrator_version import (
    current_registrator_version,
)
from rpp_plugin_registrator.library_registration_status import (
    compute_library_registration_status,
)

logger = RppLogger("rpp_plugin_registrator", use_native=True)

@dataclass
class LibraryHandle:
    path: Path
    name: str


class LibraryManager:
    """Manages plugin libraries, plugins and plugin types in the RPP environment."""

    rpp_home = None
    file_text_encoding = 'utf-8'

    def __init__(self, rpp_home: Path | None = None, source_libraries : bool = True,
            init_anot_only: bool = False, skip_layout_check: bool = False):
        self.rpp_home = Path(rpp_home).expanduser().resolve() if rpp_home is not None else rp.RPP_HOME
        rp.RPP_HOME = self.rpp_home

        rp.load_and_set_config(self)
        if not skip_layout_check:
            self._ensure_layout(init_anot_only=init_anot_only)
            if source_libraries:
                self._source_registered_libraries()

    @property
    def is_long_library_management(self):
        return False

    @staticmethod
    def _manifest_path(library_name):
        return rp.get_app_library_manifest_path_json(library_name)

    @staticmethod
    def _manifest_plugins(manifest_data):
        return manifest_data.get(LIBRARY_PLUGINS_KEY, {})

    @staticmethod
    def _manifest_plugin_types(manifest_data):
        return manifest_data.get(LIBRARY_PLUGIN_TYPES_KEY, {})

    @staticmethod
    def _package_path(library_path):
        return os.path.join(library_path, LIBRARY_PACKAGE_FILENAME)

    @staticmethod
    def _package_xml_path(library_path):
        return os.path.join(library_path, LIBRARY_PACKAGE_FILENAME.replace('.json', '.xml'))

    @staticmethod
    def _plugins_path(library_path):
        return os.path.join(library_path, LIBRARY_PLUGINS_FILENAME)

    @staticmethod
    def lib_name_from_path(library_path):
        return Path(library_path).name


    def _package_file_exists(self, library_path):
        return os.path.isfile(self._package_path(library_path)) \
            or os.path.isfile(self._package_xml_path(library_path))

    def _source_registered_libraries(self):
        library_autogen_path = rp.get_app_interfaces_path()
        python_autogen_path = library_autogen_path / "python"
        if not python_autogen_path.exists():
            python_autogen_path.mkdir(parents=True, exist_ok=True)
        abs_path = os.path.abspath(str(python_autogen_path))
        if abs_path not in sys.path:
            sys.path.insert(0, abs_path)


    # Plugin methods
    def parse_plugin_name(self, plugin_name):
        """Parse a plugin type name into library and name."""
        if "::" not in plugin_name:
            raise ValueError(f"Invalid plugin type name '{plugin_name}'. Expected format 'Library::TypeName'.")
        lib_name, type_name = plugin_name.split("::", 1)
        return lib_name, type_name

    @staticmethod
    def _canonical_plugin_name(plugin_name: str, library_name: str) -> str:
        """Return a plugin name in its registry-qualified form."""
        return plugin_name if "::" in plugin_name else f"{library_name}::{plugin_name}"

    @classmethod
    def _entry_plugin_name(cls, entry: dict[str, Any], library_name: str) -> str:
        """Return the canonical plugin name stored by a plugins.json entry."""
        name = entry.get("Name", "")
        if not isinstance(name, str) or not name:
            return ""
        return cls._canonical_plugin_name(name, library_name)

    def get_type_of_plugin(self, plugin_name):
        """Get the plugin type of a registered plugin."""
        lib_name, _ = self.parse_plugin_name(plugin_name)
        lib_path = self.get_library_path(lib_name)
        if lib_path is None:
            raise ValueError(f"Library '{lib_name}' does not exist.")
        manifest_file = self._manifest_path(lib_name)
        if not os.path.isfile(manifest_file):
            raise ValueError(f"Library at '{lib_path}' does not contain a valid {LIBRARY_MANIFEST_FILENAME} file")

    def ensure_library_structure(self, lib_path, lib_name):

        src_folder = os.path.join(lib_path, 'src')
        if not os.path.exists(src_folder):
            os.makedirs(src_folder)

        lib_folder = os.path.join(lib_path, lib_name)
        if not os.path.exists(lib_folder):
            os.makedirs(lib_folder)

        if not os.path.exists(self._plugins_path(lib_path)):
            plugins_txt = _PLUGINS_TEMPLATE.replace('{{library_name}}', lib_name)
            with open(self._plugins_path(lib_path), 'w',
                    encoding=self.file_text_encoding) as f:
                f.write(plugins_txt)

        if not self._package_file_exists(lib_path):
            lib_meta = build_library_package(lib_name)
            write_json(Path(self._package_path(lib_path)), lib_meta, indent=4, sort_keys=False)

        if not os.path.exists(self._manifest_path(lib_name)):
            manifest = build_library_manifest(lib_name)
            write_json(Path(self._manifest_path(lib_name)), manifest, indent=4, sort_keys=False)

    def _ensure_layout(self, init_anot_only: bool = False):
        """Ensure required directory structure exists."""
        ptyp_reg_api.ensure_rpp_layout(init_anot_only=init_anot_only)

    # Library Query Methods
    def get_available_plugins(self):
        """Get all available plugins from registered libraries."""
        reg = rp.get_app_libraries_path()
        fs = os.listdir(reg)
        plugins = {}
        for n in fs:
            if n in ['.', '..', 'slprj']:
                continue
            full_path = os.path.join(reg, n)
            manifest_file = None
            if os.path.isdir(full_path):
                name = self.lib_name_from_path(full_path)
                manifest_file = self._manifest_path(name)
            elif n.endswith('.json'):
                with open(full_path, 'r', encoding=self.file_text_encoding) as f:
                    s = json5.load(f)
                    lib = s['Path']
                    name = self.lib_name_from_path(lib)
                    manifest_file = self._manifest_path(name)
            if os.path.isfile(manifest_file):
                with open(manifest_file, 'r', encoding=self.file_text_encoding) as f:
                    data = json5.load(f)
                    registry = self._manifest_plugins(data)
                    pt_dict = {}
                    for v in registry.values():
                        plugin_type = v["PluginType"]
                        if plugin_type not in pt_dict:
                            pt_dict[plugin_type] = []
                        pt_dict[plugin_type].append(v)
                    plugins[data["Library"]] = pt_dict
        return plugins

    @staticmethod
    def _is_bare_library_name(lib_name):
        """A name without a path separator that does not start with a dot."""
        return isinstance(lib_name, str) and not lib_name.startswith('.') \
            and os.path.basename(lib_name) == lib_name

    def get_library_path(self, lib_name):
        """Get the path to a library by name."""
        if not self._is_bare_library_name(lib_name) \
                and self.is_valid_plugin_library(lib_name):
            return str(Path(lib_name).resolve())

        reg = rp.get_app_libraries_path()
        fs = os.listdir(str(reg.resolve()))

        for n in fs:
            if n in ['.', '..', 'slprj']:
                continue
            if not (n == lib_name or n == f"{lib_name}.json"):
                continue

            full_path = os.path.join(reg, n)
            if os.path.isdir(full_path):
                return full_path
            elif n.endswith('.json'):
                s = load_json5(Path(full_path))
                lib = s['Path']
                return lib
        if self.is_valid_plugin_library(lib_name):
            return str(Path(lib_name).resolve())
        return None


    def is_valid_plugin_library(self, path):
        """Check if a path is a valid plugin library."""
        if path is None:
            return False
        return self._package_file_exists(path) and \
            os.path.isfile(self._plugins_path(path))

    def list_plugin_libraries(self):
        """List all registered plugin libraries."""
        libs = []
        reg = rp.get_app_libraries_path()
        fs = os.listdir(reg)

        for n in fs:
            if n in ['.', '..', 'slprj']:
                continue
            full_path = os.path.join(reg, n)
            if os.path.isdir(full_path):
                if self.is_valid_plugin_library(full_path):
                    info = self.get_library_info(full_path, only_registered=True)
                    manifest = self.load_lib_manifest(full_path)
                    libs.append({
                        "Name": info['Library'],
                        "Type": "install",
                        "Path": full_path,
                        "Version": info['Version'],
                        LIBRARY_REGISTRATOR_VERSION_KEY: manifest.get(
                            LIBRARY_REGISTRATOR_VERSION_KEY),
                    })
            elif n.endswith('.json'):
                s = load_json5(Path(full_path))
                lib = s['Path']
                if os.path.isdir(lib) and self.is_valid_plugin_library(lib):
                    info = self.get_library_info(lib, only_registered=True)
                    manifest = self.load_lib_manifest(lib)
                    libs.append({
                        "Name": info['Library'],
                        "Type": "link",
                        "Path": lib,
                        "Version": info['Version'],
                        LIBRARY_REGISTRATOR_VERSION_KEY: manifest.get(
                            LIBRARY_REGISTRATOR_VERSION_KEY),
                    })
        return libs

    # Plugin File Methods
    def is_supported_plugin_file(self, plugin_file: Union[str, Path]) -> bool:
        """Check if a file is a supported plugin file."""
        plugin_file = str(plugin_file)
        supported_extensions = get_supported_plugin_extensions()
        ext = os.path.splitext(plugin_file)[1].lower()
        return ext in supported_extensions

    def is_supported_plugin_type_file(self, plugin_file: Union[str, Path]) -> bool:
        """Check if a file is a supported plugin type file."""
        plugin_file = str(plugin_file)
        supported_extensions = get_supported_plugin_type_extensions()
        ext = os.path.splitext(plugin_file)[1].lower()
        return ext in supported_extensions


    def get_plugin_info_from_file(self, plugin_file, desired_library,
            plugin_name=None, persist_compiled_files=False,
            declared_plugin_type: str | None = None) -> PluginInfo:
        """Get plugin information from a plugin file."""
        info = self._parse_plugin_info_from_file(plugin_file, plugin_name, declared_plugin_type)
        return self._validate_plugin_info(info, desired_library, persist_compiled_files)

    def _parse_plugin_info_from_file(self, plugin_file, plugin_name=None,
            declared_plugin_type=None) -> PluginInfo:
        parse_result = parse_plugin_file(plugin_file)

        if not parse_result.is_valid:
            raise ValueError(f"Failed to parse plugin file '{plugin_file}':\n{parse_result.message}")

        plugins = parse_result.data.plugins
        if len(plugins) == 0:
            raise ValueError(f"No plugin found in '{plugin_file}'.")

        if plugin_name is None:
            if len(plugins) != 1:
                raise ValueError(
                    f"Multiple plugins found in '{plugin_file}'. Please specify a plugin name."
                )
            desc = plugins[0]
        else:
            selector = plugin_name.split("::")[-1]
            matches = [
                desc for desc in plugins
                if desc.get("Plugin", {}).get("Name") in {plugin_name, selector}
                or desc.get("ClassName") in {plugin_name, selector}
            ]
            if len(matches) != 1:
                raise ValueError(f"Plugin '{plugin_name}' not found uniquely in '{plugin_file}'.")
            desc = matches[0]

        if declared_plugin_type is not None:
            desc = {**desc, "DeclaredPluginType": declared_plugin_type}

        return PluginInfo(info=desc)

    def _validate_plugin_info(self, plugin_info, desired_library, persist_compiled_files):
        """Validate the parsed request, retaining its per-registration build choice."""
        plugin_types = ptyp_reg_api.get_plugin_types()
        validation = validate_plugin(plugin_info,
                plugin_types=plugin_types,
                desired_library=desired_library,
                persist_compiled_files=persist_compiled_files
        )
        if not validation.is_valid:
            error_message = validation.message or "Unknown plugin validation error"
            raise ValueError(error_message)

        plugin_info.validation_data = validation.validation_data


        return plugin_info

    def plugin_id_from_name(self, plugin_name: str) -> str:
        return plugin_id_from_name_util(plugin_name)

    def get_plugin_class(self, plugin_path: str, class_name: str = None):
        """Get the plugin class from a plugin file."""
        if not os.path.exists(plugin_path):
            raise ValueError(f"Plugin path '{plugin_path}' does not exist.")

        if class_name is None:
            file_stem = os.path.splitext(os.path.basename(plugin_path))[0]
            class_name = to_pascal_case(file_stem)
        plugin_module = import_module_from_path(plugin_path)
        if hasattr(plugin_module, class_name):
            return getattr(plugin_module, class_name)

        raise ValueError(f"Plugin class '{class_name}' was not found in '{plugin_path}'.")

    def get_plugin_class_from_info(self, info):
        """Get plugin class from plugin info dictionary."""
        plugin_path = self.get_plugin_path_absolute(info["SourceFile"], info["Library"])
        class_name = info["ClassName"]
        return self.get_plugin_class(plugin_path, class_name)


    def get_plugin_components_from_lib(self, plugin_name, lib_name_or_path=None):
        info = self.get_plugin_info_from_lib(plugin_name, lib_name_or_path)
        return info.get("PluginMetadata", {}).get("Components", {})

    def get_plugin_parameters_from_lib(self, plugin_name, lib_name_or_path=None):
        info = self.get_plugin_info_from_lib(plugin_name, lib_name_or_path)
        return info.get("PluginMetadata", {}).get("Parameters", {})

    def get_plugin_path_absolute(self, plugin_path_relative_to_library: str, library: str) -> Path:
        lib_path = self.get_library_path(library)
        if not self.is_valid_plugin_library(lib_path):
            raise ValueError(f"Library '{library}' is not a valid library")

        return Path(lib_path) / plugin_path_relative_to_library


    def load_package_file(self, library_path):
        if os.path.isfile(self._package_path(library_path)):
            return load_json5(Path(self._package_path(library_path)))
        elif os.path.isfile(self._package_xml_path(library_path)):
            import xmltodict
            with open(self._package_xml_path(library_path), 'r', encoding='utf-8') as f:
                xml_content = f.read()
            return self._parse_package_xml(xmltodict.parse(xml_content))
        raise ValueError(f"Library at '{library_path}'"
            +   " does not contain a valid package file (JSON or XML).")

    # Library Info Methods
    def get_library_info(self, lib_name_or_path, only_registered=True):
        """Get library metadata information."""
        if only_registered:
            if not self._is_bare_library_name(lib_name_or_path) \
                    and self.is_valid_plugin_library(lib_name_or_path):
                path = lib_name_or_path
            else:
                path = self.get_library_path(lib_name_or_path)
            if not os.path.isdir(lib_name_or_path) and not os.path.isdir(path):
                raise ValueError(f"Library '{lib_name_or_path}' is not a valid library")
            info = self.load_package_file(path)
        else:
            if self.is_valid_plugin_library(lib_name_or_path):
                info = self.load_package_file(lib_name_or_path)
            else:
                raise ValueError(f"Path '{lib_name_or_path}' is not a valid library")
        return info

    def get_plugin_info_from_lib(self, plugin_name, lib_name_or_path=None):
        """Get plugin information from a specific library."""
        plugin_name, lib_name = \
            self._resolve_plugin_name_and_library(plugin_name, lib_name_or_path)
        lib_path = self.get_library_path(lib_name)
        if not self.is_valid_plugin_library(lib_path):
            raise ValueError(f"Library '{lib_name}' is not a valid library")

        json_path = rp.get_app_registry_plugin_json_path(plugin_name)
        if not os.path.isfile(json_path):
            raise ValueError(f"Plugin '{plugin_name}' not found in library '{lib_name}'")
        return load_json5(Path(json_path))


    def get_plugin_type_info_from_lib(self, plugin_type_name, lib_name_or_path=None):
        """Get plugin type information from a specific library."""
        plugin_type_name, lib_name = \
            self._resolve_plugin_name_and_library(plugin_type_name, lib_name_or_path)
        lib_path = self.get_library_path(lib_name)
        if not self.is_valid_plugin_library(lib_path):
            raise ValueError(f"Library '{lib_name}' is not a valid library")

        json_path = rp.get_app_registry_plugin_type_json_path(plugin_type_name)
        if not os.path.isfile(json_path):
            raise ValueError(f"Plugin type '{plugin_type_name}' not found in library '{lib_name}'")
        return load_json5(Path(json_path))

    def register_plugin_type_from_source(
            self, plugin_type_file: Union[str, Path], lib_name: str,
            override: bool = False, *, build_type: str | None = None) -> list[dict[str, Any]]:
        registered_types = ptyp_reg_api.register_plugin_type_from_source(
            plugin_type_file, lib_name, override=override, build_type=build_type
        )
        self.add_to_manifest(lib_name, plugin_type_or_list=registered_types)
        return registered_types

    def unregister_plugin_type(self, plugin_type_name: str) -> bool:
        plugin_type_name, library_name = self._resolve_plugin_name_and_library(
            plugin_type_name
        )
        removed = ptyp_reg_api.unregister_plugin_type(plugin_type_name)
        if not removed:
            return False

        library_path = self.get_library_path(library_name)
        if self.is_valid_plugin_library(library_path):
            manifest_data = self.load_lib_manifest(library_path)
            manifest_data.get(LIBRARY_PLUGIN_TYPES_KEY, {}).pop(
                plugin_type_name, None
            )
            self.save_lib_manifest(library_path, manifest_data)
        return True

    # Library Management Methods
    def refresh_plugin_library(self, lib_name, throw=True, *, build_type: str | None = None,
                               jobs: int = 4, progress=None, skip_current: bool = False):
        """Build types before plugins, reusing recorded profiles unless overridden."""
        if build_type is not None:
            build_type = normalize_build_type(build_type)
        started = monotonic()
        logger.debug("Refreshing library %s", lib_name)
        path = self.get_library_path(lib_name)
        if not self.is_valid_plugin_library(path):
            raise ValueError(f"Library '{lib_name}' is not a valid library")

        source_root = Path(path).resolve()
        if skip_current:
            source_version = self.load_package_file(path).get("Version")
            if self._skip_current_library(path, source_version):
                return

        def relative_source(source):
            return Path(os.path.relpath(Path(source).resolve(), source_root)).as_posix()

        status = compute_library_registration_status(self, path)
        blocked_by = status.blocking_dependencies
        if blocked_by:
            raise ValueError(
                f"Cannot refresh library '{lib_name}' until its dependencies are "
                f"registered with rpp-plugin-registrator "
                f"{status.current_version}: "
                f"{', '.join(blocked_by)}"
            )

        try:
            plugins = load_json5(Path(self._plugins_path(path)))
        except Exception as e:
            raise ValueError(f"Failed to load plugins.json for library '{lib_name}': {e}")

        manifest_path = self._manifest_path(self.lib_name_from_path(path))
        if manifest_path.is_file():
            manifest = self.load_lib_manifest(path)
            if manifest.get(LIBRARY_REGISTRATOR_VERSION_KEY) is not None:
                # An interrupted or partial refresh must be retried, even at the same version.
                manifest[LIBRARY_REGISTERED_VERSION_KEY] = None
                self.save_lib_manifest(path, manifest)

        logger.info("Refreshing library %s (profile: %s; compile jobs: %d)",
                    lib_name, build_type or "recorded profiles or registry default", jobs)
        type_entries = plugins.get(LIBRARY_PLUGIN_TYPES_KEY, [])
        bootstrap_library_path = rp.get_app_libraries_path() / lib_name
        if not type_entries and source_root == bootstrap_library_path.resolve():
            # Upgrade older bootstrap libraries to local schema copies once.
            bundled_sources = ptyp_reg_api._bundled_plugin_type_sources().get(lib_name, [])
            if bundled_sources:
                ptyp_reg_api.copy_bundled_plugin_types(
                    source_root, bundled_sources)
                plugins = load_json5(Path(self._plugins_path(path)))
                type_entries = plugins.get(LIBRARY_PLUGIN_TYPES_KEY, [])
        type_sources = list(self._iter_registration_files(path,
            type_entries, get_supported_plugin_type_extensions(), "Plugin type"))
        logger.info("Found %d plugin type files in %s", len(type_sources), lib_name,
                    extra={"rpp_color": "yellow"})
        ordered = schema_registration_order((source for source, _ in type_sources),
            source_root, lib_name, rp.get_app_capnp_interfaces_path())
        if ordered:
            logger.info("Type registration order:\n%s",
                        "\n".join(f"  {relative_source(source)}" for source in ordered))
        self._progress(progress, "types", 0, len(ordered))
        type_builds = TypeRegistrationBatch(ptyp_reg_api.load_registry(), jobs) if ordered else None
        prepared_sources = []
        source_label, completed_types = "", 0
        try:
            for index, plugin_type_path in enumerate(ordered, 1):
                source_label = relative_source(plugin_type_path)
                self._progress(progress, "types", 0, len(ordered), source_label)
                logger.info("[types %d/%d] Preparing %s", index, len(ordered), source_label)
                infos = ptyp_reg_api.register_plugin_type_from_source(
                    plugin_type_path, lib_name, override=True, build_type=build_type, type_builds=type_builds)
                prepared_sources.append((source_label, infos))
            if type_builds is not None:
                type_builds.finish()
            for index, (source_label, infos) in enumerate(prepared_sources, 1):
                self.add_to_manifest(lib_name, plugin_type_or_list=infos)
                completed_types = index
                logger.info("[types %d/%d] Finished %s:\n%s",
                            index, len(ordered), source_label,
                            "\n".join(f"  {info.get('PluginTypeName', '')}" for info in infos) or "  supporting schema")
                self._progress(progress, "types", index, len(ordered), source_label, "succeeded")
        except Exception as error:
            if type_builds is not None and type_builds.failed_source is not None:
                source_label = relative_source(type_builds.failed_source)
            self._progress(progress, "types", completed_types, len(ordered), source_label, "failed", str(error))
            # CLI/GUI report the exception once; progress still marks the failed schema.
            raise

        # All type compilers and publications finish before plugin work starts.
        entries = list(self._iter_registration_files(path, plugins.get(LIBRARY_PLUGINS_KEY, []),
                       get_supported_plugin_extensions(), "Plugin"))
        logger.info("Found %d plugin sources in %s; compilation workers: %d", len(entries), lib_name, jobs,
                    extra={"rpp_color": "yellow"})
        requests, failures, identities = [], [], set()
        for source, entry in entries:
            try:
                info = self._plugin_registration_request(source, lib_name,
                    declared_plugin_type=entry.get("PluginType"), build_type=build_type,
                    plugin_name=entry.get("Name") if entry.get("Type", "file") == "file" else None)
                identity = info.info["ClassName"]
                if identity in identities:
                    raise ValueError(f"Duplicate plugin class {identity!r} in {lib_name}; each build needs a unique identity")
                identities.add(identity)
                requests.append((source, info))
                logger.info("Found plugin %s::%s [%s]: %s", lib_name, identity,
                            info.info["SourceLanguage"], relative_source(source))
            except Exception as error:
                logger.error("Plugin discovery failed for %s: %s", source, error)
                if throw:
                    raise
                failures.append(error)
                warnings.warn(f"Failed to discover plugin '{source}': {error}")
        self._build_and_publish_plugins(requests, lib_name, jobs, progress, throw, failures)
        if not failures:
            self._record_completed_library_registration_version(path)
        logger.info("Finished refreshing %s in %.2fs (%d plugins, %d failures)",
                    lib_name, monotonic() - started, len(requests), len(failures))

    @staticmethod
    def _progress(callback, phase, completed, total, item="", status="running", message=""):
        if callback is not None:
            try:
                callback(RegistrationProgress(phase, completed, total, item, status, message))
            except Exception:
                logger.exception("Registration progress observer failed")

    def _build_and_publish_plugins(self, requests, lib_name, jobs, progress, throw, failures):
        prepared, futures = {}, {}
        stopping = Event()
        failure_lock = Lock()
        first_failure = None
        completed, total = 0, len(requests)
        self._progress(progress, "plugin_builds", 0, total)

        def stop(index, error):
            nonlocal first_failure
            with failure_lock:
                if first_failure is None:
                    first_failure = (index, error)
                stopping.set()

        def build(index, info):
            if stopping.is_set():
                raise CancelledError()
            name = f"{lib_name}::{info.info['ClassName']}"
            started = monotonic()
            logger.info("Building %s (%s)", name, info.build_type)
            try:
                self._validate_plugin_info(info, lib_name, persist_compiled_files=True)
                if stopping.is_set():
                    raise CancelledError()
                info.info = apply_library_context_to_plugin(info.info, lib_name)
                result = prepare_cpp_plugin(info)
                logger.info("Built %s in %.2fs", name, monotonic() - started)
                return result
            except BaseException as error:
                if throw:
                    stop(index, error)
                if info.validation_data is not None and info.validation_data.compilation_directory is not None:
                    shutil.rmtree(info.validation_data.compilation_directory, ignore_errors=True)
                raise

        def finish(index, result=None, error=None):
            nonlocal completed
            completed += 1
            source, info = requests[index]
            name = f"{lib_name}::{info.info['ClassName']}"
            if error is None:
                prepared[index] = result
                logger.info("[build %d/%d] Ready: %s", completed, total, name,
                            extra={"rpp_color": "yellow"})
            else:
                failures.append(error)
                logger.error("[build %d/%d] Failed: %s: %s", completed, total, name, error)
                warnings.warn(f"Failed to build plugin '{source}': {error}")
            self._progress(progress, "plugin_builds", completed, total, name,
                           "failed" if error else "succeeded", str(error) if error else "")

        try:
            # Only C++ compilation/inspection runs concurrently. Python validation
            # and imports stay on the caller thread; Python publication is serial.
            pool = ThreadPoolExecutor(max_workers=min(jobs, max(1, total)), thread_name_prefix="rpp-register")
            try:
                for index, (_, info) in enumerate(requests):
                    if stopping.is_set():
                        break
                    if info.info["SourceLanguage"] == "cpp":
                        futures[pool.submit(build, index, info)] = index
                for index, (_, info) in enumerate(requests):
                    if stopping.is_set():
                        break
                    if info.info["SourceLanguage"] != "cpp":
                        try:
                            self._validate_plugin_info(info, lib_name, persist_compiled_files=True)
                        except Exception as error:
                            if throw:
                                stop(index, error)
                                index, error = first_failure
                            finish(index, error=error)
                            if throw:
                                raise error
                        else:
                            finish(index)
                for future in as_completed(futures):
                    index = futures[future]
                    try:
                        result = future.result()
                    except Exception as error:
                        if throw and first_failure is not None:
                            # A skipped queued job may finish before the worker
                            # that failed has finished cleaning its build directory.
                            index, error = first_failure
                        finish(index, error=error)
                        if throw:
                            raise error
                    else:
                        finish(index, result)
                pool.shutdown(wait=True)
            except BaseException as error:
                # Executor.__exit__ waits for queued work too. Cancel it before
                # joining, so Ctrl-C cannot start the next compiler in the queue.
                stopping.set()
                if isinstance(error, KeyboardInterrupt):
                    logger.info("Registration interrupted; cancelling queued plugin builds")
                pool.shutdown(wait=True, cancel_futures=True)
                raise
            self._progress(progress, "publish", 0, len(prepared))
            for count, index in enumerate(sorted(prepared), 1):
                _, info = requests[index]
                name = f"{lib_name}::{info.info['ClassName']}"
                try:
                    options = {"prepared": prepared[index]} if prepared[index] is not None else {}
                    self.register_plugin(info, lib_name, append_to_json=False, append_to_manifest=True, **options)
                except Exception as error:
                    failures.append(error)
                    self._progress(progress, "publish", count - 1, len(prepared), name, "failed", str(error))
                    logger.error("Failed to publish %s: %s", name, error)
                    if throw:
                        raise
                    continue
                logger.info("[publish %d/%d] Registered %s", count, len(prepared), name)
                self._progress(progress, "publish", count, len(prepared), name, "succeeded")
        finally:
            results = [result for result in prepared.values() if result is not None]
            # Interrupted callers still own successful builds not yet collected
            # from as_completed(). The executor has joined before this cleanup.
            results.extend(future.result() for future in futures if future.done()
                           and not future.cancelled() and future.exception() is None)
            discarded = set()
            for result in results:
                if id(result) not in discarded:
                    result.discard()
                    discarded.add(id(result))

    def register_plugin_library(self, path, link_register=False, *, build_type: str | None = None,
                                jobs: int = 4, progress=None, override: bool = False):
        """Register a plugin library."""
        if build_type is not None:
            build_type = normalize_build_type(build_type)
        reg_path = rp.get_app_libraries_path()
        lib_path = Path(path).resolve()
        lib_name = lib_path.name
        dest_path = Path(reg_path) / lib_name
        json_path = Path(reg_path) / f"{lib_name}.json"
        existing_link = load_json5(json_path) if json_path.is_file() else None
        if (link_register and dest_path.exists()) or (not link_register and existing_link is not None):
            raise FileExistsError(f"Library '{lib_name}' is already registered with a different install mode")

        same_link = existing_link is not None and Path(existing_link["Path"]).resolve() == lib_path
        options = {"build_type": build_type}
        if jobs != 4:
            options["jobs"] = jobs
        if progress is not None:
            options["progress"] = progress

        if link_register or dest_path.exists():
            info = (self.get_library_info(lib_path, only_registered=False)
                    if link_register else self.load_package_file(lib_path))
            registered_path = lib_path if same_link else dest_path
            if (same_link or dest_path.is_dir()) and not override:
                if self._skip_current_library(registered_path, info.get("Version")):
                    return str(registered_path)

        if same_link or (not link_register and lib_path == dest_path):
            self.refresh_plugin_library(lib_name, **options)
            return str(lib_path)

        if not link_register and (lib_path.is_relative_to(dest_path) or dest_path.is_relative_to(lib_path)):
            raise ValueError(f"Library source '{lib_path}' and destination '{dest_path}' overlap")

        metadata_root = self._manifest_path(lib_name).parent
        with restore_on_failure(
                files=[rp.get_app_registry_json_path(), *([json_path] if link_register else [])],
                trees=[metadata_root, *([] if link_register else [dest_path])]):
            if link_register:
                write_json(json_path, {
                    'Path': str(lib_path),
                    'Library': info['Library'],
                    'Version': info.get('Version', '0.0.1'),
                }, indent=4)
            else:
                if dest_path.exists():
                    shutil.rmtree(dest_path)
                shutil.copytree(lib_path, dest_path)
                lib_path = dest_path

            self.ensure_library_structure(lib_path, lib_name)
            self.refresh_plugin_library(lib_name, **options)

        return str(lib_path)

    def remove_plugin_library(self, lib_name):
        """Remove a plugin library from registry."""
        reg = rp.get_app_libraries_path()
        lib_folder = os.path.join(reg, lib_name)
        lib_json = os.path.join(reg, f"{lib_name}.json")
        if os.path.isdir(lib_folder):
            shutil.rmtree(lib_folder)
            return lib_folder
        elif os.path.isfile(lib_json):
            os.remove(lib_json)
            return lib_json
        else:
            raise FileNotFoundError(f"Library '{lib_name}' not found in registry")

    def get_or_create_plugin_library(self, lib_name, library_path=None):
        """Get or create a plugin library."""
        path = self.get_library_path(lib_name)
        if path is not None:
            return LibraryHandle(path=path, name=lib_name)

        root_dir = rp.get_app_libraries_path() if library_path is None else library_path

        path = os.path.join(root_dir, lib_name)
        if not os.path.exists(path):
            os.makedirs(path)


        self.ensure_library_structure(path, lib_name)

        if library_path is not None:
            self.register_plugin_library(path, link_register=True)

        return LibraryHandle(path=Path(path), name=lib_name)


    def get_library_plugins(self, lib_name_or_path, source_language=None):
        """Get all plugins from a specific library."""
        lib_path = self.get_library_path(lib_name_or_path)
        if not self.is_valid_plugin_library(lib_path):
            raise ValueError(f"Library '{lib_name_or_path}' is not a valid library")
        manifest = self.load_lib_manifest(lib_path)
        plugins = self._manifest_plugins(manifest)
        return self._filter_by_source_language(plugins, source_language)

    def get_library_plugin_types(self, lib_name_or_path, source_language=None):
        """Get all plugin types from a specific library."""
        lib_path = self.get_library_path(lib_name_or_path)
        if not self.is_valid_plugin_library(lib_path):
            raise ValueError(f"Library '{lib_name_or_path}' is not a valid library")
        manifest = self.load_lib_manifest(lib_path)
        plugin_types =  self._manifest_plugin_types(manifest)
        return self._filter_by_source_language(plugin_types, source_language)

    # Plugin Registration Methods
    def register_plugin_from_source(self, plugin_file:Union[str, Path], lib_name:str,
            *, build_type: str | None = None):
        """Register a plugin from a file."""
        plugin_file = Path(plugin_file).resolve()
        logger.debug("Preparing plugin from %s", plugin_file)
        if not self.is_supported_plugin_file(plugin_file):
            raise ValueError(f"File '{plugin_file}' is not a supported plugin file.")
        path = self.get_library_path(lib_name)
        if path is None:
            raise ValueError(f"Library '{lib_name}' does not exist.")
        # Plugin_file must be in the library context
        if not plugin_file.is_relative_to(path):
            raise ValueError(f"File '{plugin_file}' is not in the library context '{path}'.")
        info = self._prepare_plugin_registration(plugin_file, lib_name, build_type=build_type)
        try:
            return self.register_plugin(info, lib_name)
        except BaseException:
            if info.validation_data is not None and info.validation_data.compilation_directory is not None:
                shutil.rmtree(info.validation_data.compilation_directory, ignore_errors=True)
            raise

    def _prepare_plugin_registration(self, plugin_file, lib_name, *, build_type=None,
            declared_plugin_type=None, plugin_name=None):
        """Choose the build mode before validation so registration can reuse its binary."""
        info = self._plugin_registration_request(plugin_file, lib_name, build_type=build_type,
            declared_plugin_type=declared_plugin_type, plugin_name=plugin_name)
        return self._validate_plugin_info(info, lib_name, persist_compiled_files=True)

    def _plugin_registration_request(self, plugin_file, lib_name, *, build_type=None,
                                     declared_plugin_type=None, plugin_name=None):
        options = {"declared_plugin_type": declared_plugin_type}
        if plugin_name is not None:
            options["plugin_name"] = plugin_name
        info = self._parse_plugin_info_from_file(plugin_file, **options)
        if build_type is None:
            registered = self._manifest_plugins(self.load_lib_manifest(lib_name))
            name = f"{lib_name}::{info.info['ClassName']}"
            build_type = registered.get(name, {}).get("BuildType")
            if not build_type:
                record_path = rp.get_app_registry_plugin_json_path(name)
                if record_path.is_file():
                    build_type = load_json5(record_path).get("BuildType")
        info.build_type = normalize_build_type(build_type or rp.get_setting("BUILD_TYPE"))
        # Announce the final mode before validation starts its temporary builds.
        logger.info("Registering plugin %s::%s (%s)", lib_name,
                    info.info["ClassName"], build_type or rp.get_setting("BUILD_TYPE"))
        return info

    def register_plugin(self, plugin_info: PluginInfo, lib_name: str, append_to_json=True, append_to_manifest=True,
                        *, prepared=None):
        """Register a plugin in a library."""

        lib_path = self.get_library_path(lib_name)
        if not self.is_valid_plugin_library(lib_path):
            raise ValueError(f"Library '{lib_name}' is not a valid library")

        plugin_info.info = apply_library_context_to_plugin(plugin_info.info, lib_name)
        logger.debug("Writing plugin registration for %s", plugin_info.info["PluginName"])

        registration_result = prepared.result if prepared is not None else p_reg_api.register_plugin(plugin_info)
        if not registration_result.success:
            raise ValueError(
                f"Failed to register plugin '{plugin_info.info['Name']}' in library '{lib_name}': "
                f"{registration_result.message or 'Unknown registration error'}")
        desc = plugin_info.info
        rel_path = os.path.relpath(desc['SourceFile'], lib_path)
        if rel_path.startswith('/'):
            rel_path = rel_path[1:]

        description = desc.get("Description", "No description provided.")
        is_casadi = bool(desc.get("IsCasadi", False))

        validation_data = plugin_info.validation_data
        build_type = plugin_info.build_type

        plugin_info = build_plugin_info_payload(
            name=desc["Name"],
            plugin_name=desc["PluginName"],
            source_file=str(rel_path),
            source_language=desc["SourceLanguage"],
            description=description,
            library=lib_name,
            is_casadi=is_casadi,
        )

        if validation_data is not None:
            plugin_info = {**plugin_info, **validation_data.as_dict()}
        if registration_result.register_data is not None:
            plugin_info = {**plugin_info, **registration_result.register_data.as_dict()}
        if build_type is not None:
            plugin_info["BuildType"] = build_type

        metadata_files = []
        if append_to_json:
            metadata_files.append(Path(self._plugins_path(lib_path)))
        if append_to_manifest:
            metadata_files.extend([
                rp.get_app_registry_plugin_json_path(plugin_info['PluginName']),
                self._manifest_path(lib_name),
            ])
        if prepared is not None:
            metadata_files.append(prepared.destination)
        with restore_on_failure(files=metadata_files):
            if prepared is not None:
                prepared.publish()
            if append_to_json:
                plugins_file = self._plugins_path(lib_path)
                plugins_data = load_json5(Path(plugins_file))
                if LIBRARY_PLUGINS_KEY not in plugins_data:
                    plugins_data[LIBRARY_PLUGINS_KEY] = []

                existing_plugins = plugins_data[LIBRARY_PLUGINS_KEY]
                matching_entries = [
                    entry for entry in existing_plugins
                    if self._entry_plugin_name(entry, lib_name)
                    == plugin_info["PluginName"]
                ]
                if matching_entries:
                    warnings.warn(
                        f"Plugin '{plugin_info['Name']}' already exists in library "
                        f"'{lib_name}'. Overwriting.")
                    plugins_data[LIBRARY_PLUGINS_KEY] = [
                        entry for entry in existing_plugins
                        if self._entry_plugin_name(entry, lib_name)
                        != plugin_info["PluginName"]
                    ]

                plugins_data[LIBRARY_PLUGINS_KEY].append(
                    build_library_plugin_file_plugin_type_entry(
                        name=plugin_info["Name"],
                        path=rel_path,
                        entry_type="file",
                    )
                )
                write_json(Path(plugins_file), plugins_data, indent=4, sort_keys=False)

            if append_to_manifest:
                plugin_path = rp.get_app_registry_plugin_json_path(
                    plugin_info['PluginName'])
                write_json(plugin_path, plugin_info, indent=2, sort_keys=False)
                self.add_to_manifest(lib_name, plugin_or_list=plugin_info)
        logger.info("Registered plugin %s (%s)", plugin_info["PluginName"],
                    plugin_info.get("BuildType", plugin_info["SourceLanguage"]))
        return plugin_info

    def load_lib_manifest(self, lib_path):
        """Load the manifest file for a library."""
        lib_name = self.lib_name_from_path(lib_path)
        manifest_file = self._manifest_path(lib_name)
        if not os.path.isfile(manifest_file):
            raise ValueError(f"Library at '{lib_path}' does not contain a valid {LIBRARY_MANIFEST_FILENAME} file")
        return load_json5(Path(manifest_file))

    def save_lib_manifest(self, lib_path, manifest_data):
        """Save the manifest file for a library."""
        lib_name = self.lib_name_from_path(lib_path)
        manifest_file = self._manifest_path(lib_name)
        write_json(Path(manifest_file), manifest_data, indent=4, sort_keys=False)

    def _skip_current_library(self, lib_path, source_version):
        """Check the versions recorded by a completed registration."""
        lib_name = self.lib_name_from_path(lib_path)
        if not source_version or not self._manifest_path(lib_name).is_file():
            return False
        manifest = self.load_lib_manifest(lib_path)
        registrator_version = current_registrator_version()
        if manifest.get(LIBRARY_REGISTRATOR_VERSION_KEY) != registrator_version:
            return False
        if LIBRARY_REGISTERED_VERSION_KEY in manifest:
            registered_version = manifest[LIBRARY_REGISTERED_VERSION_KEY]
        else:
            # Older linked registrations recorded the package version in the link.
            link_path = rp.get_app_libraries_path() / f"{lib_name}.json"
            registered_version = load_json5(link_path).get("Version") if link_path.is_file() else None
        if registered_version != source_version:
            return False
        logger.info("Skipping library %s (version %s, registrator %s already registered)",
                    lib_name, source_version, registrator_version)
        return True

    def _record_completed_library_registration_version(self, lib_path):
        """Persist both versions after full library registration succeeds."""
        manifest_data = self.load_lib_manifest(lib_path)
        manifest_data[LIBRARY_REGISTERED_VERSION_KEY] = self.load_package_file(lib_path).get("Version")
        manifest_data[LIBRARY_REGISTRATOR_VERSION_KEY] = current_registrator_version()
        self.save_lib_manifest(lib_path, manifest_data)

    def add_to_manifest(self, lib_name,
            plugin_or_list: PluginInfo | list | None = None,
            plugin_type_or_list: PluginTypeInfo | list | None = None):
        lib_path = self.get_library_path(lib_name)
        manifest_data = self.load_lib_manifest(lib_path)

        if plugin_or_list is not None:
            plugin_list = plugin_or_list \
                    if isinstance(plugin_or_list, list) else [plugin_or_list]
            for plugin in plugin_list:
                plugin_name = plugin['PluginName']
                manifest_data.setdefault(LIBRARY_PLUGINS_KEY, {})
                manifest_data[LIBRARY_PLUGINS_KEY][plugin_name] = \
                    build_library_manifest_plugin_entry(plugin)
        if plugin_type_or_list is not None:
            plugin_type_list = plugin_type_or_list \
                    if isinstance(plugin_type_or_list, list) else [plugin_type_or_list]
            for plugin_type in plugin_type_list:
                plugin_type_name = plugin_type['PluginTypeName']
                manifest_data.setdefault(LIBRARY_PLUGIN_TYPES_KEY, {})
                manifest_data[LIBRARY_PLUGIN_TYPES_KEY][plugin_type_name] = \
                    build_library_manifest_plugin_type_entry(plugin_type)

        self.save_lib_manifest(lib_path, manifest_data)

    def unregister_plugin(self, plugin_name, lib_name=None,
            remove_from_manifest=True, remove_from_json=True,
            throw_if_not_found=True) -> None:
        """Unregister a plugin from a library."""
        plugin_name, lib_name = \
            self._resolve_plugin_name_and_library(plugin_name, lib_name)

        lib_path = self.get_library_path(lib_name)
        if not self.is_valid_plugin_library(lib_path):
            raise ValueError(f"Library '{lib_name}' is not a valid library")

        try:
            info: PluginInfo = self.get_plugin_info_from_lib(plugin_name, lib_name)
        except ValueError as e:
            if throw_if_not_found:
                raise e
            return
        # A registered plugin can outlive its source declaration after a rename
        # or removal. The registry descriptor identifies the registration.
        plugin_path = rp.get_app_registry_plugin_json_path(plugin_name)
        metadata_files = [plugin_path]
        manifest_path = self._manifest_path(lib_name)
        manifest_data = None
        if remove_from_manifest and manifest_path.is_file():
            manifest = self.load_lib_manifest(lib_path)
            registered = self._manifest_plugins(manifest)
            if plugin_name in registered:
                del registered[plugin_name]
                manifest_data = manifest
                metadata_files.append(manifest_path)

        plugins_file = Path(self._plugins_path(lib_path))
        plugins_data = None
        if remove_from_json and plugins_file.is_file():
            declarations = load_json5(plugins_file)
            existing_plugins = self._normalize_registration_entries(
                declarations.get(LIBRARY_PLUGINS_KEY, []))
            remaining = [
                entry for entry in existing_plugins
                if self._entry_plugin_name(entry, lib_name) != plugin_name
            ]
            if len(remaining) != len(existing_plugins):
                declarations[LIBRARY_PLUGINS_KEY] = remaining
                plugins_data = declarations
                metadata_files.append(plugins_file)

        with restore_on_failure(files=metadata_files):
            if plugins_data is not None:
                write_json(plugins_file, plugins_data, indent=4, sort_keys=False)
            if manifest_data is not None:
                self.save_lib_manifest(lib_path, manifest_data)
            plugin_path.unlink(missing_ok=True)
            # Remove the compiled binary last, after metadata writes succeed.
            if not p_reg_api.unregister_plugin(info):
                raise ValueError(
                    f"Failed to unregister plugin '{plugin_name}' from library '{lib_name}'")

    @staticmethod
    def _normalize_registration_entries(entries):
        if entries is None:
            return []
        if isinstance(entries, dict):
            normalized = []
            for name, value in entries.items():
                if isinstance(value, dict):
                    entry = dict(value)
                else:
                    entry = {"Path": value}
                entry.setdefault("Name", name)
                normalized.append(entry)
            return normalized
        if isinstance(entries, list):
            return entries
        return []

    def _filter_by_source_language(self, entries, source_language):
        if source_language is None:
            return entries
        filtered = {}
        for name, entry in entries.items():
            if entry.get("SourceLanguage") != source_language:
                continue
            filtered[name] = entry
        return filtered

    def _iter_registration_files(self, base_path, entries, search_file_extensions, entry_label):
        supported_extensions = {extension.lower() for extension in search_file_extensions}
        for entry in self._normalize_registration_entries(entries):
            entry_type = entry.get('Type', 'file')
            entry_path = entry.get('Path')
            if not entry_path:
                continue

            if entry_type == 'folder_scan':
                scan_folder = Path(base_path) / entry_path
                if not scan_folder.is_dir():
                    warnings.warn(f"{entry_label} folder '{scan_folder}' does not exist. Skipping...")
                    continue

                description_files = sorted(
                    path for path in scan_folder.rglob("*")
                    if path.is_file() and path.suffix.lower() in supported_extensions
                )

                for description_file in description_files:
                    yield description_file, entry
            else:
                description_file = Path(base_path) / entry_path
                if not description_file.is_file():
                    warnings.warn(f"{entry_label} source '{description_file}' not found. Skipping...")
                    continue
                if description_file.suffix.lower() not in supported_extensions:
                    warnings.warn(
                        f"{entry_label} source '{description_file}' has an unsupported "
                        "file extension. Skipping..."
                    )
                    continue
                yield description_file, entry

    def _resolve_plugin_name_and_library(self, plugin_name, lib_name_or_path=None):
        if lib_name_or_path is None:
            lib_name, _ = self.parse_plugin_name(plugin_name)
        else:
            if self.is_valid_plugin_library(lib_name_or_path):
                lib_name = self.lib_name_from_path(lib_name_or_path)
            else:
                lib_name = lib_name_or_path
            plugin_name_stub = plugin_name.split("::")[-1]
            plugin_name = f"{lib_name}::{plugin_name_stub}"
        return plugin_name, lib_name

    def _parse_package_xml(self, xml_dict):
        """Parse a package XML dictionary into a package dictionary."""
        if not isinstance(xml_dict, dict):
            raise ValueError("Invalid XML structure: expected a dictionary.")
        package = {}
        xml_package = xml_dict.get("package")
        for key, value in xml_package.items():
            if key == 'name':
                package["Library"] = value
            elif key == 'version':
                package["Version"] = value
            elif key == 'description':
                package["Description"] = value
            elif key == 'maintainer':
                maintainers = []
                if not isinstance(value, list):
                    value = [value]
                for maintainer in value:
                    maintainer_name = maintainer if isinstance(maintainer, str) else maintainer.get("#text", "")
                    maintainer_email = maintainer.get("@email", "") if isinstance(maintainer, dict) else ""
                    maintainers.append({
                        "Name": maintainer_name,
                        "Email": maintainer_email
                    })
                if len(maintainers) > 1:
                    package["Maintainers"] = maintainers
                elif len(maintainers) == 1:
                    package["Maintainer"] = maintainers[0]
                else:
                    package["Maintainer"] = {"Name": "", "Email": ""}
            elif key == 'license':
                package["License"] = value
            elif key == 'url':
                # ROS packages can declare multiple URLs. RPP metadata has one URL.
                package["URL"] = ""
                urls = value if isinstance(value, list) else [value]
                for entry in urls:
                    if isinstance(entry, dict):
                        entry = entry.get("#text")
                    if isinstance(entry, str) and entry:
                        package["URL"] = entry
                        break

        def parse_dep(dep_entry):
            if isinstance(dep_entry, dict):
                dep_name = dep_entry.get("#text", "")
                if "@version_eq" in dep_entry:
                    return f"{dep_name}=={dep_entry['@version_eq']}"
                elif "@version_lt" in dep_entry:
                    return f"{dep_name}<{dep_entry['@version_lt']}"
                elif "@version_gt" in dep_entry:
                    return f"{dep_name}>{dep_entry['@version_gt']}"
                elif "@version_lte" in dep_entry:
                    return f"{dep_name}<={dep_entry['@version_lte']}"
                elif "@version_gte" in dep_entry:
                    return f"{dep_name}>={dep_entry['@version_gte']}"
            else:
                return dep_entry

        ros_dependencies = []
        if "depend" in xml_package:
            xml_dependencies = xml_package["depend"]
            if not isinstance(xml_dependencies, list):
                xml_dependencies = [xml_dependencies]
            for dep in xml_dependencies:
                ros_dependencies.append(parse_dep(dep))
        dependencies = []
        if "export" in xml_package:
            xml_exports = xml_package["export"]
            if "rpp_dependencies" in xml_exports:
                xml_rpp_deps = xml_exports["rpp_dependencies"]
                if xml_rpp_deps is None:
                    xml_rpp_deps = {}
                if "depend" in xml_rpp_deps:
                    xml_rpp_depend_entries = xml_rpp_deps["depend"]
                    if not isinstance(xml_rpp_depend_entries, list):
                        xml_rpp_depend_entries = [xml_rpp_depend_entries]
                    for dep in xml_rpp_depend_entries:
                        dependencies.append(parse_dep(dep))

        package["RosDependencies"] = ros_dependencies
        package["Dependencies"] = dependencies

        return package



# Template for plugins.json
_PLUGINS_TEMPLATE = """
{
    "Library": "{{library_name}}",
    "Plugins": [
        // list your plugins here as json objects
        // specify the type of each to either 'folder_scan' or 'file'
    ],
    "PluginTypes": [
        // list your plugin type implementations (.py) here as json objects
        // specify the type of each to either 'folder_scan' or 'file'
    ]
}
"""
