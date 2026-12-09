# gpj2cmake

Converts a Green Hills gbuild project tree (`default.gpj` and everything it
references) into native CMake targets, so the GHS libraries become part of your
CMake dependency graph instead of an opaque `gbuild` custom target.
Python 3.8+, standard library only.

```
python gpj2cmake.py path/to/default.gpj -o cmake/ghs/CMakeLists.txt
```

Then add this to your main `CMakeLists.txt`:

```cmake
add_subdirectory(cmake/ghs)          # or include(cmake/ghs/CMakeLists.txt)
target_link_libraries(my_app PRIVATE ghs::mylib)
```

## One file or one per folder?

By default everything goes into **one generated file**. That's best if the
`.gpj` files stay the source of truth and you regenerate.

With `--split` you get **one `CMakeLists.txt` next to each `[Library]` /
`[Program]` .gpj**, which suits a permanent migration where people maintain
the CMake by hand:

```
python gpj2cmake.py default.gpj --split -o CMakeLists.txt --dry-run   # see what it writes
python gpj2cmake.py default.gpj --split -o CMakeLists.txt
```

- `--output` becomes the top-level file. It defines `ghs_common` and the macro
  variables, then calls `add_subdirectory()` for each folder.
- `.gpj` files that share a folder share its `CMakeLists.txt`.
  `[Project]`/`[Subproject]` levels get no file of their own. Their options
  are folded into the targets, and their files' options go into the
  `CMakeLists.txt` of the target that compiles them (source properties are
  per directory in CMake).
- Folders outside the top-level file's folder get an explicit binary
  directory: `add_subdirectory(<path> _gpj/<name>)`.
- gpj2cmake never overwrites a file it did not generate (checked by the first
  line). It stops and lists them instead, unless you pass `--force`.

## What it maps

| gbuild                                   | CMake                                                  |
|------------------------------------------|--------------------------------------------------------|
| `[Library]`                              | `add_library(STATIC)` + `ghs::` alias                  |
| `[Program]`                              | `add_executable`                                       |
| `[Project]` / `[Subproject]` / `[Container]` | flattened; options inherited like gbuild does     |
| options in the top `.gpj` header         | `INTERFACE` target `ghs_common`, linked by every target |
| options on / inside a target             | `target_compile_definitions/_options/_include_directories` (PRIVATE) |
| options on a subproject or a single file | `set_source_files_properties`                          |
| `-o libfoo.a`                            | `PREFIX "" OUTPUT_NAME libfoo SUFFIX .a` (exact name)  |
| `[Library]` listed inside a target       | linked into it                                         |
| `-lfoo` naming a converted library       | links the target (otherwise kept as `-lfoo`)          |
| `-l"path/libx.a"`, `.a`/`.o` entries      | linked by path                                         |
| `.ld` / `.lnk` entries, `-T file`        | passed to the link line + `LINK_DEPENDS`               |
| `-cpu=`, `-bsp x`, `-G`, ...             | compile **and** link options                           |
| `-map`, `-e sym`, `-nostdlib`, ...       | link options only                                      |
| `:sourceDir` / `:sourceDirNonRelative`   | source search path (next to the .gpj first)            |
| `macro X=...`, `$X` `${X}` `$(X)`        | expanded; unknown macros become CMake cache variables (default `$ENV{X}`) |
| `#if/#ifdef/#elif/#else/#endif`, `{isdefined(X)}`, `{streq(a,b)}`, `{comment}` | evaluated at conversion time (`-m NAME=VALUE`) |
| `import NAME`                            | `NAME` comes from the environment (CMake variable defaulting to `$ENV{NAME}`) |
| `{optional} entry`                       | included if the file exists, skipped quietly if not (listed in the summary) |
| `defaultBuildOptions=...`, other top-level `key=value` | gbuild settings; noted in a comment, not translated |
| `:preexecShell` / `:postexecShell`       | commented-out `add_custom_command` TODO                |
| `-object_dir`, `:binDirRelative`, ...    | dropped (CMake owns the build tree), listed in the summary |

Assembly files (`.s`, `.arm`, `.ppc`, `.850`, ...) are compiled with
`LANGUAGE C` by default: the GHS driver picks the assembler from the extension.
Use `--asm-language ASM` if your toolchain has CMake ASM support.

## Options

```
-m NAME=VALUE        define a gbuild macro (for $NAME and #if), repeatable
--namespace ghs      alias namespace / common target name
--prefix P_          prefix every target name (avoid clashes with your project)
--public-includes    make include directories PUBLIC
--absolute           absolute paths instead of ${CMAKE_CURRENT_LIST_DIR}-relative
--configure-depends  re-run CMake when a .gpj changes
--standalone NAME    emit cmake_minimum_required + project(NAME)
--split              one CMakeLists.txt per Library/Program folder (see above)
--force              overwrite files gpj2cmake did not generate
--dry-run            list the files that would be written
--no-env             don't use environment variables for #if / {isdefined}
```

## Limits

The `.gpj` grammar is reconstructed from gbuild-generated files and public
fragments, not from the MULTI manual. Check against `build.pdf` in your GHS
install if something looks off. Not converted: `[Select One]` (all children
kept), `defineConfig`, `#include` in `.gpj`, INTEGRITY applications, and
`.tgt` defaults (put those in your toolchain file). Every skipped construct is
reported as a warning.

## Tests

```
python tests/test_gpj2cmake.py
```

This builds a sample tree with CMake + Ninja + host gcc. The sources `#error`
out if any option lands on the wrong target or file.

## License

MIT, see [LICENSE](LICENSE).
