"""Plan Cap'n Proto registration without loading schemas or running generators."""

from pathlib import Path
import re
from collections.abc import Iterable

from .schema_paths import schema_relative_path

_TOKENS = re.compile(r'"(?:\\.|[^"\\])*"|\#[^\n]*|//[^\n]*|/\*[\s\S]*?\*/')
_IMPORT = re.compile(r'\bimport\s+"([^"\n]+)"')


def schema_registration_order(sources: Iterable[Path], library_root: Path,
                              library: str, registered_root: Path) -> list[Path]:
    """Include local supporting imports, reject cycles/missing imports, dependencies first."""
    root = Path(library_root).resolve()
    declared = list(dict.fromkeys(Path(source).resolve() for source in sources))
    candidates = list(dict.fromkeys([*declared, *(path for path in (root / "plugin_types").rglob("*")
                                                if path.is_file() and path.suffix.lower() == ".capnp")]))
    qualified = {}
    for path in candidates:
        name = f"{library}/{schema_relative_path(path, library).as_posix()}"
        if name in qualified and qualified[name] != path.resolve():
            raise ValueError(f"Multiple schemas map to the registered import {name!r}")
        qualified[name] = path.resolve()
    registered_root = Path(registered_root).resolve()
    state, stack, ordered = {}, [], []

    def resolve(source: Path, imported: str) -> Path | None:
        name = imported.lstrip("/")
        if name.startswith("capnp/"):
            return None  # Standard Cap'n Proto annotations/schemas.
        if name in qualified:
            return qualified[name]
        if name.startswith(library + "/"):
            raise ValueError(f"Missing local Cap'n Proto import {imported!r} required by {source}")
        options = [source.parent / imported, root / "plugin_types" / name, root / name]
        for option in options:
            path = option.resolve()
            if path.is_relative_to(root) and path.is_file():
                return path
        external = [(registered_root / name).resolve(),
                    (registered_root / library / schema_relative_path(source, library).parent / imported).resolve()]
        if any(path.is_relative_to(registered_root) and not path.is_relative_to(registered_root / library)
               and path.is_file() for path in external):
            return None
        raise ValueError(f"Missing Cap'n Proto import {imported!r} required by {source}")

    def visit(source: Path) -> None:
        if state.get(source) == "done":
            return
        if state.get(source) == "visiting":
            cycle = stack[stack.index(source):] + [source]
            raise ValueError("Cap'n Proto import cycle: " + " -> ".join(str(path) for path in cycle))
        state[source] = "visiting"
        stack.append(source)
        # Remove comments while preserving quoted paths that contain // or /*.
        text = _TOKENS.sub(lambda match: match[0] if match[0].startswith('"') else " ",
                           source.read_text(encoding="utf-8"))
        for imported in _IMPORT.findall(text):
            dependency = resolve(source, imported)
            if dependency is not None:
                visit(dependency)
        stack.pop()
        state[source] = "done"
        ordered.append(source)

    for source in declared:
        visit(source)
    return ordered
