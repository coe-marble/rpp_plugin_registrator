from __future__ import annotations

import logging
import sys

from rpp_plugin_registrator.library_manager import LibraryManager


def __getattr__(name: str):
    if name == "RPPPluginManager":
        from .qt.plugin_manager import RPPPluginManager

        return RPPPluginManager
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def main() -> int:
    try:
        from PyQt6.QtWidgets import QApplication

        from .qt.plugin_manager import RPPPluginManager
    except ModuleNotFoundError as error:
        if not (error.name == "PyQt6" or (error.name or "").startswith("PyQt6.")):
            raise
        logging.getLogger(__name__).error(
            "The plugin manager GUI requires PyQt6. "
            "Install it with rpp_dev/setup.sh --install --with-pyqt6."
        )
        return 1

    app = QApplication(sys.argv)
    manager = LibraryManager()
    window = RPPPluginManager(manager)
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
