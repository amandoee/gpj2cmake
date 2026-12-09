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

A `.gpj` outside your project (for example a BSP in `C:/ghs/int178`) never gets a
file written next to it: its CMakeLists.txt goes to `_gpj_external/<folder>/` next
to the top-level output instead.

CMake keeps one set of per-file options per file in each directory. When two
targets compile the same file with different subproject or file options (as gbuild
allows), the second target goes to `_gpj_scope/<target>/CMakeLists.txt`, added with
`add_subdirectory`, so each target compiles the file with its own options.

## What it maps

| gbuild                                   | CMake                                                  |
|------------------------------------------|--------------------------------------------------------|
| `[Library]`, `[Merged Library]`         | `add_library(STATIC)` + `ghs::` alias                  |
| `[Singleton Library]`                    | `add_library(OBJECT)` (always linked in, like gbuild)  |
| `[Relocatable Object]`                   | `add_library(OBJECT)`; no partial link (warning)       |
| `[Program]`                              | `add_executable`                                       |
| `[Project]` / `[Subproject]` / `[Container]` | flattened; options inherited like gbuild does     |
| `[Reference]` + `:reference=a;b;c`       | links the referenced project; it inherits no options   |
| `[Select One]` + `:select=800,c`         | only the first file matching the priority list (default: the target's asm, then `.c`) |
| options in the top `.gpj` header         | `INTERFACE` target `ghs_common`, linked by every target; its options come before the target's own, as in gbuild, so the target's win |
| options on / inside a target             | `target_compile_definitions/_options/_include_directories` (PRIVATE) |
| options on a subproject or a single file | `set_source_files_properties`                          |
| `-o libfoo.a`                            | `PREFIX "" OUTPUT_NAME libfoo SUFFIX .a` (exact name)  |
| `:binDir` / `:binDirRelative`            | `RUNTIME/ARCHIVE_OUTPUT_DIRECTORY`                     |
| `[Library]` listed inside a target       | linked into it                                         |
| `-lfoo` naming a converted library       | links the target (otherwise kept as `-lfoo`)          |
| `-l"path/libx.a"`, `.a`/`.o` entries      | linked by path                                         |
| `.ld` / `.lnk` entries, `-T file`        | passed to the link line + `LINK_DEPENDS`               |
| `-cpu=`, `-bsp x`, `-G`, ...             | compile **and** link options                           |
| `-map`, `-e sym`, `-nostdlib`, ...       | link options only                                      |
| `{pass=COMPILE}` / `{pass=LINK}` option  | compile-only / link-only option                        |
| `:sourceDir` / `:sourceDirNonRelative`   | source search path (next to the .gpj first)            |
| `:optionsFile=file`                      | read in place (indented lines = options, others = linker files) |
| `macro X=...`, `:macro=X=...`, `$X` `${X}` `$(X)` | expanded where used (a macro may refer to one defined below it); unknown macros become CMake cache variables (default `$ENV{X}`) |
| `${%expand_path(p)}`, `%expand_path(p)`, `${%option_value(-opt)}` | expanded at conversion time (relative to the Top Project) |
| `defineConfig(Debug dbg debug.gpc)`      | first config (or `--config`) applied: its `.gpc` options and macros, `__CURRCFG` |
| `{...}` conditions: `isdefined`, `isundefined`, `istarget`, `streq`, `strprefix`, `config()`, `! && \|\|`, `== != < > <= >=` | evaluated at conversion time (`-m NAME=VALUE`) |
| `{comment}` / `{nobuild}`                | line dropped                                           |
| `#if/#ifdef/#elif/#else/#endif`          | evaluated at conversion time                           |
| `# comment` (whole line or trailing)     | ignored                                                |
| `import NAME`                            | `NAME` comes from the environment (CMake variable defaulting to `$ENV{NAME}`) |
| `{optional} entry`                       | included if the file exists, skipped quietly if not (listed in the summary) |
| `defaultBuildOptions=...`, other top-level `key=value` | gbuild settings; noted in a comment, not translated |
| `:preexecShell` / `:postexecShell` (and `Safe` variants) | commented-out `add_custom_command` TODO   |
| `-object_dir`, `:outputDir`, ...         | dropped (CMake owns the build tree), listed in the summary |
| `.txt`, `.mbs`, `.con`, `.rc`, `.int`, unknown extensions | not built (gbuild treats them as `[Text]`) |

Assembly files (`.s`, `.arm`, `.ppc`, `.850`, `.cppasm`, ...) are compiled with
`LANGUAGE C` by default: the GHS driver picks the assembler from the extension.
Use `--asm-language ASM` if your toolchain has CMake ASM support. With the Green
Hills MULTI generator no language is set on assembly files: that generator writes
the language as the gbuild file type (`tcr.ppc [C]` would be compiled as C), and
without one gbuild goes by the extension, as in your own `.gpj` files. `.C` is C++
unless the macro `GHS_IGNORE_CAPS_FOR_C_FILE_EXT=1` is set, as in gbuild.

## Macros from your toolchain file, the environment and PATH

Paths such as `$GHS_RTOS_BASE/bsp/kernel` must be known while converting, or
the files under them can't be found. Besides `-m NAME=VALUE`, macros come from:

1. `--toolchain my-ghs.cmake` (or `$CMAKE_TOOLCHAIN_FILE`): every `set(NAME value)`
   in the file. `GHS_TOOLS_DIR` also comes from the folder of `CMAKE_C_COMPILER`, and
   `GHS_RTOS_BASE` from `GHS_OS_DIR` (the variable CMake's own Green Hills support uses).
2. environment variables of the same name
3. `GHS_TOOLS_DIR` = the folder of `gbuild` on `PATH`, as gbuild defines it

`GHS_TOOLS_DIR` is also looked up every time CMake runs, unless the toolchain
file or `-D` sets it: the environment variable, else the folder of `gbuild`
next to `CMAKE_C_COMPILER` or on `PATH`, else the folder found when converting.

Macros defined in the `.gpj` files and `-m` win over these. Paths outside your
project that came from these sources are written as `${NAME}` (for example
`${GHS_RTOS_BASE}/bsp/kernel/k.c`), with an `if(NOT DEFINED NAME)` fallback, so
the same toolchain file decides them when CMake runs:

```cmake
# my-ghs.cmake
set(CMAKE_SYSTEM_NAME Generic)
set(CMAKE_C_COMPILER   C:/ghs/comp_201914/ccintppc.exe)
set(CMAKE_CXX_COMPILER C:/ghs/comp_201914/cxintppc.exe)
set(GHS_RTOS_BASE      C:/ghs/int178)
```

```
python gpj2cmake.py default.gpj -o CMakeLists.txt --toolchain my-ghs.cmake
cmake -G Ninja -B build --toolchain my-ghs.cmake
```

The toolchain file is read, not run: `set()` commands are taken in order and
`if()` blocks are not evaluated (a warning says so).

## Generators: Ninja, Makefiles and Green Hills MULTI

An option with a separate value (`-os_dir <dir>`, `-bsp x`, `--diag_suppress 228`)
must reach the driver as one pair. Most generators keep it together with
`SHELL:`, but CMake's Green Hills MULTI generator writes one option per `.gpj` line,
where gbuild then reports "ignoring option -os_dir since no argument was specified".
The generated file checks `CMAKE_GENERATOR` and uses `SHELL:` or a one-line option
as needed, so the same output works with either generator.

### The INTEGRITY folder (`-os_dir`)

INTEGRITY compilers need `-os_dir <INTEGRITY folder>` on every compile and link.
The Green Hills MULTI generator writes it into its top project from `GHS_OS_DIR`,
but CMake only finds folders named like `int1144`. For `C:/ghs/int178` it writes
`-os_dir "GHS_OS_DIR-NOT-SPECIFIED"`, and gbuild reports
"Required option(s) missing: -os_dir". The generated file picks the folder in this order:

1. `GHS_OS_DIR`, if it is a folder (best: set it in your toolchain file);
2. the `-os_dir` of the top-level `.gpj`, if it has one;
3. the `GHS_OS_DIR` environment variable;
4. the last `int*` folder in `GHS_OS_ROOT`, in the folder above the compiler's folder,
   or in `C:/ghs` (`/usr/ghs`);
5. the folder gpj2cmake found the same way when converting (its summary prints it).

CMake prints `gpj2cmake: INTEGRITY folder (-os_dir): ...` when it configures. With the
Green Hills MULTI generator it replaces CMake's placeholder in `GHS_OS_DIR`, and stops
with an error naming the fix if no folder is found. With other generators it adds `-os_dir` to every target
if the `.gpj` files have none. Check `GHS_BSP_NAME` too: CMake defaults it to
`sim<arch>` and writes `-bsp` into the top project.

## Options

```
-m NAME=VALUE        define a gbuild macro (for $NAME and #if), repeatable
--toolchain FILE     CMake toolchain file whose set() variables define macros (see above)
--config NAME        build configuration (defineConfig long or short name; default: the first)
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

The grammar follows appendix C ("gbuild Project File Syntax") and the Builder
options of the MULTI *Building Applications* manual (v8). Check against
`build.pdf` in your own GHS install if something looks off. Approximated:
`{command=...}` / `{filetype=...}` conditions (kept), `${%option_value()}`
(only options seen earlier), and `externalDepends` trees (convert them
separately). Not converted: `[Auto Include]`, `[Linker Raw File]`, `.bod`
customization macros (pass them with `-m`), `#include` in `.gpj`, INTEGRITY
applications (flattened), and `.tgt` defaults (put those in your toolchain
file). Every skipped construct is reported as a warning or in the summary.

## Tests

```
python tests/test_gpj2cmake.py
```

This builds a sample tree with CMake + Ninja + host gcc. The sources `#error`
out if any option lands on the wrong target or file.

## License

MIT, see [LICENSE](LICENSE).
