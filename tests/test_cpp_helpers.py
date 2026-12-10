import sys
import tempfile
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock

import pytest

from rpp_plugin_registrator.library_manager import LibraryManager
from rpp_plugin_registrator.plugin_registrator import cpp, cpp_helpers

from rpp_plugin_registrator.plugin_registrator.cpp_helpers import (
    _get_exported_library_flags,
    _is_linkable_library,
    get_cpp_include_flags,
    get_default_ros_dependencies,
)


class TestLinkableLibrary:
    def test_header_only_package_is_not_linked(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            assert not (_is_linkable_library(Path(temporary_directory), "header_only"))

    def test_shared_library_is_linked(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            library_directory = Path(temporary_directory)
            (library_directory / "librpp_test.so").touch()

            assert _is_linkable_library(library_directory, "rpp_test")

    def test_exported_ament_library_is_linked_by_exact_filename(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            package_prefix = Path(temporary_directory)
            cmake_directory = package_prefix / "share" / "test_package" / "cmake"
            cmake_directory.mkdir(parents=True)
            library_directory = package_prefix / "lib"
            library_directory.mkdir()
            (library_directory / "libtest_core.so").touch()
            (cmake_directory / "export_test_packageExport-noconfig.cmake").write_text(
                'IMPORTED_LOCATION_NOCONFIG "${_IMPORT_PREFIX}/lib/libtest_core.so"\n',
                encoding="utf-8",
            )

            library_dirs, libraries = _get_exported_library_flags(
                package_prefix, "test_package")

            assert library_dirs == [str(library_directory)]
            assert libraries == [":libtest_core.so"]


def test_default_ros_dependencies_link_rclcpp_template_dependencies(tmp_path, monkeypatch):
    ros_prefix = tmp_path / "ros"
    (ros_prefix / "include" / "rclcpp" / "rclcpp").mkdir(parents=True)
    library_path = tmp_path / "plugin_library"
    (library_path / "include").mkdir(parents=True)

    # Keep this dependency-resolution test independent of a ROS installation.
    ament = ModuleType("ament_index_python")
    packages = ModuleType("ament_index_python.packages")
    packages.get_package_share_directory = lambda name: str(ros_prefix / "share" / name)
    ament.packages = packages
    monkeypatch.setitem(sys.modules, "ament_index_python", ament)
    monkeypatch.setitem(sys.modules, "ament_index_python.packages", packages)

    dependencies = get_default_ros_dependencies(str(library_path))

    assert {
        "rclcpp", "rcl", "rmw", "tracetools",
        "libstatistics_collector", "statistics_msgs__rosidl_typesupport_cpp",
    } <= set(dependencies["LibsToLink"])
    assert dependencies["LibDirs"] == [str(ros_prefix / "lib")]
    assert str(library_path / "include") in dependencies["IncludeDirs"]


@pytest.fixture
def ros_installation(tmp_path, monkeypatch):
    prefix = tmp_path / "ros"
    (prefix / "include").mkdir(parents=True)
    packages = ModuleType("ament_index_python.packages")
    packages.get_package_share_directory = lambda name: str(prefix / "share" / name)
    packages.PackageNotFoundError = LookupError
    ament = ModuleType("ament_index_python")
    ament.packages = packages
    monkeypatch.setitem(sys.modules, "ament_index_python", ament)
    monkeypatch.setitem(sys.modules, "ament_index_python.packages", packages)
    monkeypatch.setattr(cpp_helpers, "get_setting", lambda name: True)
    monkeypatch.setattr(cpp_helpers.sys, "platform", "linux")
    return prefix, packages


def test_ros_headers_are_system_includes_and_project_headers_keep_warnings(tmp_path, ros_installation):
    prefix, _ = ros_installation
    project = tmp_path / "project" / "include"
    generated = tmp_path / "generated"
    ros_headers = prefix / "include"
    similar_prefix = prefix / "include_custom"

    flags = get_cpp_include_flags([
        str(project), str(ros_headers), str(ros_headers / "rosidl_runtime_cpp"),
        str(similar_prefix), str(generated),
    ])

    assert flags == [
        f"-I{project}", "-isystem", str(ros_headers),
        "-isystem", str(ros_headers / "rosidl_runtime_cpp"),
        f"-I{similar_prefix}", f"-I{generated}",
    ]


@pytest.mark.parametrize("platform,ros_enabled", [("linux", False), ("win32", True)])
def test_ordinary_include_flags_do_not_require_ros_metadata(monkeypatch, ros_installation, platform, ros_enabled):
    prefix, packages = ros_installation
    monkeypatch.setattr(cpp_helpers.sys, "platform", platform)
    monkeypatch.setattr(cpp_helpers, "get_setting", lambda name: ros_enabled)
    packages.get_package_share_directory = Mock(side_effect=AssertionError("Unexpected ROS lookup"))

    assert get_cpp_include_flags([str(prefix / "include")]) == [f"-I{prefix / 'include'}"]
    packages.get_package_share_directory.assert_not_called()


def test_missing_ros_metadata_preserves_ordinary_include_flags(ros_installation):
    prefix, packages = ros_installation
    packages.get_package_share_directory = Mock(side_effect=LookupError("rclpy"))

    assert get_cpp_include_flags([str(prefix / "include")]) == [f"-I{prefix / 'include'}"]


@pytest.mark.parametrize("urls", [
    "<url>https://example.org/bondcpp</url>",
    '<url type="website">https://example.org/bondcpp</url>',
    '<url type="website">https://example.org/bondcpp</url>'
    '<url type="bugtracker">https://example.org/bondcpp/issues</url>',
])
def test_ros_dependency_lookup_accepts_package_urls(ros_installation, urls):
    prefix, _ = ros_installation
    package_directory = prefix / "share" / "bondcpp"
    package_directory.mkdir(parents=True)
    (package_directory / "package.xml").write_text(
        f"<package><name>bondcpp</name><version>4.0.0</version>{urls}</package>",
        encoding="utf-8",
    )
    manager = LibraryManager.__new__(LibraryManager)

    dependency = cpp_helpers.try_get_ros_dependency_info("bondcpp", manager)

    assert dependency["Version"] == "4.0.0"
    assert manager.load_package_file(package_directory)["URL"] == "https://example.org/bondcpp"


def test_plugin_compilation_uses_system_flags_for_ros_headers(tmp_path, monkeypatch, ros_installation):
    prefix, _ = ros_installation
    generated = tmp_path / "generated"
    project = tmp_path / "project" / "include"
    ros_headers = prefix / "include" / "rclcpp"
    wrapped = tmp_path / "Source__.cpp"
    monkeypatch.setattr(cpp, "wrap_cpp_source_to_plugin_structure", Mock(return_value=wrapped))
    monkeypatch.setattr(cpp, "get_cpp_imports_for_rpp", lambda: [str(generated)])
    monkeypatch.setattr(cpp, "get_cpp_imports_and_libraries_for_library", Mock(return_value=(
        [str(project), str(ros_headers)], [], ["rclcpp", "rcl", "tracetools"])))
    monkeypatch.setattr(cpp, "get_plugin_type_shared_library_flags", lambda name: [])
    compiler = Mock(return_value=(None, [], tmp_path / "Source.so"))
    monkeypatch.setattr(cpp, "_compile_rpp_file", compiler)

    cpp.compile_cpp_plugin(
        source_file=tmp_path / "source.hpp", library_name="example",
        plugin_type_name="interfaces::Source", plugin_type_library="interfaces",
        out_dir=tmp_path, class_name="Source", build_type="Debug")

    assert compiler.call_args.kwargs["import_flags"] == [
        f"-I{generated}", f"-I{project}", "-isystem", str(ros_headers),
    ]
