from pathlib import Path
import re
from rpp_plugin_registrator.registry_config import get_app_capnp_interfaces_path
from rpp_plugin_registrator.schema_paths import schema_relative_path


def fix_capnp_includes(file_path: Path) -> None:
    pattern = r'#include\s+"([^"\n]+\.capnp\.h)"'

    content = file_path.read_text(encoding="utf-8")

    import_root = get_app_capnp_interfaces_path()
    library_names = {path.name for path in import_root.iterdir() if path.is_dir()}

    def generated_include(match: re.Match) -> str:
        included_path = match.group(1)
        if included_path.split("/", 1)[0] in library_names:
            return f'#include "capnp_gen/{included_path}"'
        # Sibling and ../ includes already resolve within the generated tree.
        return match.group(0)

    new_content = re.sub(pattern, generated_include, content)
    file_path.write_text(new_content, encoding="utf-8")


def scaffold_capnp_stubs(source_file: Path, lib_name: str, output_path: Path,
                         capnp_language: str, language_dir_name: str) -> Path:

    capnp_dir = output_path / language_dir_name / "capnp_gen" / lib_name
    relative_path = schema_relative_path(source_file, lib_name)
    generated_root = output_path / language_dir_name / "capnp_gen"
    (capnp_dir / relative_path.parent).mkdir(parents=True, exist_ok=True)

    # use capnp compile to generate the C++ stubs
    # Wait for completion of the subprocess to ensure that the generated files are available before proceeding
    import subprocess

    root_dir = get_app_capnp_interfaces_path()
    # Compile in the registered tree so relative imports retain their context.
    # src-prefix preserves library/subdirectory names in the generated output.
    cmd = ["capnp", "compile", "--src-prefix", str(root_dir),
           f"-o{capnp_language}:{generated_root}", f"-I{root_dir}", str(source_file)]
    try:
        subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except subprocess.CalledProcessError as error:
        full_command = " ".join(error.cmd)
        details = error.stderr.decode("utf-8", errors="replace")
        raise RuntimeError(
            f"Failed to compile Cap'n Proto schema: {full_command}\n{details}") from error

    generated_header = capnp_dir / relative_path.parent / f"{source_file.name}.h"
    if not generated_header.exists():
        raise RuntimeError(f"Expected generated file {generated_header} not found")
    fix_capnp_includes(generated_header)


    return capnp_dir
