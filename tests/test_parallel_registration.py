"""Exercise scheduling and failures with compiler/generator boundaries mocked."""

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, Lock, get_ident
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from rpp_plugin_registrator import library_manager as libraries
from rpp_plugin_registrator import type_registration as type_builds
from rpp_plugin_registrator.plugin_descriptors.core import PluginInfo, PluginTypeInfo


@pytest.fixture
def library(tmp_path, monkeypatch, caplog):
    types = tmp_path / "plugin_types"
    types.mkdir()
    (types / "support.capnp").write_text("@0xabcdefabcdefabcd;\n")
    (types / "base.capnp").write_text('using Support = import "support.capnp";\n')
    (types / "child.capnp").write_text('using Base = import "base.capnp";\n')
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    names = ["First", "Second", "Third"]
    for name in names:
        (plugins / f"{name}.hpp").touch()
    (tmp_path / "plugins.json").write_text(json.dumps({
        "PluginTypes": [{"Path": "plugin_types/child.capnp"}, {"Path": "plugin_types/base.capnp"}],
        "Plugins": [{"Path": f"plugins/{name}.hpp", "Name": name} for name in names],
    }))
    manager = libraries.LibraryManager.__new__(libraries.LibraryManager)
    manager.get_library_path = Mock(return_value=tmp_path)
    manager.is_valid_plugin_library = Mock(return_value=True)
    manager.add_to_manifest = Mock()
    manager._record_completed_library_registration_version = Mock()
    monkeypatch.setattr(libraries, "compute_library_registration_status",
                        Mock(return_value=SimpleNamespace(blocking_dependencies=[])))
    monkeypatch.setattr(libraries.rp, "get_app_capnp_interfaces_path", lambda: tmp_path / "registered")
    monkeypatch.setattr(libraries.rp, "get_setting", lambda name: "RelWithDebInfo")
    monkeypatch.setattr(libraries.ptyp_reg_api, "load_registry", lambda: {})
    # Capture directly so runner logging settings cannot disable or hide records.
    registration_logger = logging.Logger("test.rpp.registration", level=logging.INFO)
    registration_logger.propagate = False
    registration_logger.addHandler(caplog.handler)
    monkeypatch.setattr(libraries, "logger", registration_logger)
    owner = get_ident()
    type_order, published, stages = [], [], {}

    def register_type(source, *args, **kwargs):
        assert get_ident() == owner
        type_order.append(source.stem)
        return [{"PluginTypeName": f"examples::{source.stem}"}]

    def request(source, *args, **kwargs):
        assert type_order == ["support", "base", "child"]
        assert get_ident() == owner
        assert kwargs["plugin_name"] == source.stem
        return PluginInfo(info={"ClassName": source.stem, "SourceFile": str(source),
                                "SourceLanguage": "cpp"}, build_type=kwargs["build_type"])

    def publish(info, *args, **kwargs):
        assert get_ident() == owner
        published.append(info.info["ClassName"])
        assert "prepared" in kwargs

    manager._plugin_registration_request = Mock(side_effect=request)
    manager._validate_plugin_info = Mock(side_effect=lambda info, *args, **kwargs: info)
    manager.register_plugin = Mock(side_effect=publish)
    monkeypatch.setattr(libraries.ptyp_reg_api, "register_plugin_type_from_source", register_type)
    return SimpleNamespace(manager=manager, path=tmp_path, owner=owner, type_order=type_order,
                           published=published, stages=stages, names=names)


@pytest.mark.parametrize("bootstrap", [True, False], ids=["bundled", "linked"])
def test_empty_bootstrap_library_refresh_includes_shared_schemas(library, monkeypatch, bootstrap, caplog):
    libraries_path = library.path / "libraries"
    library_path = (libraries_path if bootstrap else library.path / "linked") / "rpp_common"
    library_path.mkdir(parents=True)
    (library_path / "plugins.json").write_text(json.dumps({"PluginTypes": [], "Plugins": []}))
    bundled_root = library.path / "bundled"
    bundled_library = bundled_root / "rpp_common"
    bundled_library.mkdir(parents=True)
    (bundled_library / "anot.capnp").write_text("# Supporting annotations\n")
    (bundled_library / "msgs.capnp").write_text("# Shared message structs\n")
    (bundled_library / "controller.capnp").write_text(
        'using Anot = import "rpp_common/anot.capnp";\n'
        'using Msgs = import "rpp_common/msgs.capnp";\n')
    library.manager.get_library_path.return_value = library_path
    monkeypatch.setattr(libraries.rp, "get_app_libraries_path", lambda: libraries_path)
    monkeypatch.setattr(libraries.ptyp_reg_api, "_bundled_plugin_type_sources",
                        lambda: {"rpp_common": sorted(bundled_library.glob("*.capnp"))})
    register_type = Mock(wraps=libraries.ptyp_reg_api.register_plugin_type_from_source)
    monkeypatch.setattr(libraries.ptyp_reg_api, "register_plugin_type_from_source", register_type)

    library.manager.refresh_plugin_library("rpp_common")

    assert library.type_order == (["anot", "msgs", "controller"] if bootstrap else [])
    library.manager._record_completed_library_registration_version.assert_called_once_with(library_path)
    library.manager._plugin_registration_request.assert_not_called()
    if bootstrap:
        assert "Type registration order:\n  plugin_types/anot.capnp\n  plugin_types/msgs.capnp\n  plugin_types/controller.capnp" in caplog.text
        assert "[types 1/3] Preparing plugin_types/anot.capnp" in caplog.text
        assert "[types 2/3] Finished plugin_types/msgs.capnp:" in caplog.text
        assert str(bundled_root) not in caplog.text
        assert "../" not in caplog.text
        plugins = json.loads((library_path / "plugins.json").read_text())
        assert {entry["Path"] for entry in plugins["PluginTypes"]} == {
            "plugin_types/anot.capnp", "plugin_types/msgs.capnp", "plugin_types/controller.capnp"}
        for call in register_type.call_args_list:
            copied_source = call.args[0]
            assert copied_source.parent == library_path / "plugin_types"
            assert copied_source.read_bytes() == (bundled_library / copied_source.name).read_bytes()

        # Once bootstrapped, refresh uses the standalone library's own sources.
        local_messages = library_path / "plugin_types" / "msgs.capnp"
        local_messages.write_text("# Local library edit\n")
        (bundled_library / "msgs.capnp").write_text("# Changed installed bundle\n")
        library.manager.refresh_plugin_library("rpp_common")
        assert local_messages.read_text() == "# Local library edit\n"
    else:
        assert not (library_path / "plugin_types").exists()


def test_ordered_types_barrier_bounded_builds_serial_publish_and_progress(library, monkeypatch, caplog):
    gate, lock = Barrier(2), Lock()
    active = maximum = 0
    finished, worker_threads, events = [], set(), []

    def build(info):
        nonlocal active, maximum
        assert library.type_order == ["support", "base", "child"]
        assert not library.published
        name = info.info["ClassName"]
        with lock:
            active += 1
            maximum = max(maximum, active)
            worker_threads.add(get_ident())
        if name in {"First", "Second"}:
            gate.wait(timeout=5)
        stage = Mock()
        with lock:
            library.stages[name] = stage
            finished.append(name)
            active -= 1
        return stage

    monkeypatch.setattr(libraries, "prepare_cpp_plugin", build)
    original_publish = library.manager.register_plugin.side_effect

    def publish(*args, **kwargs):
        assert len(finished) == 3
        original_publish(*args, **kwargs)

    library.manager.register_plugin.side_effect = publish

    def observe(event):
        assert get_ident() == library.owner
        events.append(event)

    caplog.set_level(logging.INFO)
    library.manager.refresh_plugin_library("examples", jobs=2, build_type="OptimizedRelease", progress=observe)
    assert maximum == 2
    assert len(worker_threads) == 2
    assert library.owner not in worker_threads
    assert library.published == library.names
    assert [event.phase for event in events if event.completed == event.total] == ["types", "plugin_builds", "publish"]
    assert [event.completed for event in events if event.phase == "plugin_builds"] == [0, 1, 2, 3]
    for stage in library.stages.values():
        stage.discard.assert_called_once_with()
    library.manager._record_completed_library_registration_version.assert_called_once_with(library.path)
    assert "Found 2 plugin type files" in caplog.text
    assert ("Type registration order:\n  plugin_types/support.capnp\n"
            "  plugin_types/base.capnp\n  plugin_types/child.capnp") in caplog.text
    assert str(library.path) not in caplog.text
    assert "Found plugin examples::First [cpp]" in caplog.text
    assert "OptimizedRelease" in caplog.text
    assert "[build 3/3] Ready:" in caplog.text
    assert "[publish 3/3] Registered examples::Third" in caplog.text
    assert [event.item for event in events if event.phase == "types" and event.status == "succeeded"] == [
        "plugin_types/support.capnp", "plugin_types/base.capnp", "plugin_types/child.capnp"]


def test_interrupt_cancels_queued_builds_before_waiting_for_workers(library, monkeypatch):
    started, release = Event(), Event()
    validated = []

    def validate(info, *args, **kwargs):
        validated.append(info.info["ClassName"])
        started.set()
        assert release.wait(timeout=5)
        return info

    class Executor(ThreadPoolExecutor):
        def shutdown(self, wait=True, *, cancel_futures=False):
            if cancel_futures:
                # Release the active validation after queued work is cancelled.
                super().shutdown(wait=False, cancel_futures=True)
                release.set()
            super().shutdown(wait=wait, cancel_futures=cancel_futures)

    def interrupt(futures):
        assert started.wait(timeout=5)
        raise KeyboardInterrupt

    compiler = Mock()
    monkeypatch.setattr(libraries, "ThreadPoolExecutor", Executor)
    monkeypatch.setattr(libraries, "as_completed", interrupt)
    monkeypatch.setattr(libraries, "prepare_cpp_plugin", compiler)
    library.manager._validate_plugin_info.side_effect = validate
    try:
        with pytest.raises(KeyboardInterrupt):
            library.manager.refresh_plugin_library("examples", jobs=1)
    finally:
        release.set()
    assert validated == ["First"]
    compiler.assert_not_called()
    library.manager.register_plugin.assert_not_called()
    library.manager._record_completed_library_registration_version.assert_not_called()


def test_type_failure_prevents_all_plugin_work(library, monkeypatch):
    compiler = Mock()
    monkeypatch.setattr(libraries, "prepare_cpp_plugin", compiler)
    monkeypatch.setattr(libraries.ptyp_reg_api, "register_plugin_type_from_source",
                        Mock(side_effect=ValueError("bad schema")))
    events = []
    with pytest.raises(ValueError, match="bad schema"):
        library.manager.refresh_plugin_library("examples", jobs=3, progress=events.append)
    compiler.assert_not_called()
    library.manager._plugin_registration_request.assert_not_called()
    library.manager.register_plugin.assert_not_called()
    library.manager._record_completed_library_registration_version.assert_not_called()
    assert events[-1].phase == "types"
    assert events[-1].status == "failed"


@pytest.mark.parametrize("throw", [True, False])
def test_build_failure_joins_workers_cleans_stages_and_never_marks_complete(library, monkeypatch, throw):
    gate = Barrier(2)
    finished = []

    def build(info):
        name = info.info["ClassName"]
        if name in {"First", "Second"}:
            gate.wait(timeout=5)
        finished.append(name)
        if name == "First":
            raise ValueError("compiler failed")
        stage = Mock()
        library.stages[name] = stage
        return stage

    monkeypatch.setattr(libraries, "prepare_cpp_plugin", build)
    with pytest.warns(UserWarning, match="compiler failed"):
        if throw:
            with pytest.raises(ValueError, match="compiler failed"):
                library.manager.refresh_plugin_library("examples", jobs=2)
        else:
            library.manager.refresh_plugin_library("examples", jobs=2, throw=False)
    if throw:
        assert {"First", "Second"} <= set(finished) <= set(library.names)
    else:
        assert set(finished) == set(library.names)
    assert library.published == ([] if throw else ["Second", "Third"])
    for stage in library.stages.values():
        stage.discard.assert_called_once_with()
    library.manager._record_completed_library_registration_version.assert_not_called()


@pytest.mark.parametrize("failure_stage", ["validation", "compilation"])
def test_first_plugin_failure_stops_queued_builds(library, monkeypatch, failure_stage):
    error = RuntimeError("first plugin failed")
    compiler = Mock(side_effect=error if failure_stage == "compilation" else None)
    if failure_stage == "validation":
        library.manager._validate_plugin_info.side_effect = error
    monkeypatch.setattr(libraries, "prepare_cpp_plugin", compiler)
    events = []

    with pytest.warns(UserWarning, match="first plugin failed"):
        with pytest.raises(RuntimeError, match="first plugin failed") as caught:
            library.manager.refresh_plugin_library("examples", jobs=1, progress=events.append)

    assert caught.value is error
    library.manager._validate_plugin_info.assert_called_once()
    if failure_stage == "compilation":
        compiler.assert_called_once()
        assert compiler.call_args.args[0].info["ClassName"] == "First"
    else:
        compiler.assert_not_called()
    library.manager.register_plugin.assert_not_called()
    library.manager._record_completed_library_registration_version.assert_not_called()
    assert events[-1].phase == "plugin_builds"
    assert events[-1].item == "examples::First"
    assert events[-1].status == "failed"


def test_python_failure_cancels_queued_cpp_builds_and_cleans_running_stage(library, monkeypatch):
    started, release = Event(), Event()
    request = library.manager._plugin_registration_request.side_effect
    error = ValueError("Python validation failed")
    stage = Mock()
    compiled = []

    def mixed_request(*args, **kwargs):
        info = request(*args, **kwargs)
        if info.info["ClassName"] == "Second":
            info.info["SourceLanguage"] = "python"
        return info

    def validate(info, *args, **kwargs):
        if info.info["ClassName"] == "Second":
            assert get_ident() == library.owner
            assert started.wait(timeout=5)
            raise error
        return info

    def build(info):
        compiled.append(info.info["ClassName"])
        started.set()
        assert release.wait(timeout=5)
        return stage

    class Executor(ThreadPoolExecutor):
        def shutdown(self, wait=True, *, cancel_futures=False):
            if cancel_futures:
                super().shutdown(wait=False, cancel_futures=True)
                release.set()
            super().shutdown(wait=wait, cancel_futures=cancel_futures)

    monkeypatch.setattr(libraries, "ThreadPoolExecutor", Executor)
    monkeypatch.setattr(libraries, "prepare_cpp_plugin", build)
    library.manager._plugin_registration_request.side_effect = mixed_request
    library.manager._validate_plugin_info.side_effect = validate
    try:
        with pytest.warns(UserWarning, match="Python validation failed"):
            with pytest.raises(ValueError, match="Python validation failed") as caught:
                library.manager.refresh_plugin_library("examples", jobs=1)
    finally:
        release.set()

    assert caught.value is error
    assert compiled == ["First"]
    stage.discard.assert_called_once_with()
    library.manager.register_plugin.assert_not_called()
    library.manager._record_completed_library_registration_version.assert_not_called()


def test_python_validation_and_publication_stay_on_caller_thread(library, monkeypatch):
    request = library.manager._plugin_registration_request.side_effect

    def python_request(*args, **kwargs):
        info = request(*args, **kwargs)
        info.info["SourceLanguage"] = "python"
        return info

    def validate(info, *args, **kwargs):
        assert get_ident() == library.owner
        return info

    def publish(info, *args, **kwargs):
        assert get_ident() == library.owner
        assert "prepared" not in kwargs
        library.published.append(info.info["ClassName"])

    compiler = Mock(side_effect=AssertionError("Python must not compile"))
    monkeypatch.setattr(libraries, "prepare_cpp_plugin", compiler)
    library.manager._plugin_registration_request.side_effect = python_request
    library.manager._validate_plugin_info.side_effect = validate
    library.manager.register_plugin.side_effect = publish
    library.manager.refresh_plugin_library("examples", jobs=3)
    assert library.published == library.names
    compiler.assert_not_called()


def test_duplicate_plugin_identity_is_rejected_before_builds(library, monkeypatch):
    request = library.manager._plugin_registration_request.side_effect

    def duplicate(*args, **kwargs):
        info = request(*args, **kwargs)
        info.info["ClassName"] = "SameClass"
        return info

    library.manager._plugin_registration_request.side_effect = duplicate
    compiler = Mock()
    monkeypatch.setattr(libraries, "prepare_cpp_plugin", compiler)
    with pytest.raises(ValueError, match="Duplicate plugin class"):
        library.manager.refresh_plugin_library("examples", jobs=3)
    compiler.assert_not_called()
    library.manager.register_plugin.assert_not_called()


@pytest.fixture
def staged_types(library, monkeypatch):
    published, stages = [], {}

    def prepare(source, library_name, *, type_builds, **options):
        assert get_ident() == library.owner
        assert not stages  # No compiler starts while schemas are still changing.
        library.type_order.append(source.stem)
        info = {"ClassName": source.stem, "Library": library_name,
                "PluginTypeName": f"{library_name}::{source.stem}", "SourceFile": str(source)}

        def publish():
            assert get_ident() == library.owner
            published.append(source.stem)

        type_builds.add(PluginTypeInfo(info=info, build_type=options["build_type"]),
                        publish, compile_cpp=True)
        return [info]

    def persist(*args):
        assert get_ident() == library.owner

    writer = Mock(side_effect=persist)
    monkeypatch.setattr(libraries.ptyp_reg_api, "register_plugin_type_from_source", prepare)
    monkeypatch.setattr(type_builds.rp, "get_app_registry_json_path", lambda: library.path / "registry.json")
    monkeypatch.setattr(type_builds, "write_json", writer)
    return SimpleNamespace(published=published, stages=stages, writer=writer)


@pytest.mark.parametrize("jobs", [1, 2, 4])
def test_type_compilers_use_job_limit_after_preparation_and_publish_before_plugins(
        library, staged_types, monkeypatch, jobs):
    gate, lock = Barrier(min(jobs, 3)), Lock()
    active = maximum = 0
    finished = []

    def build(info):
        nonlocal active, maximum
        assert library.type_order == ["support", "base", "child"]
        assert not staged_types.published
        assert get_ident() != library.owner
        name = info.info["ClassName"]
        with lock:
            active += 1
            maximum = max(maximum, active)
        if name in library.type_order[:min(jobs, 3)]:
            gate.wait(timeout=5)
        stage = Mock()

        def publish_binary():
            assert get_ident() == library.owner
            assert set(finished) == set(library.type_order)

        stage.publish.side_effect = publish_binary
        with lock:
            staged_types.stages[name] = stage
            finished.append(name)
            active -= 1
        return stage

    def build_plugin(info):
        assert staged_types.published == ["support", "base", "child"]
        assert staged_types.writer.call_count == 1
        return Mock()

    monkeypatch.setattr(type_builds, "prepare_cpp_plugin_interface", build)
    monkeypatch.setattr(libraries, "prepare_cpp_plugin", build_plugin)
    library.manager.refresh_plugin_library("examples", jobs=jobs)
    assert maximum == min(jobs, 3)
    assert library.published == library.names
    for stage in staged_types.stages.values():
        stage.publish.assert_called_once_with()
        stage.discard.assert_called_once_with()


def test_type_compile_failure_cleans_stages_and_prevents_all_publication_and_plugins(
        library, staged_types, monkeypatch):
    gate = Barrier(2)

    def build(info):
        name = info.info["ClassName"]
        if name in {"support", "base"}:
            gate.wait(timeout=5)
        if name == "base":
            raise RuntimeError("type compiler failed")
        stage = Mock()
        staged_types.stages[name] = stage
        return stage

    compiler = Mock()
    monkeypatch.setattr(type_builds, "prepare_cpp_plugin_interface", build)
    monkeypatch.setattr(libraries, "prepare_cpp_plugin", compiler)
    with pytest.raises(RuntimeError, match="type compiler failed"):
        library.manager.refresh_plugin_library("examples", jobs=2)
    compiler.assert_not_called()
    assert not staged_types.published
    staged_types.writer.assert_not_called()
    library.manager.add_to_manifest.assert_not_called()
    library.manager._record_completed_library_registration_version.assert_not_called()
    for stage in staged_types.stages.values():
        stage.publish.assert_not_called()
        stage.discard.assert_called_once_with()


@pytest.mark.parametrize("failed_type", ["support", "base"])
def test_first_type_compile_failure_stops_queued_types(
        library, staged_types, monkeypatch, failed_type):
    attempted = []
    error = RuntimeError("first type compiler failed")

    def build(info):
        name = info.info["ClassName"]
        attempted.append(name)
        if name == failed_type:
            raise error
        stage = Mock()
        staged_types.stages[name] = stage
        return stage

    compiler = Mock()
    events = []
    monkeypatch.setattr(type_builds, "prepare_cpp_plugin_interface", build)
    monkeypatch.setattr(libraries, "prepare_cpp_plugin", compiler)
    with pytest.raises(RuntimeError, match="first type compiler failed") as caught:
        library.manager.refresh_plugin_library("examples", jobs=1, progress=events.append)

    assert caught.value is error
    assert attempted == library.type_order[:library.type_order.index(failed_type) + 1]
    compiler.assert_not_called()
    library.manager._plugin_registration_request.assert_not_called()
    library.manager.add_to_manifest.assert_not_called()
    library.manager.register_plugin.assert_not_called()
    library.manager._record_completed_library_registration_version.assert_not_called()
    staged_types.writer.assert_not_called()
    assert not staged_types.published
    assert events[-1].phase == "types"
    assert events[-1].item == f"plugin_types/{failed_type}.capnp"
    assert events[-1].status == "failed"
    for stage in staged_types.stages.values():
        stage.publish.assert_not_called()
        stage.discard.assert_called_once_with()


def test_type_preparation_failure_never_starts_a_compiler(library, staged_types, monkeypatch):
    prepare = libraries.ptyp_reg_api.register_plugin_type_from_source

    def fail_on_child(source, *args, **options):
        if source.stem == "child":
            raise ValueError("bad child schema")
        return prepare(source, *args, **options)

    compiler = Mock()
    monkeypatch.setattr(type_builds, "prepare_cpp_plugin_interface", compiler)
    monkeypatch.setattr(libraries.ptyp_reg_api, "register_plugin_type_from_source", fail_on_child)
    with pytest.raises(ValueError, match="bad child schema"):
        library.manager.refresh_plugin_library("examples", jobs=4)
    compiler.assert_not_called()
    assert not staged_types.published
    staged_types.writer.assert_not_called()


def test_type_preparation_defers_compilation_and_registry_records(tmp_path, monkeypatch):
    registrator = libraries.ptyp_reg_api
    actions = []
    clock = [0.0]
    monkeypatch.setattr(type_builds, "monotonic", lambda: clock[0])
    registration_logger = Mock()
    monkeypatch.setattr(registrator, "logger", registration_logger)
    build_logger = Mock()
    monkeypatch.setattr(type_builds, "logger", build_logger)
    description = PluginTypeInfo(info={
        "SourceFile": str(tmp_path / "Example.capnp"), "Library": "examples",
        "ClassName": "Example", "PluginTypeName": "examples::Example",
    }, build_type="Debug")
    batch = type_builds.TypeRegistrationBatch({}, jobs=2)
    scaffold = Mock()
    monkeypatch.setattr(registrator, "SCAFFOLD_LANGUAGES", ["all"])
    monkeypatch.setattr(registrator, "register_plugin_type_dispatch",
                        Mock(return_value=SimpleNamespace(success=True, register_data=None)))
    monkeypatch.setattr(registrator, "scaffold_and_generate_from_description", scaffold)
    monkeypatch.setattr(registrator, "build_registry_plugin_type_entry", lambda info: dict(info))
    monkeypatch.setattr(registrator.rp, "get_app_registry_plugin_type_json_path",
                        lambda name: tmp_path / "Example.json")
    monkeypatch.setattr(registrator.rp, "get_app_registry_json_path", lambda: tmp_path / "registry.json")
    record_writer = Mock(side_effect=lambda *args, **kwargs: actions.append("type record"))
    monkeypatch.setattr(registrator, "write_json", record_writer)
    monkeypatch.setattr(type_builds, "write_json", lambda *args: actions.append("registry"))
    stage = Mock()

    def compile_interface(description):
        clock[0] += 2.0
        return stage

    stage.publish.side_effect = lambda: actions.append("shared library")
    compiler = Mock(side_effect=compile_interface)
    monkeypatch.setattr(type_builds, "prepare_cpp_plugin_interface", compiler)

    registrator.register_plugin_type(description, batch.registry, type_builds=batch)
    scaffold.assert_called_once_with(description, compile_cpp=False)
    compiler.assert_not_called()
    record_writer.assert_not_called()
    # Waiting for other preparations/builds must not inflate the compilation time.
    clock[0] += 1000.0
    batch.finish()
    compiler.assert_called_once_with(description)
    assert actions == ["shared library", "type record", "registry"]
    stage.discard.assert_called_once_with()
    registration_logger.info.assert_called_with(
        "Registered plugin type %s (%s)", "examples::Example", "Debug")
    build_logger.info.assert_called_with(
        "Built plugin type %s in %.2fs", "examples::Example", pytest.approx(2.0))
