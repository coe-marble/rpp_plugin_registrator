
import errno
import json
import os
from pathlib import Path
import re
from typing import Dict, Any, List, Optional, Tuple
import shutil
import sys
import subprocess
from dataclasses import dataclass
from tempfile import TemporaryDirectory

from rpp_plugin_registrator.build_profiles import compiler_flags, normalize_build_type
from rpp_common.logger import RppLogger

logger = RppLogger("rpp_plugin_registrator", use_native=True)

from rpp_plugin_registrator.registry_config import (
    get_app_interfaces_path,
    get_app_registry_path,
    get_setting
)

from rpp_plugin_registrator.plugin_descriptors.core import (
    PluginInfo, PluginRegisterData, PluginRegistrationResult, PluginTypeInfo
)


from .cpp_helpers import (
    dummy_cpp_plugin_source_for_debug_symbols,
    gdb_analyze_source_template,
    get_cpp_imports_and_libraries_for_library,
    get_cpp_imports_for_rpp,
    get_cpp_include_flags,
    get_dependency_source_files_for_compilation,
    get_plugin_type_shared_library_path,
    get_plugin_type_shared_library_flags,
    get_cpp_shared_libraries_path,
    get_rpp_cpp_shared_libraries,
    create_tmp_dir_for_compilation,
    register_cpp_plugin_source,
    register_cpp_plugin_type_source
)


class CppCompilationError(RuntimeError):
    def __init__(self, class_name: str, diagnostics: str):
        # Diagnostics are already streamed; keep them available without replaying them.
        self.diagnostics = diagnostics
        super().__init__(f"Failed to compile C++ plugin '{class_name}'. See compiler output above.")


def wrap_cpp_source_to_plugin_type_structure(source_file: str,
        out_dir: Path, class_name: str, lib_name: str) -> str:
    wrapped_source = register_cpp_plugin_type_source()
    source = wrapped_source.format(class_name=class_name,
            plugin_type_source_file=Path(source_file).absolute().as_posix(), lib_name=lib_name)
    dest_file = out_dir / f"{class_name}__.cpp"
    with open(dest_file, "w", encoding="utf-8") as f:
        f.write(source)
    return str(dest_file)


def wrap_cpp_source_to_plugin_structure(source_file: str,
        out_dir: Path, class_name: str, lib_name: str, plugin_type: str) -> str:
    wrapped_source = register_cpp_plugin_source()
    # The wrapper lives in system temp. Quoted includes inside the plugin still
    # resolve relative to the plugin header included here.
    source = wrapped_source.format(class_name=class_name,
            lib_namespace="", plugin_type=plugin_type,
            source_file=Path(source_file).absolute().as_posix())
    dest_file = out_dir / f"{class_name}__.cpp"
    with open(dest_file, "w", encoding="utf-8") as f:
        f.write(source)
    return str(dest_file)


def _compile_rpp_file(source_files: List[str], out_dir: Path,
        import_flags: List[str],  linked_libs: List[str], class_name: str,
        suppress_warnings: bool = True, as_shared_lib: bool = True,
        print_to_console: bool = False, verbose: bool = False,
        build_type: Optional[str] = None) -> Tuple[Optional[str], List[str], Path]:
    build_type = normalize_build_type(build_type or get_setting("BUILD_TYPE"))
    build_flags = compiler_flags(build_type, windows=sys.platform.startswith("win"))
    try:
        warning_flags = ["-Wno-unused-variable"] if suppress_warnings else []
        source_file = source_files[0]  # Assuming the first source file is the main one
        shared_lib_flags = []
        if as_shared_lib:
            (out_dir / f"{class_name}.build.json").unlink(missing_ok=True)
            out_file_path = out_dir / f"{class_name}.so"
            if sys.platform.startswith("win"):
                shared_lib_flags = ["/LD", "/nologo", "/EHsc"]
            else:
                shared_lib_flags = ["-shared", "-fPIC"]
        else:
            out_file_path = out_dir / f"{class_name}.out"

        out_file_flag = ["-o", str(out_file_path)]
        if sys.platform.startswith("win"):
            compile_cmd = ["cl"] + build_flags + shared_lib_flags \
                    + import_flags + warning_flags + out_file_flag + source_files + linked_libs
        else:
            compile_cmd = ["g++", "-std=c++17"] + build_flags + shared_lib_flags \
                    + import_flags + warning_flags + out_file_flag + source_files + linked_libs

        if verbose:
            print(f"Full compile command:\n{' '.join(compile_cmd)}\n\n")
        logger.debug("Compiling %s (%s)", class_name, build_type)
        if print_to_console:
            result = subprocess.run(compile_cmd, check=True)
        else:
            # Tag output so simultaneous compilers remain readable in CLI/GUI.
            logger.debug("Command: %s", subprocess.list2cmdline(compile_cmd))
            output = []
            with subprocess.Popen(compile_cmd, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True, bufsize=1) as process:
                for line in process.stdout:
                    output.append(line)
                    logger.info("[%s] %s", class_name, line.rstrip())
                returncode = process.wait()
            if returncode:
                raise subprocess.CalledProcessError(returncode, compile_cmd,
                    stderr="".join(output).encode())
            result = subprocess.CompletedProcess(compile_cmd, returncode, stderr=b"")
        if result.returncode != 0:
            return f"Compilation failed for plugin class '{class_name}'" \
                + f" in file '{source_file}': {result.stderr.decode()}", compile_cmd, out_file_path
    except subprocess.CalledProcessError as e:
        full_command = " ".join(compile_cmd)
        diagnostics = e.stderr or e.output or b""
        if isinstance(diagnostics, bytes):
            diagnostics = diagnostics.decode("utf-8", errors="replace")
        return f"Error during compilation of class '{class_name}'" \
            + f" in file '{source_file}'.\nCommand: {full_command}" \
            + f"\nError: {str(e)}\n{diagnostics}", compile_cmd, out_file_path
    if as_shared_lib:
        (out_dir / f"{class_name}.build.json").write_text(
            json.dumps({"build_type": build_type}), encoding="utf-8")
    logger.debug("Compiled %s (%s)", class_name, build_type)
    return None, compile_cmd, out_file_path


def _get_common_cpp_linker_flags() -> List[str]:
    return ["-Wl,-z,defs", "-lcapnp", "-lcapnp-rpc", "-lkj", "-lkj-async"]



def compile_cpp_plugin_type(source_file:str, plugin_type_info: PluginTypeInfo,
        out_dir: Path, suppress_warnings: bool = True,
        print_to_console: bool = False, verbose: bool = False,
        build_type: Optional[str] = None) -> Tuple[Optional[str], List[str], Path]:

    info = plugin_type_info.info
    class_name = info.get("ClassName")
    plugin_type_library = info.get("Library")
    imports = get_cpp_imports_for_rpp()
    linked_libs = _get_common_cpp_linker_flags()
    rpp_cpp_core_path, runtime_libraries = \
        get_rpp_cpp_shared_libraries()

    linked_libs += [f"-L{rpp_cpp_core_path}", *(f"-l{library}" for library in runtime_libraries)]

    use_ros2 = get_setting("USE_ROS2_COMPILATION")
    if use_ros2:
        linked_libs += ["-DUSE_ROS2_COMPILATION=1"]

    wrapped = wrap_cpp_source_to_plugin_type_structure(source_file,
            out_dir, class_name, plugin_type_library)
    source_files = [str(wrapped)]
    dependencies = get_dependency_source_files_for_compilation(
            plugin_type_library=plugin_type_library,
            dependencies=plugin_type_info.parse_data.dependencies)
    for dep in dependencies:
        if dep not in source_files:
            source_files.append(dep)

    return _compile_rpp_file(
        source_files=source_files,
        out_dir=out_dir,
        import_flags=[f"-I{imp}" for imp in imports],
        linked_libs=linked_libs,
        class_name=class_name,
        suppress_warnings=suppress_warnings,
        print_to_console=print_to_console,
        verbose=verbose,
        build_type=build_type
    )

def compile_cpp_plugin(source_file: PluginInfo,
        library_name: str, plugin_type_name: str, plugin_type_library: str,
        out_dir: Path, class_name: str = None, suppress_warnings: bool = True,
        print_to_console: bool = False, verbose: bool = False,
        build_type: Optional[str] = None) -> Tuple[Optional[str], List[str], Path]:
    if class_name is None:
        class_name = Path(source_file).stem
    wrapped = wrap_cpp_source_to_plugin_structure(source_file,
            out_dir, class_name, library_name, plugin_type_name)
    imports = get_cpp_imports_for_rpp()
    includes, lib_dirs, libs_to_link = \
        get_cpp_imports_and_libraries_for_library(library_name)
    linked_libs = _get_common_cpp_linker_flags()
    flags = get_plugin_type_shared_library_flags(plugin_type_name)
    linked_libs += flags
    linked_libs += [f"-L{lib_dir}" for lib_dir in lib_dirs]
    linked_libs += [f"-l{lib}" for lib in libs_to_link]
    imports += includes

    return _compile_rpp_file(
        source_files=[str(wrapped)],
        out_dir=out_dir,
        class_name=class_name,
        import_flags=get_cpp_include_flags(imports),
        linked_libs=linked_libs,
        suppress_warnings=suppress_warnings,
        print_to_console=print_to_console,
        verbose=verbose,
        build_type=build_type
    )

def validation_build_type(build_type: Optional[str] = None) -> str:
    # GDB reads type information from the plugin, even for a Release install.
    requested = normalize_build_type(build_type if build_type is not None else get_setting("BUILD_TYPE"))
    return "Debug" if requested in {"Release", "OptimizedRelease"} else requested


def _has_compiled_profile(directory: Path, class_name: str, build_type: str) -> bool:
    try:
        profile = json.loads((directory / f"{class_name}.build.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return (isinstance(profile, dict) and
            (directory / f"{class_name}.so").is_file() and
            profile.get("build_type") == build_type)


def _publish_compiled_library(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        source.replace(destination)
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
        # A registry on another filesystem still needs an atomic replacement.
        with TemporaryDirectory(prefix=".rpp-publish-", dir=destination.parent) as directory:
            staged = Path(directory) / destination.name
            shutil.copy2(source, staged)
            staged.replace(destination)


@dataclass
class PreparedCppPlugin:
    result: PluginRegistrationResult
    source: Path
    destination: Path
    directory: Path

    def publish(self) -> None:
        _publish_compiled_library(self.source, self.destination)

    def discard(self) -> None:
        shutil.rmtree(self.directory, ignore_errors=True)


def register_cpp_plugin(plugin_info: PluginInfo) -> PluginRegistrationResult:
    prepared = prepare_cpp_plugin(plugin_info)
    try:
        prepared.publish()
        return prepared.result
    finally:
        prepared.discard()


def prepare_cpp_plugin(plugin_info: PluginInfo) -> PreparedCppPlugin:
    """Compile and inspect one independent plugin, without publishing registry files."""
    directory = plugin_info.validation_data.compilation_directory
    if directory is None or not directory.is_dir():
        directory = create_tmp_dir_for_compilation(plugin_info.info["ClassName"])
    try:
        return _prepare_cpp_plugin(plugin_info, directory)
    except BaseException:
        shutil.rmtree(directory, ignore_errors=True)
        raise


def _prepare_cpp_plugin(plugin_info: PluginInfo, tmp_out_dir: Path) -> PreparedCppPlugin:
    """
    Registers a C++ plugin based on the provided description.

    Args:
        description (Dict[str, Any]): A dictionary containing the plugin description.
    """
    description = plugin_info.info
    source_file = description.get("SourceFile")
    class_name = description.get("ClassName")
    library = description.get("Library")
    requested_profile = normalize_build_type(plugin_info.build_type or get_setting("BUILD_TYPE"))
    validation_profile = validation_build_type(requested_profile)
    if not _has_compiled_profile(tmp_out_dir, class_name, validation_profile):
        plugin_type_library = plugin_info.validation_data.plugin_type_library
        plugin_type = plugin_info.validation_data.plugin_type
        compile_error, _, _ = compile_cpp_plugin(
            source_file=source_file,
            library_name=library,
            plugin_type_library=plugin_type_library,
            plugin_type_name=plugin_type,
            out_dir=tmp_out_dir,
            class_name=class_name,
            suppress_warnings=True,
            build_type=validation_profile
        )
        if compile_error:
            raise CppCompilationError(class_name, compile_error)

    shared_libs_path = get_cpp_shared_libraries_path(description.get("Library"), is_plugin=True)
    dest_path = shared_libs_path / f"{class_name}.so"
    shared_lib_path = tmp_out_dir / f"{class_name}.so"
    metadata = extract_plugin_metadata(shared_lib_path, class_name)
    # Debug and RelWithDebInfo already have usable symbols and can be reused.
    # Release needs a separate final build after metadata extraction.
    if requested_profile in {"Release", "OptimizedRelease"}:
        compile_error, _, _ = compile_cpp_plugin(
            source_file=source_file,
            library_name=library,
            plugin_type_library=plugin_info.validation_data.plugin_type_library,
            plugin_type_name=plugin_info.validation_data.plugin_type,
            out_dir=tmp_out_dir,
            class_name=class_name,
            build_type=requested_profile,
        )
        if compile_error:
            raise CppCompilationError(class_name, compile_error)
    registry_path = get_app_registry_path()
    dest_path_relative = dest_path.relative_to(registry_path)
    plugin_type_shared_lib_path = get_plugin_type_shared_library_path(
        plugin_info.validation_data.plugin_type_library,
        plugin_info.validation_data.plugin_type_class_name
    )
    result = PluginRegistrationResult(
        success=True,
        message=f"C++ plugin '{class_name}' registered successfully.",
        register_data=PluginRegisterData(
            plugin_shared_library_path=str(dest_path_relative),
            plugin_type_shared_library_path=str(plugin_type_shared_lib_path),
            plugin_metadata=metadata,
            build_type=requested_profile,
        )
    )
    return PreparedCppPlugin(result, shared_lib_path, dest_path, tmp_out_dir)

def unregister_cpp_plugin(plugin_info: Dict[str, Any]) -> bool:
    """
    Unregisters a C++ plugin based on the provided plugin information.

    Args:
        plugin_info (Dict[str, Any]): A dictionary containing the plugin information.
    """
    shared_libs_path = get_cpp_shared_libraries_path(plugin_info.get("Library"), is_plugin=True)
    dest_path = shared_libs_path / f"{plugin_info.get('ClassName')}.so"
    if dest_path.exists():
        dest_path.unlink()
    return True


@dataclass
class PreparedCppPluginType:
    source: Path
    destination: Path
    directory: Path

    def publish(self) -> None:
        _publish_compiled_library(self.source, self.destination)

    def discard(self) -> None:
        shutil.rmtree(self.directory, ignore_errors=True)


def generate_cpp_plugin_interface(plugin_type_info: PluginTypeInfo) -> None:
    prepared = prepare_cpp_plugin_interface(plugin_type_info)
    try:
        prepared.publish()
    finally:
        prepared.discard()


def prepare_cpp_plugin_interface(plugin_type_info: PluginTypeInfo) -> PreparedCppPluginType:
    """Compile a generated type interface without installing its shared library."""
    description = plugin_type_info.info
    class_name = description.get("ClassName")
    lib_name = description.get("Library")
    hpp_source_file = get_app_interfaces_path() / "cpp" / "rpp_plugin_types" / lib_name / f"{class_name}.hpp"
    registration_profile = normalize_build_type(plugin_type_info.build_type or get_setting("BUILD_TYPE"))
    tmp_out_dir = create_tmp_dir_for_compilation(class_name)
    try:
        compile_error, _, _ = compile_cpp_plugin_type(
            source_file=hpp_source_file,
            plugin_type_info=plugin_type_info,
            out_dir=tmp_out_dir,
            suppress_warnings=True,
            build_type=registration_profile
        )
        if compile_error:
            raise CppCompilationError(class_name, compile_error)
        destination = (get_cpp_shared_libraries_path(description["Library"], is_plugin=False) /
                       f"{class_name}.so")
        return PreparedCppPluginType(tmp_out_dir / f"{class_name}.so", destination, tmp_out_dir)
    except BaseException:
        shutil.rmtree(tmp_out_dir, ignore_errors=True)
        raise

def remove_cpp_plugin_interface(plugin_type_info: PluginTypeInfo) -> None:
    """
    Unregisters a C++ plugin interface based on the provided plugin type information.

    Args:
        plugin_type_info (Dict[str, Any]): A dictionary containing the plugin type information.
    """
    # For now, we don't have any specific unregistration logic for C++ plugin interfaces.
    # This function is a placeholder for future implementation.
    return None


def extract_plugin_metadata(shared_lib_path: Path, class_name: str) -> dict:

    info_str = get_cpp_plugin_info_string_from_debug_symbols(shared_lib_path, class_name)

    if "[ERROR DURING GDB ANALYSIS]" in info_str:
        raise RuntimeError(f"Error during GDB analysis of plugin class '{class_name}' "
            + f"in shared library '{shared_lib_path}': {info_str}")

    #
    result = re.search(r"RESULT_START(.*?)RESULT_END", info_str, re.DOTALL)

    result_str = result.group(1).strip() if result else ""
    result = json.loads(result_str) if result_str else {}

    return result



def get_cpp_plugin_info_string_from_debug_symbols(
            shared_lib_path: Path, class_name: str) -> str:
    with TemporaryDirectory(prefix=f"rpp-gdb-{class_name}-") as directory:
        return _inspect_cpp_plugin(shared_lib_path.absolute(), class_name, Path(directory))


def _inspect_cpp_plugin(shared_lib_path: Path, class_name: str, path: Path) -> str:
    dummy_source = dummy_cpp_plugin_source_for_debug_symbols()
    gdb_source = gdb_analyze_source_template()
    dummy_source_file = path / f"dummy_{class_name}.cpp"
    with open(dummy_source_file, "w", encoding="utf-8") as f:
        dummy_source_formatted = dummy_source.format(
            plugin_source_file=str(shared_lib_path),
            class_name=class_name
        )
        f.write(dummy_source_formatted)

    compile_error, _, out_file = _compile_rpp_file(
        source_files=[str(dummy_source_file)],
        out_dir=path,
        import_flags=[],
        linked_libs=[f"-L{shared_lib_path.parent}", f"-l:{shared_lib_path.name}"],
        class_name=f"dummy_{class_name}",
        suppress_warnings=True,
        as_shared_lib=False,
        build_type="Debug"
    )

    gdb_source_file = path / f"gdb_analyze_{class_name}.gdb"
    with open(gdb_source_file, "w", encoding="utf-8") as f:
        gdb_source_formatted = gdb_source.format(
            dummy_file_path=str(out_file),
            so_path=str(shared_lib_path),
            class_name=class_name
        )
        f.write(gdb_source_formatted)
    if compile_error:
        raise CppCompilationError(f"dummy_{class_name}", compile_error)

    gdb_cmd = ["gdb", "-batch", "-x", str(gdb_source_file)]
    logger.debug("Inspecting %s metadata with GDB", class_name)
    gdb_env = os.environ.copy()
    rpp_cpp_core_path = get_setting("RPP_CPP_CORE_PATH")
    if rpp_cpp_core_path:
        existing_library_path = gdb_env.get("LD_LIBRARY_PATH")
        gdb_env["LD_LIBRARY_PATH"] = os.pathsep.join(
            filter(None, [rpp_cpp_core_path, existing_library_path]))
    try:
        result = subprocess.run(
            gdb_cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=gdb_env)
        if result.returncode != 0:
            raise RuntimeError(
                f"GDB analysis failed for plugin class '{class_name}' "
                 + f"in shared library '{shared_lib_path}': {result.stderr.decode()}")
        output = result.stdout.decode()
        if result.stderr:
            output += "\n" + result.stderr.decode()
        logger.debug("Finished GDB inspection of %s", class_name)
    except Exception as e:
        full_command = " ".join(gdb_cmd)
        raise RuntimeError(
            f"Error during GDB analysis of plugin class '{class_name}' "
             + f"in shared library '{shared_lib_path}'."
             + f"\nCommand: {full_command}\nError: {str(e)}") from e
    return output
