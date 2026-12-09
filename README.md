# rpp_plugin_registrator

RPP library registration, metadata validation, and interface/adapter generation.

Library registration and refresh support bounded C++ compilation:

```bash
rpp library register /path/to/library --link --jobs 4 --build-type OptimizedRelease
rpp library refresh my_library --jobs 4 --build-type ReleaseWithSymbols
```

The CLI refreshes libraries in the order given and stops on the first failure.
After generator updates, list `rpp_common` before its consumers:

```bash
rpp library refresh rpp_common more_dynamics more_sensors --jobs 4
```

Initialization copies bundled schemas into each standalone library's
`plugin_types/` directory and declares their relative paths in `plugins.json`.
Refreshing an older bootstrap library with no type entries creates these local
copies first; subsequent refreshes use them as ordinary library sources.
Registry migration updates the copies from the installed `rpp_common` package.
Refreshing `rpp_common` also regenerates shared message wrappers such as
`Wrench3D` and `Odometry3D`, which must match the generated adapters' response
ownership API. Logs show paths such as `plugin_types/msgs.capnp`.

The GUI offers a **Build profile** dropdown and **Compile jobs** selector.
Jobs default to 4 and apply to both C++ type interfaces and plugin builds.
Cap'n Proto imports determine schema preparation order, including local supporting
schemas. Once every schema and adapter has been generated, C++ type interfaces
compile in parallel. Their shared libraries and registry entries are published
serially after all type builds succeed, before plugin builds start. Independent
C++ plugins then compile and extract metadata in parallel. Python imports,
schema parsing, generation and registry publication stay on the caller thread.

| Profile | GCC/Clang flags | MSVC flags |
| --- | --- | --- |
| Debug | `-O0 -g` | `/Od /Z7` |
| Release | `-O2 -DNDEBUG` | `/O2 /DNDEBUG` |
| ReleaseWithSymbols | `-O2 -g -DNDEBUG` | `/O2 /Z7 /DNDEBUG` |
| OptimizedRelease | `-O3 -DNDEBUG` | `/O2 /DNDEBUG` |

`RelWithDebInfo` is accepted as an alias for ReleaseWithSymbols and remains the
stored name for compatibility. MSVC has no `/O3` option. The registry default
is `Release`. CLI refreshes reuse recorded profiles and use the registry
default when a profile has not been recorded.
Release builds use a temporary symbol-rich build for metadata inspection before
the final optimized build.

Registration uses `RppLogger` with native logging. Logs list discovered schemas
and plugins, schema order, profiles, worker count, tagged compiler output,
completion counts, failures and elapsed time. The GUI also shows progress for
types, plugin builds and publication. Elapsed times appear on completed C++ build
messages and the final library refresh summary. A failed type prevents all plugin builds;
a failed plugin build drains workers and cleans temporary artifacts before
returning. With default error handling, build failures prevent plugin
publication. Failed refreshes do not record a completed registration version.
Schema order is printed one file per line with paths relative to the library's
source directory, including bundled libraries. Ctrl-C
cancels queued plugin builds before waiting for active workers and cleaning up.

Documentation is maintained in `rpp_docs`:

- [Registry, registration, and upgrades](../../rpp_docs/docs/registry.md).
- [Plugin types and interfaces](../../rpp_docs/docs/plugins-and-plugin-types.md).
- [CLI reference](../../rpp_docs/docs/cli.md).

[Read the guide on GitHub](https://github.com/coe-marble/rpp_docs/blob/develop/docs/registry.md).
