"""Plugin-manager logic exercised with mocked Qt modules, never native PyQt."""

import importlib.util
import os
from pathlib import Path
import sys
from threading import Thread
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, Mock, call
import xml.etree.ElementTree as ET

import pytest

from rpp_common.logger import RppLogger
from rpp_plugin_registrator.registration_progress import RegistrationProgress


@pytest.fixture
def gui(monkeypatch):
    """Load the production manager against test doubles without importing PyQt."""
    qt = SimpleNamespace(
        ItemDataRole=SimpleNamespace(ToolTipRole=3, UserRole=256),
        ItemFlag=SimpleNamespace(ItemIsEnabled=1, ItemIsSelectable=2),
        ConnectionType=SimpleNamespace(QueuedConnection=object()),
    )
    core = ModuleType("PyQt6.QtCore")
    core.Qt = qt
    core.pyqtSignal = Mock(side_effect=lambda *_: Mock())
    core.pyqtSlot = lambda *_: lambda function: function
    core.QSignalBlocker = MagicMock()
    graphics = ModuleType("PyQt6.QtGui")
    graphics.QTextCursor = Mock()
    graphics.QTextCursor.MoveOperation.End = object()

    class MainWindow:
        def __init__(self, parent=None):
            self._status_bar = Mock()

        def statusBar(self):
            return self._status_bar

        def width(self):
            return 905

        def findChildren(self, widget_type):
            return self._buttons

    widgets = ModuleType("PyQt6.QtWidgets")
    widgets.QMainWindow = MainWindow
    widgets.QDialog = object
    widgets.QPushButton = Mock()
    widgets.QProgressBar = Mock()
    widgets.QTableWidget = Mock()
    widgets.QTableWidget.return_value.isEnabled.return_value = True
    widgets.QTableWidgetItem = Mock(side_effect=lambda text: Mock(text=Mock(return_value=text)))
    widgets.QAbstractItemView = SimpleNamespace(
        SelectionMode=SimpleNamespace(SingleSelection=1),
        SelectionBehavior=SimpleNamespace(SelectRows=1),
        EditTrigger=SimpleNamespace(NoEditTriggers=0),
    )
    widgets.__all__ = [name for name in vars(widgets) if name.startswith("Q")]

    def load_ui(filename, window):
        # Use the real UI's object names; mock widget behavior, not application logic.
        window._buttons = []
        for element in ET.parse(filename).findall(".//widget"):
            control = MagicMock(name=element.get("name"))
            control.isEnabled.return_value = True
            setattr(window, element.get("name"), control)
            if element.get("class") == "QPushButton":
                window._buttons.append(control)
        combo = window.libraryBuildTypeComboBox
        combo.count.side_effect = lambda: combo.addItem.call_count
        combo.findData.return_value = 1

    uic = ModuleType("PyQt6.uic")
    uic.loadUi = Mock(side_effect=load_ui)
    package = ModuleType("PyQt6")
    package.__path__ = []
    package.QtCore, package.QtGui, package.QtWidgets, package.uic = core, graphics, widgets, uic
    for module in (package, core, graphics, widgets, uic):
        monkeypatch.setitem(sys.modules, module.__name__, module)

    source = Path(__file__).parents[1] / "rpp_plugin_registrator/qt/plugin_manager.py"
    spec = importlib.util.spec_from_file_location(
        "rpp_plugin_registrator.qt._mocked_plugin_manager_controls", source)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def window(gui, monkeypatch):
    monkeypatch.setattr(gui.RPPPluginManager, "load_plugins", lambda self: setattr(self, "plugins", {}))
    monkeypatch.setattr(gui.RPPPluginManager, "select_library", Mock())
    widget = gui.RPPPluginManager(Mock())
    try:
        yield widget
    finally:
        widget._log_subscription.close()


def test_profiles_and_parallel_options_reach_both_registration_operations(window, gui, tmp_path, monkeypatch):
    combo = window.libraryBuildTypeComboBox
    assert combo.addItem.call_args_list == [
        call("Debug", "Debug"), call("Release", "Release"),
        call("ReleaseWithSymbols", "RelWithDebInfo"), call("OptimizedRelease", "OptimizedRelease")]
    combo.findData.assert_called_once_with("Release")
    combo.setCurrentIndex.assert_called_once_with(combo.findData.return_value)
    index, flags, role = combo.setItemData.call_args_list[3].args
    assert index == 3
    assert ("/O2" if os.name == "nt" else "-O3") in flags.split()
    assert role == gui.QtCore.Qt.ItemDataRole.ToolTipRole
    combo.currentData.return_value = "OptimizedRelease"
    window.libraryJobsSpinBox.value.return_value = 4
    monkeypatch.setattr(window, "_do_fn", lambda run, finish: run())
    monkeypatch.setattr(window, "get_active_library", lambda: "examples")
    window.register_plugin_library(path=tmp_path, link_install=True)
    window.refresh_library()
    register = window.lib_manager.register_plugin_library.call_args
    refresh = window.lib_manager.refresh_plugin_library.call_args
    assert register.args == (tmp_path,)
    assert refresh.args == ("examples",)
    assert register.kwargs["link_register"] is True
    assert refresh.kwargs["throw"] is True
    for invocation in (register, refresh):
        assert invocation.kwargs["build_type"] == "OptimizedRelease"
        assert invocation.kwargs["jobs"] == 4
        assert callable(invocation.kwargs["progress"])


def test_registered_table_shows_actual_build_profile(window, monkeypatch):
    monkeypatch.setattr(window, "get_active_library", lambda: "examples")
    window.plugins = {"examples": {"examples::Type": [
        {"Name": "First", "BuildType": "RelWithDebInfo"},
        {"Name": "Second", "BuildType": "OptimizedRelease"},
    ]}}
    window.refresh_plugin_table()
    items = {(invocation.args[0], invocation.args[1]): invocation.args[2]
             for invocation in window.pluginTableWidget.setItem.call_args_list}
    assert items[0, 4].text() == "ReleaseWithSymbols"
    assert items[1, 4].text() == "OptimizedRelease"


def test_worker_logging_and_phase_progress_are_queued_for_gui(window, gui):
    queued = gui.QtCore.Qt.ConnectionType.QueuedConnection
    window.log_received.connect.assert_called_once_with(window.log, queued)
    window.registration_progress.connect.assert_called_once_with(window._on_registration_progress, queued)
    cursor = gui.QTextCursor.return_value
    cursor.insertText.reset_mock()
    progress = RegistrationProgress("plugin_builds", 2, 3, "examples::Second")

    def worker():
        RppLogger("rpp_plugin_registrator", use_native=True).info("[%s] compiler output", "First")
        window.registration_progress.emit(progress)

    thread = Thread(target=worker)
    thread.start()
    thread.join(timeout=5)
    assert not thread.is_alive()
    window.log_received.emit.assert_called_once_with("[First] compiler output")
    window.registration_progress.emit.assert_called_once_with(progress)
    cursor.insertText.assert_not_called()
    window.registrationProgressBar.setValue.assert_not_called()

    # Exercise the connected application handlers explicitly. Qt's event
    # dispatcher is mocked and is not something this unit test validates.
    window.log(window.log_received.emit.call_args.args[0])
    window._on_registration_progress(progress)
    assert "[First] compiler output" in cursor.insertText.call_args.args[0]
    window.registrationProgressBar.setRange.assert_called_with(0, 3)
    window.registrationProgressBar.setValue.assert_called_once_with(2)
    text = window.statusBar().showMessage.call_args.args[0]
    assert "Compile plugins: 2/3" in text
    assert "examples::Second" in text


def test_build_controls_are_locked_until_operation_finishes(window, gui, monkeypatch):
    callbacks = []
    monkeypatch.setattr(gui, "do_in_thread", lambda parent, run, finish: callbacks.append(finish))
    finished = Mock()
    window._do_fn(Mock(), finished)
    assert window.libraryBuildTypeComboBox.setEnabled.call_args_list == [call(False)]
    assert window.libraryJobsSpinBox.setEnabled.call_args_list == [call(False)]
    callbacks[0](None, None)
    assert window.libraryBuildTypeComboBox.setEnabled.call_args_list == [call(False), call(True)]
    assert window.libraryJobsSpinBox.setEnabled.call_args_list == [call(False), call(True)]
    assert not window.do_in_progress
    finished.assert_called_once_with(None, None)
