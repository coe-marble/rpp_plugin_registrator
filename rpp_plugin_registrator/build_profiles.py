"""Compiler profiles shared by registration, the CLI and the GUI."""

BUILD_PROFILES = (
    ("Debug", "Debug"),
    ("Release", "Release"),
    ("ReleaseWithSymbols", "RelWithDebInfo"),
    ("OptimizedRelease", "OptimizedRelease"),
)


def normalize_build_type(value: str) -> str:
    # Keep the persisted CMake-compatible name for existing symbol-rich builds.
    if value == "ReleaseWithSymbols":
        return "RelWithDebInfo"
    if value not in {profile for _, profile in BUILD_PROFILES}:
        raise ValueError("Build type must be Debug, Release, ReleaseWithSymbols "
                         "(RelWithDebInfo), or OptimizedRelease")
    return value


def build_type_label(value: str | None) -> str:
    return next((label for label, profile in BUILD_PROFILES if profile == value), value or "Unknown")


def compiler_flags(value: str, *, windows=False) -> list[str]:
    profile = normalize_build_type(value)
    if windows:
        return {
            "Debug": ["/Od", "/Z7"],
            "Release": ["/O2", "/DNDEBUG"],
            "RelWithDebInfo": ["/O2", "/Z7", "/DNDEBUG"],
            # MSVC has no /O3 option.
            "OptimizedRelease": ["/O2", "/DNDEBUG"],
        }[profile]
    return {
        "Debug": ["-O0", "-g"],
        "Release": ["-O2", "-DNDEBUG"],
        "RelWithDebInfo": ["-O2", "-g", "-DNDEBUG"],
        "OptimizedRelease": ["-O3", "-DNDEBUG"],
    }[profile]
