import os
import re
import subprocess
import sys
from collections import deque
from pathlib import Path
from tempfile import mkdtemp
from typing import Any, Dict, List, Optional, Tuple

from rpp_plugin_registrator.registry_config import (
    get_app_interfaces_path,
    get_app_registry_path,
    get_library_manager,
    get_setting,
)



from .templates.register_cpp_plugin_type_source import REGISTER_CPP_PLUGIN_TYPE_SOURCE_TEMPLATE
from .templates.register_cpp_plugin_source import REGISTER_CPP_PLUGIN_SOURCE_TEMPLATE
from .templates.dummy_cpp_source_for_debug_symbols import DUMMY_CPP_SOURCE_FOR_DEBUG_SYMBOLS_TEMPLATE
from .templates.gdb_analyze_source import GDB_ANALYZE_SOURCE_TEMPLATE


RPP_CPP_PATH = Path(__file__).parent.parent.parent.parent / "rpp_cpp"


def _get_ros_rpp_cpp_prefix() -> Path:
    from ament_index_python.packages import get_package_prefix

    return Path(get_package_prefix("rpp_cpp"))


def get_plugin_type_shared_library_flags(
        plugin_type_name: str) -> List[str]:

    lib_name, class_name = plugin_type_name.split("::")
    registry_path = get_app_registry_path()
    so_path = registry_path / \
        get_plugin_type_shared_library_path(lib_name, class_name)

    # -L finds the plugin type while linking. dlopen also needs its directory
    # at runtime, both during GDB metadata extraction and after registration.
    return [f"-L{so_path.parent}", f"-Wl,-rpath,{so_path.parent}", f"-l:{so_path.name}"]



def get_cpp_imports_for_rpp() -> List[str]:
    interfaces = get_app_interfaces_path()
    runtime_root = _get_ros_rpp_cpp_prefix() if get_setting("USE_ROS2_COMPILATION") else RPP_CPP_PATH
    return [str(interfaces / "cpp"), str(runtime_root / "include")]


def get_cpp_include_flags(include_dirs: List[str]) -> List[str]:
    """Keep project diagnostics while treating ROS distribution headers as system headers."""
    ros_include_root = None
    if get_setting("USE_ROS2_COMPILATION") and not sys.platform.startswith("win"):
        try:
            import ament_index_python.packages as ament_packages
        except ImportError:
            pass  # Ordinary C++ builds do not require ROS package metadata.
        else:
            try:
                share = Path(ament_packages.get_package_share_directory("rclpy"))
                ros_include_root = (share.parent.parent / "include").resolve()
            except ament_packages.PackageNotFoundError:
                pass

    flags = []
    for directory in include_dirs:
        if ros_include_root is not None and Path(directory).resolve().is_relative_to(ros_include_root):
            # Suppress diagnostics originating inside vendor headers, without
            # disabling deprecation warnings in plugin or generated RPP code.
            flags.extend(["-isystem", str(directory)])
        else:
            flags.append(f"-I{directory}")
    return flags

def get_plugin_type_shared_library_path(
        plugin_type_library: str, plugin_type_class_name: str) -> Path:
    registry_path = get_app_registry_path()
    plugin_shared_library_path = registry_path / "cpp" / "shared" / \
            plugin_type_library / "plugin_types" / f"{plugin_type_class_name}.so"
    return plugin_shared_library_path.relative_to(registry_path)

def get_dependency_source_files_for_compilation(plugin_type_library: str, dependencies: List[str]) -> List[str]:
    cpp_root = get_app_interfaces_path() / "cpp"
    capnp_root = (cpp_root / "capnp_gen").resolve()
    pending = deque(sorted((capnp_root / plugin_type_library).rglob("*.capnp.c++")))
    pending.extend(capnp_root / library / f"{schema}.c++" for library, schema in dependencies)
    files = {}
    while pending:
        source = pending.popleft().resolve()
        if source in files or not source.is_file():
            continue
        files[source] = None
        # A capability bridge can call methods declared by an imported schema.
        # Follow its generated includes to link schemas used by those methods.
        header = source.with_suffix(".h")
        if not header.is_file():
            continue
        for include in re.findall(
                r'^#include\s+"([^"]+\.capnp\.h)"', header.read_text(encoding="utf-8"), re.MULTILINE):
            root = cpp_root if include.startswith("capnp_gen/") else header.parent
            imported = (root / include).resolve()
            if imported.is_relative_to(capnp_root):
                pending.append(imported.with_suffix(".c++"))

    # The ROS runtime library already exports the generated runtime schema.
    if not get_setting("USE_ROS2_COMPILATION"):
        files[RPP_CPP_PATH / "src" / "plugin_runtime.capnp.c++"] = None
    return [str(source) for source in files]


def register_cpp_plugin_type_source() -> str:
    return REGISTER_CPP_PLUGIN_TYPE_SOURCE_TEMPLATE

def register_cpp_plugin_source() -> str:
    return REGISTER_CPP_PLUGIN_SOURCE_TEMPLATE

def dummy_cpp_plugin_source_for_debug_symbols() -> str:
    return DUMMY_CPP_SOURCE_FOR_DEBUG_SYMBOLS_TEMPLATE

def gdb_analyze_source_template() -> str:
    return GDB_ANALYZE_SOURCE_TEMPLATE

def create_tmp_dir_for_compilation(class_name: str) -> Path:
    """Create an independent compiler scratch directory under the system temp directory."""
    return Path(mkdtemp(prefix=f"rpp-build-{class_name}-"))


def get_cpp_shared_libraries_path(
        library_name: str, is_plugin: bool = True) -> Path:
    """Get the path to the shared libraries for a C++ plugin."""
    registry_path = get_app_registry_path()
    dest_path = registry_path / "cpp" / "shared" / library_name
    if is_plugin:
        dest_path = dest_path / "plugins"
    else:
        dest_path = dest_path / "plugin_types"
    if not dest_path.exists():
        dest_path.mkdir(parents=True, exist_ok=True)
    return dest_path


def get_rpp_cpp_shared_libraries() -> Tuple[str, List[str]]:
    """Locate context/slot runtime and logger/clock libraries for generated components."""
    libraries = ["rpp_cpp", "rpp_cpp_core"]
    rpp_cpp_core_path = (
        os.environ.get("RPP_CPP_CORE_PATH")
        or get_setting("RPP_CPP_CORE_PATH")
    )
    if rpp_cpp_core_path is not None:
        return rpp_cpp_core_path, libraries
    elif get_setting("USE_ROS2_COMPILATION"):
        return str(_get_ros_rpp_cpp_prefix() / "lib"), libraries
    else:
        raise ValueError("RPP_CPP_CORE_PATH environment variable is not set and USE_ROS2_COMPILATION is not set.")


def get_cpp_imports_and_libraries_for_library(
        library_name: str) -> Tuple[List[str], List[str], List[str]]:

    def parse_dependency(dep: str) -> Tuple[str, Optional[str], Optional[str]]:
        dep_name = dep
        dep_version = None
        if "==" in dep:
            dep_name, dep_version = dep.split("==")
            return (dep_name, "==", dep_version)
        elif ">=" in dep:
            dep_name, dep_version = dep.split(">=")
            return (dep_name, ">=", dep_version)
        elif "<=" in dep:
            dep_name, dep_version = dep.split("<=")
            return (dep_name, "<=", dep_version)
        elif ">" in dep:
            dep_name, dep_version = dep.split(">")
            return (dep_name, ">", dep_version)
        elif "<" in dep:
            dep_name, dep_version = dep.split("<")
            return (dep_name, "<", dep_version)
        else:
            return (dep_name, None, None)


    def check_dependency(lib_major,
            lib_minor, lib_patch, dep_major, dep_minor, dep_patch, operator):
        if operator == "==":
            return (lib_major, lib_minor, lib_patch) \
                == (dep_major, dep_minor, dep_patch)
        elif operator == ">=":
            if lib_major > dep_major:
                return True
            elif lib_major == dep_major:
                if lib_minor > dep_minor:
                    return True
                elif lib_minor == dep_minor:
                    return lib_patch >= dep_patch
            return False
        elif operator == "<=":
            if lib_major < dep_major:
                return True
            elif lib_major == dep_major:
                if lib_minor < dep_minor:
                    return True
                elif lib_minor == dep_minor:
                    return lib_patch <= dep_patch
            return False
        elif operator == ">":
            if lib_major > dep_major:
                return True
            elif lib_major == dep_major:
                if lib_minor > dep_minor:
                    return True
                elif lib_minor == dep_minor:
                    return lib_patch > dep_patch
            return False
        elif operator == "<":
            if lib_major < dep_major:
                return True
            elif lib_major == dep_major:
                if lib_minor < dep_minor:
                    return True
                elif lib_minor == dep_minor:
                    return lib_patch < dep_patch
            return False
        else:
            return True  # No operator means any version is acceptable

    def is_dependency_satisfied(
            dep_operator: str, dep_version: str, lib: Dict[str, str]) -> bool:
        if dep_operator and dep_version:
            lib_version = lib.get("Version")
            lib_major, lib_minor, lib_patch = \
                (int(x) for x in lib_version.split(".")) if lib_version else (0, 0, 0)
            dep_major, dep_minor, dep_patch = \
                (int(x) for x in dep_version.split(".")) if dep_version else (0, 0, 0)
            return check_dependency(lib_major, lib_minor, \
                lib_patch, dep_major, dep_minor, dep_patch, dep_operator)
        return True


    lm = get_library_manager()
    library_info = lm.get_library_info(library_name)
    library_path = lm.get_library_path(library_name)

    if "Dependencies" in library_info and library_info["Dependencies"]:
        libraries = lm.list_plugin_libraries()
        for dep in library_info.get("Dependencies", []):
            dep_name, dep_operator, dep_version = parse_dependency(dep)
            lib = next((lib for lib in libraries if lib["Name"] == dep_name), None)
            if lib is None:
                raise ValueError(f"Dependency '{dep}' not found in registered libraries.")
            if not is_dependency_satisfied(dep_operator, dep_version, lib):
                dep_name, dep_operator, dep_version = parse_dependency(dep)
                raise ValueError(f"Dependency '{dep_name}'"
                    + f" version does not satisfy the requirement '{dep_operator}{dep_version}'.")

    dependency_infos = []
    if get_setting("USE_ROS2_COMPILATION"):
        library_dirs, library_files = get_exported_ros_library_flags(library_name)
        dependency_infos.append({
            "IncludeDirs": [],
            "LibDirs": library_dirs,
            "LibsToLink": library_files,
        })
    if "RosDependencies" in library_info and library_info["RosDependencies"]:
        ros_dependencies = library_info["RosDependencies"]

        dependency_infos.append(get_default_ros_dependencies(library_path))
        for ros_dep in ros_dependencies:
            dep_name, dep_operator, dep_version = parse_dependency(ros_dep)
            use_ros2_compilation = get_setting("USE_ROS2_COMPILATION")
            if use_ros2_compilation:
                info = try_get_ros_dependency_info(dep_name, lm)
            else:
                info = None
            if info is None:
                info = try_get_system_dependency_info(dep_name, lm)
                if info is None:
                    raise ValueError(f"ROS dependency '{dep_name}' not found in the system.")
            if not is_dependency_satisfied(dep_operator, dep_version, info):
                raise ValueError(f"ROS dependency '{dep_name}'"
                    + f" version does not satisfy the requirement '{dep_operator}{dep_version}'.")
            dependency_infos.append(info)

    rpp_cpp_core_path, runtime_libraries = \
        get_rpp_cpp_shared_libraries()
    merged_includes = []
    merged_lib_dirs = [rpp_cpp_core_path]
    merged_libs_to_link = list(runtime_libraries)
    for info in dependency_infos:
        for inc in info.get("IncludeDirs", []):
            if inc not in merged_includes:
                merged_includes.append(inc)
        for lib_dir in info.get("LibDirs", []):
            if lib_dir not in merged_lib_dirs:
                merged_lib_dirs.append(lib_dir)
        for lib in info.get("LibsToLink", []):
            if lib not in merged_libs_to_link:
                merged_libs_to_link.append(lib)
    return merged_includes, merged_lib_dirs, merged_libs_to_link


def get_default_ros_dependencies(
        library_path: str) -> Dict[str, Any]:
    from ament_index_python.packages import (
        get_package_share_directory,
    )
    rclpy_info = get_package_share_directory("rclpy")
    ros_directory = Path(rclpy_info).parent.parent
    ros_base = f"{str(ros_directory)}/include"
    include_dirs = [ros_base]
    possible_lib_include_dir = os.path.join(library_path, "include")
    if os.path.isdir(possible_lib_include_dir):
        include_dirs.append(possible_lib_include_dir)
    include_dirs.extend([f"{os.path.join(ros_base, d)}" \
                    for d in os.listdir(ros_base) \
                        if os.path.isdir(os.path.join(ros_base, d, d))])
    lib_dirs = [os.path.join(ros_directory, "lib")]
    # rclcpp templates use QoS, tracing, and subscription statistics directly.
    # The standalone plugin linker does not inherit CMake's transitive targets.
    libs_to_link = [
        "rclcpp", "rcl", "rmw", "tracetools", "rcutils",
        "rosidl_runtime_c", "rosidl_typesupport_cpp",
        "libstatistics_collector", "statistics_msgs__rosidl_typesupport_cpp",
    ]
    return {
        "Name": "ros2",
        "IncludeDirs": include_dirs,
        "LibDirs": lib_dirs,
        "LibsToLink": libs_to_link
    }

def _is_linkable_library(library_dir: Path, library_name: str) -> bool:
    """Return whether a ROS package exports a conventional linkable library."""
    candidates = (
        library_dir / f"lib{library_name}.so",
        library_dir / f"lib{library_name}.a",
        library_dir / f"lib{library_name}.dylib",
        library_dir / f"{library_name}.lib",
    )
    return any(candidate.exists() for candidate in candidates) or any(
        library_dir.glob(f"lib{library_name}.so.*"))


def _get_exported_library_flags(
        package_prefix: Path, package_name: str) -> Tuple[List[str], List[str]]:
    """Read linkable targets from an ament package's primary export set."""
    export_directory = package_prefix / "share" / package_name / "cmake"
    export_files = export_directory.glob(
        f"export_{package_name}Export-*.cmake")
    exported_locations: List[str] = []
    for export_file in export_files:
        export_text = export_file.read_text(encoding="utf-8")
        exported_locations.extend(re.findall(
            r'IMPORTED_LOCATION_[A-Z]+ "\$\{_IMPORT_PREFIX\}/([^"]+)"',
            export_text,
        ))

    library_directories: List[str] = []
    libraries_to_link: List[str] = []
    for relative_location in exported_locations:
        library_path = package_prefix / relative_location
        if not library_path.is_file():
            continue
        library_directory = str(library_path.parent)
        if library_directory not in library_directories:
            library_directories.append(library_directory)
        linker_name = f":{library_path.name}"
        if linker_name not in libraries_to_link:
            libraries_to_link.append(linker_name)
    return library_directories, libraries_to_link


def get_exported_ros_library_flags(package_name: str) -> Tuple[List[str], List[str]]:
    """Resolve a ROS package's primary exported libraries through ament metadata."""
    from ament_index_python.packages import (
        get_package_share_directory,
        PackageNotFoundError,
    )

    try:
        package_prefix = Path(
            get_package_share_directory(package_name)).parent.parent
    except PackageNotFoundError:
        return [], []
    return _get_exported_library_flags(package_prefix, package_name)


def try_get_ros_dependency_info(dep_name: str, lm) -> Optional[Dict[str, Any]]:
    from ament_index_python.packages import (
        get_package_share_directory,
        PackageNotFoundError
    )

    include_dirs = []
    lib_dirs = []
    libs_to_link = []
    try:
        share_directory = get_package_share_directory(dep_name)
        info = lm.load_package_file(share_directory)
        version = info.get("Version", None)

        prefix_dir = Path(share_directory).parent.parent
        dep_include_dir = prefix_dir / "include" / dep_name
        include_dirs.append(str(dep_include_dir))
        lib_dirs.append(str(prefix_dir / "lib"))
        if (dep_include_dir / f"{dep_name}" / "msg").is_dir() \
                or (dep_include_dir / f"{dep_name}" / "srv").is_dir() \
                or (dep_include_dir / f"{dep_name}" / "action").is_dir():
            library_name = f"{dep_name}__rosidl_typesupport_cpp"
        else:
            library_name = dep_name
        if _is_linkable_library(prefix_dir / "lib", library_name):
            libs_to_link.append(library_name)
        return {
            "Name": dep_name,
            "Version": version,
            "IncludeDirs": include_dirs,
            "LibDirs": lib_dirs,
            "LibsToLink": libs_to_link
        }
    except PackageNotFoundError:
        return None


def try_get_system_dependency_info(dep_name: str, lm) -> Optional[Dict[str, Any]]:
    pkg_search_name = dep_name.replace('1g-dev', '') \
        .replace('-dev', '').replace('eigen', 'eigen3')

    include_dirs = []
    lib_dirs = []
    libs_to_link = []

    if sys.platform.startswith("win"):
        # Windows-specific logic to find include and lib directories
        # This is a placeholder; actual implementation may vary based on the system setup
        # TODO: Implement Windows-specific logic to find include and lib directories
        return

    cflags = subprocess.check_output(["pkg-config", "--cflags-only-I", pkg_search_name]).decode("utf-8").strip()
    libs_L = subprocess.check_output(["pkg-config", "--libs-only-L", pkg_search_name]).decode("utf-8").strip()
    libs_l = subprocess.check_output(["pkg-config", "--libs-only-l", pkg_search_name]).decode("utf-8").strip()

    version = subprocess.check_output(["pkg-config", "--modversion", pkg_search_name]).decode("utf-8").strip()

    # Parsiranje i dodavanje u liste ako putanje postoje
    if cflags:
        include_dirs.extend([p[2:] for p in cflags.split() if p.startswith("-I")])
    if libs_L:
        lib_dirs.extend([p[2:] for p in libs_L.split() if p.startswith("-L")])
    if libs_l:
        libs_to_link.extend([p[2:] for p in libs_l.split() if p.startswith("-l")])

    return {
        "Name": dep_name,
        "Version": version,
        "IncludeDirs": include_dirs,
        "LibDirs": lib_dirs,
        "LibsToLink": libs_to_link
    }
