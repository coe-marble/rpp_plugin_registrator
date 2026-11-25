import os
from pathlib import Path
import re

from .registry_config import get_app_capnp_interfaces_path


def schema_relative_path(source_file: str | Path, library: str) -> Path:
    """Preserve paths below plugin_types in the registered schema tree."""
    source = Path(source_file).absolute()
    registered_root = get_app_capnp_interfaces_path() / library
    if source.is_relative_to(registered_root):
        return source.relative_to(registered_root)
    for parent in source.parents:
        if parent.name == "plugin_types":
            return source.relative_to(parent)
    return Path(source.name)


def relative_registered_imports(source_text: str, registered_file: Path) -> str:
    """Resolve library imports relative to their registered schema's directory."""
    import_root = get_app_capnp_interfaces_path()

    def relative_import(match: re.Match) -> str:
        imported_path = match.group(1).lstrip("/")
        if imported_path.startswith(".") or imported_path.startswith("capnp/"):
            return match.group(0)
        library_name = imported_path.split("/", 1)[0]
        if not (import_root / library_name).is_dir():
            # Local relative imports and Cap'n Proto's system imports stay intact.
            return match.group(0)
        target = import_root / imported_path
        relative_path = Path(os.path.relpath(target, registered_file.parent)).as_posix()
        return f'import "{relative_path}"'

    return re.sub(r'\bimport\s+"([^"\n]+)"', relative_import, source_text)
