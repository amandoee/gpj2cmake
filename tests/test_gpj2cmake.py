#!/usr/bin/env python3
"""Tests for gpj2cmake.

1. Build a sample gbuild tree whose sources #error out if any option ends up in
   the wrong place, convert it, then configure + build it with CMake (Ninja and
   the host gcc standing in for the GHS driver) and run the program.
2. Convert a GHS-flavoured tree (-cpu, -bsp, .ld, .arm, macros, postexec) and
   check the generated text.

Run:  python tests/test_gpj2cmake.py
"""
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.join(HERE, "..", "gpj2cmake.py")


def write(root, rel, text):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="\n") as f:
        f.write(textwrap.dedent(text).lstrip("\n"))


def convert(gpj, out, *extra):
    r = subprocess.run([sys.executable, TOOL, gpj, "-o", out, *extra],
                       capture_output=True, text=True)
    if r.returncode:
        raise AssertionError(f"gpj2cmake failed:\n{r.stdout}\n{r.stderr}")
    with open(out) as f:
        return f.read(), r.stderr


# --------------------------------------------------------------------------
SAMPLE = {
    "default.gpj": """
        #!gbuild
        primaryTarget=simple.tgt
        [Project]
        \t-DPROJECT_WIDE=1
        \t-O2
        \t-object_dir=objs
        macro LIBDIR=libs
        $LIBDIR/mathlib/mathlib.gpj\t\t[Library]
        \t-DMATHLIB_FROM_PARENT
        app/app.gpj\t\t[Program]
        """,
    "common/include/common.h": """
        #ifdef __cplusplus
        extern "C" {
        #endif
        int add(int, int); int mul(int, int); int helper(void); int util_val(void);
        int asm_answer(void); int pick(void);
        #ifdef __cplusplus
        }
        #endif
        """,
    "libs/mathlib/mathlib.gpj": """
        #!gbuild
        [Library]
         -o "libmathlib.a"
         -I"../../common/include"
         :sourceDir=src
        add.c
        mul.cpp
        \t-DMUL_SPECIAL=7
        #if defined(USE_FAST)
        fast.c
        #else
        slow.c
        #endif
        helpers/helpers.gpj\t\t[Subproject]
        """,
    "libs/mathlib/src/add.c": """
        #include "common.h"
        #ifndef MATHLIB_FROM_PARENT
        #error option on the parent's reference line not inherited
        #endif
        #if PROJECT_WIDE != 1
        #error root project option missing
        #endif
        #ifdef HELPER_GROUP
        #error subproject option leaked into its parent
        #endif
        #ifdef MUL_SPECIAL
        #error per-file option leaked
        #endif
        int add(int a, int b) { return a + b; }
        """,
    "libs/mathlib/src/mul.cpp": """
        #include "common.h"
        #if MUL_SPECIAL != 7
        #error per-file option missing
        #endif
        int mul(int a, int b) { return a * b + (MUL_SPECIAL - 7); }
        """,
    "libs/mathlib/src/slow.c": "int pick(void) { return 1; }\n",
    "libs/mathlib/src/fast.c": "#error fast.c must not be built by default\n",
    "libs/mathlib/helpers/helpers.gpj": """
        #!gbuild
        [Subproject]
         -DHELPER_GROUP
         -I"inc"
        helper.c
        """,
    "libs/mathlib/helpers/inc/helper_private.h": "#define HELPER_VALUE 3\n",
    "libs/mathlib/helpers/helper.c": """
        #include "common.h"
        #include "helper_private.h"
        #if !defined(HELPER_GROUP) || !defined(MATHLIB_FROM_PARENT)
        #error subproject options wrong
        #endif
        int helper(void) { return HELPER_VALUE; }
        """,
    "libs/util/util.gpj": """
        #!gbuild
        [Library]
         -o "libutil.a"
        util.c
        """,
    "libs/util/util.c": """
        #if UTIL_LEVEL != 2
        #error option from the reference in app.gpj missing
        #endif
        #ifdef MATHLIB_FROM_PARENT
        #error sibling option leaked
        #endif
        int util_val(void) { return 5; }
        """,
    "app/app.gpj": """
        #!gbuild
        [Program]
         -o "app.exe"
         -I"../common/include"
         -lmathlib
         {isdefined(NEVER_DEFINED_XYZ)} -DSHOULD_NOT_APPEAR
         {comment} -DALSO_NOT
        main.c
        startup.s
        {comment} unused.c
        ../libs/util/util.gpj\t\t[Library]
        \t-DUTIL_LEVEL=2
        """,
    "app/startup.s": """
        .text
        .globl asm_answer
        asm_answer:
        movl $42, %eax
        ret
        """,
    "app/main.c": """
        #include <stdio.h>
        #include "common.h"
        #if !defined(PROJECT_WIDE) || defined(MATHLIB_FROM_PARENT) || \\
            defined(SHOULD_NOT_APPEAR) || defined(ALSO_NOT) || defined(UTIL_LEVEL)
        #error program options wrong
        #endif
        int main(void) {
            int ok = add(2, 3) == 5 && mul(3, 4) == 12 && helper() == 3 &&
                     util_val() == 5 && asm_answer() == 42 && pick() == 1;
            puts(ok ? "OK" : "FAIL");
            return ok ? 0 : 1;
        }
        """,
}

GHS = {
    "default.gpj": """
        #!gbuild
        primaryTarget=arm_standalone.tgt
        defaultBuildOptions=-no_rebuild_for_opt_change
        import GHS_SDK
        [Project]
        \t-cpu=cortexr5
        \t-bsp generic
        \t--gnu_asm
        \t-I$GHS_SDK/include
        \t-L"$(GHS_SDK)/lib"
        drivers/drivers.gpj\t\t[Library]
        firmware/firmware.gpj\t\t[Program]
        {optional} extras/not_here.gpj\t\t[Library]
        """,
    "drivers/drivers.gpj": """
        #!gbuild
        [Library]
         -o "libdrivers.a"
         -DVERSION_STR=\\"1.2\\"
         -DLIST=a;b
         -Ospeed
        uart.c
        vectors.arm
        {optional} spi.c
        {optional} i2c.c
        {frobnicate} gpio.c
        {frobnicate} gpio2.c
        """,
    "drivers/uart.c": "",
    "drivers/spi.c": "",
    "drivers/gpio.c": "",
    "drivers/gpio2.c": "",
    "drivers/vectors.arm": "",
    "firmware/firmware.gpj": """
        #!gbuild
        [Program]
         -o "fw.elf"
         -map
         -e __start
         -ldrivers
         -l"../prebuilt/libvendor.a"
         :postexecShell="gsrec fw.elf -o fw.srec"
        main.c
        fw.ld
        """,
    "firmware/main.c": "",
    "firmware/fw.ld": "",
}


def test_ghs_text(tmp):
    root = os.path.join(tmp, "ghs")
    for k, v in GHS.items():
        write(root, k, v)
    out = os.path.join(root, "cmake", "CMakeLists.txt")
    text, err = convert(os.path.join(root, "default.gpj"), out)
    checks = [
        'add_library(ghs_common INTERFACE)',
        '"-cpu=cortexr5"',
        '"${GPJ2CMAKE_SHELL}-bsp generic"',
        'target_link_options(ghs_common INTERFACE',
        '"${GHS_SDK}/include"',
        '"${GHS_SDK}/lib"',
        'set(GHS_SDK "$ENV{GHS_SDK}" CACHE STRING',
        'add_library(drivers STATIC)',
        'set_target_properties(drivers PROPERTIES PREFIX "" OUTPUT_NAME "libdrivers" SUFFIX ".a")',
        '"VERSION_STR=\\"1.2\\""',
        '"LIST=a\\;b"',
        '"${CMAKE_CURRENT_LIST_DIR}/../drivers/vectors.arm"\n      PROPERTIES LANGUAGE C)\nendif()',
        'add_executable(fw)',
        'OUTPUT_NAME "fw" SUFFIX ".elf"',
        '"${GPJ2CMAKE_SHELL}-e __start"',
        '"-map"',
        'drivers\n    "${CMAKE_CURRENT_LIST_DIR}/../prebuilt/libvendor.a"',
        '"${CMAKE_CURRENT_LIST_DIR}/../firmware/fw.ld"',
        'LINK_DEPENDS',
        '# add_custom_command(TARGET fw POST_BUILD COMMAND gsrec fw.elf -o fw.srec)',
    ]
    missing = [c for c in checks if c not in text]
    assert not missing, "missing in output:\n  " + "\n  ".join(missing) + "\n---\n" + text
    # -map / -e are link-only: must not be compile options
    assert 'target_compile_options(fw' not in text, text
    assert "unresolved macros (now CMake variables): GHS_SDK" in err, err
    # top-level key=value settings, import, {optional}, unknown qualifiers
    assert "#   defaultBuildOptions=-no_rebuild_for_opt_change" in text, text
    assert "gbuild settings ignored: defaultBuildOptions=-no_rebuild_for_opt_change" in err, err
    assert "imported environment variables: GHS_SDK" in err, err
    assert "drivers/spi.c" in text and "i2c.c" not in text and "not_here" not in text
    assert "2 {optional} entries not present" in err, err
    assert "gpio.c" in text and "gpio2.c" in text
    assert err.count("{frobnicate}") == 2, err   # one warning + one summary line
    for bad in ("not supported", "unhandled entry", "not found"):
        assert bad not in err, err
    assert "prebuilt/libvendor.a not found" not in err  # -l paths are not searched
    print("ok  ghs-flavoured text checks")


def test_sample_build(tmp):
    root = os.path.join(tmp, "sample")
    for k, v in SAMPLE.items():
        write(root, k, v)
    out = os.path.join(root, "cmake", "ghs", "CMakeLists.txt")
    text, err = convert(os.path.join(root, "default.gpj"), out, "--asm-language", "ASM")
    assert "fast.c" not in text and "slow.c" in text
    assert "unused.c" not in text and "ALSO_NOT" not in text and "SHOULD_NOT_APPEAR" not in text
    assert "objs" not in text  # -object_dir dropped
    assert "warning" not in err, err
    assert "target_link_libraries(util PUBLIC" not in text, text  # no inherited -l on libraries

    # -o may name a folder: CMakeLists.txt is written inside it
    outdir = os.path.join(tmp, "outdir")
    os.makedirs(outdir)
    r = subprocess.run([sys.executable, TOOL, os.path.join(root, "default.gpj"), "-o", outdir, "-q"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert os.path.isfile(os.path.join(outdir, "CMakeLists.txt"))

    # A read-only output (e.g. not checked out in source control) is a clear error
    ro = os.path.join(tmp, "ro.txt")
    with open(ro, "w") as f:
        f.write("# Generated by gpj2cmake old\n")
    os.chmod(ro, 0o444)
    r = subprocess.run([sys.executable, TOOL, os.path.join(root, "default.gpj"), "-o", ro],
                       capture_output=True, text=True)
    os.chmod(ro, 0o644)
    assert r.returncode == 1 and "read-only" in r.stderr and "Traceback" not in r.stderr, r.stderr

    # An output path that cannot be created is a clear error, and nothing is written
    blocker = os.path.join(tmp, "afile")
    with open(blocker, "w") as f:
        f.write("x")
    r = subprocess.run([sys.executable, TOOL, os.path.join(root, "default.gpj"),
                        "-o", os.path.join(blocker, "sub", "CMakeLists.txt")],
                       capture_output=True, text=True)
    assert r.returncode == 1 and "cannot write" in r.stderr and "Traceback" not in r.stderr, r.stderr
    assert "Nothing was written" in r.stderr

    fast, _ = convert(os.path.join(root, "default.gpj"), os.path.join(tmp, "fast.txt"),
                      "-m", "USE_FAST")
    assert "fast.c" in fast and "slow.c" not in fast
    print("ok  sample conversion")

    if not (shutil.which("cmake") and shutil.which("ninja") and shutil.which("gcc")):
        print("skip build: cmake/ninja/gcc not found")
        return
    write(root, "CMakeLists.txt", """
        cmake_minimum_required(VERSION 3.16)
        project(host LANGUAGES C CXX ASM)
        add_subdirectory(cmake/ghs)
        """)
    build = os.path.join(root, "build")
    env = dict(os.environ, CC="gcc", CXX="g++", ASM="gcc")
    for cmd in (["cmake", "-S", root, "-B", build, "-G", "Ninja"],
                ["cmake", "--build", build]):
        r = subprocess.run(cmd, capture_output=True, text=True, env=env)
        assert r.returncode == 0, f"{' '.join(cmd)} failed:\n{r.stdout}\n{r.stderr}"
    exe = os.path.join(build, "cmake", "ghs", "app.exe")
    r = subprocess.run([exe], capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout.strip() == "OK", (r.returncode, r.stdout, r.stderr)
    # Incremental: a second build does nothing.
    r = subprocess.run(["cmake", "--build", build], capture_output=True, text=True, env=env)
    assert "no work to do" in r.stdout, r.stdout
    print("ok  sample builds with CMake+Ninja, runs, and rebuilds incrementally")


# Constructs from the MULTI build manual, appendix C and the Builder options.
MANUAL = {
    "default.gpj": """
        #!gbuild
        # My Top Project
        macro VERSION=6
        macro DEBUG_LEVEL=1
        macro BUILD=dbg
        macro TOOLS=${%expand_path(tools)}
        defaultBuildOptions=-no_rebuild_for_opt_change
        defineConfig(Debug dbg debug.gpc)
        defineConfig(Release rel release.gpc)
        primaryTarget=v800_standalone.tgt
        [Project]       # the type line may carry a comment
        \t-bsp generic           # Use the generic BSP
        \t-object_dir="my objs"  # Put object files in ./my objs
        \t-DDEBUG -DNOISY
        \t-DPATH="C:\\\\tools"
        \t-I$TOOLS/inc
        \t-DBSP_${%option_value(-bsp)}
        \t:optionsFile=opts/common.opt
        \t{ isdefined(DEBUG_LEVEL) && DEBUG_LEVEL > 0 } -G
        \t{streq(BUILD, "debug", dbg)} -DSTREQ_OK
        \t{strprefix(BUILD, de)} -DPREFIX_BAD
        \t{istarget(v800_standalone)} -DTARGET_OK
        \t{isundefined(NOPE)} -DUNDEF_OK
        \t{!isdefined(DEBUG_LEVEL)} -DNEG_BAD
        \t{config(dbg)} -DCFG_DBG
        \t{config(rel)} -DCFG_REL
        \t{comment} -DCOMMENTED
        # else this is just a comment, not a conditional
        app/app.gpj        [Program]   # The child program
        libs/singleton.gpj [Singleton Library]
        libs/reloc.gpj     [Relocatable Object]
        libs/util.gpj      [Library]
        \t:macro=LIBNAME=util
        readme.txt
        board.mbs
        notes.odd
        """,
    "debug.gpc": """
        #!gbuild
        macro CFGMACRO=dbgvalue
        [Build Configuration]
         -DFROM_DEBUG_GPC
         -DCFG_$CFGMACRO
        """,
    "release.gpc": """
        #!gbuild
        [Build Configuration]
         -DFROM_RELEASE_GPC
        """,
    "opts/common.opt": """
        # shared options
         -DFROM_OPTFILE
        """,
    "app/app.gpj": """
        #!gbuild
        [Program]
         -o hello.elf
         :binDir=bin
         :outputDir=objs
         {pass=LINK} -Mx
         {pass=COMPILE} -Ospeed
        main.c
        {VERSION>5} ver5.c
        {VERSION>9} ver9.c
        {nobuild} nob.c
        {optional}{isdefined(SUPPORTS_DSP)} dsp_subsystem.gpj
        startup.cppasm
        shape.C
        select.gpj         [Select One]
        ref.gpj            [Reference]
        app.ld
        """,
    "app/main.c": "", "app/ver5.c": "", "app/ver9.c": "", "app/nob.c": "",
    "app/startup.cppasm": "", "app/shape.C": "", "app/app.ld": "",
    "app/select.gpj": """
        #!gbuild
        [Select One]
        impl.c
        impl.800
        impl.arm
        """,
    "app/impl.c": "", "app/impl.800": "", "app/impl.arm": "",
    "app/ref.gpj": """
        #!gbuild
        [Reference]
         :reference=default.gpj;libs/util.gpj
        """,
    "libs/util.gpj": """
        #!gbuild
        [Library]
         -DLIBNAME_$LIBNAME
        util.c
        """,
    "libs/util.c": "",
    "libs/singleton.gpj": "#!gbuild\n[Singleton Library]\nsingle.c\n",
    "libs/single.c": "",
    "libs/reloc.gpj": "#!gbuild\n[Relocatable Object]\nreloc.c\n",
    "libs/reloc.c": "",
    "readme.txt": "", "board.mbs": "", "notes.odd": "",
}


def test_manual_constructs(tmp):
    root = os.path.join(tmp, "manual")
    for k, v in MANUAL.items():
        write(root, k, v)
    out = os.path.join(root, "out", "CMakeLists.txt")
    text, err = convert(os.path.join(root, "default.gpj"), out)

    def has(*items):
        missing = [x for x in items if x not in text]
        assert not missing, "missing:\n  " + "\n  ".join(missing) + "\n---\n" + text + err

    def lacks(*items):
        present = [x for x in items if x in text]
        assert not present, "unexpected:\n  " + "\n  ".join(present) + "\n---\n" + text

    # comments, quoting, macro functions, options file
    has('"${GPJ2CMAKE_SHELL}-bsp generic"', '"DEBUG"', '"NOISY"', '"PATH=C:\\\\tools"',
        '"${CMAKE_CURRENT_LIST_DIR}/../tools/inc"', '"BSP_generic"', '"FROM_OPTFILE"')
    lacks("Use the generic BSP", "The child program", "my objs", "objs")
    # conditions
    has('"-G"', '"STREQ_OK"', '"TARGET_OK"', '"UNDEF_OK"')
    lacks("PREFIX_BAD", "NEG_BAD", "COMMENTED", "ver9.c", "nob.c", "dsp_subsystem")
    has("app/ver5.c")
    # build configurations: first one by default
    has('"FROM_DEBUG_GPC"', '"CFG_dbgvalue"', '"CFG_DBG"')
    lacks("FROM_RELEASE_GPC", "CFG_REL")
    assert "build configuration: Debug (dbg)" in err, err
    # {pass=}
    has('target_link_options(hello PRIVATE "-Mx")', 'target_compile_options(hello PRIVATE "-Ospeed")')
    # :binDir -> output directory; output name
    has('RUNTIME_OUTPUT_DIRECTORY "${CMAKE_CURRENT_LIST_DIR}/../bin"', 'OUTPUT_NAME "hello" SUFFIX ".elf"')
    # file types
    has("app/startup.cppasm", "app/shape.C", "add_library(singleton OBJECT)",
        "add_library(reloc OBJECT)", '"LIBNAME_util"')
    has("app/impl.800")
    lacks("impl.c", "impl.arm", "readme.txt", "board.mbs", "notes.odd")
    # [Reference] resolves to libs/util.gpj and is linked into the program
    has("target_link_libraries(hello PRIVATE util)")
    lacks("set(LIBNAME")
    assert "[Relocatable Object] converted to an OBJECT library" in err, err
    for bad in ("not supported", "unhandled", "not found", "cannot evaluate", "unsupported"):
        assert bad not in err, err

    # --config picks the other configuration
    text2, err2 = convert(os.path.join(root, "default.gpj"), os.path.join(tmp, "rel.txt"),
                          "--config", "Release")
    assert '"FROM_RELEASE_GPC"' in text2 and '"CFG_REL"' in text2, text2
    assert "FROM_DEBUG_GPC" not in text2 and "CFG_DBG" not in text2
    r = subprocess.run([sys.executable, TOOL, os.path.join(root, "default.gpj"),
                        "-o", os.path.join(tmp, "x.txt"), "--config", "nope"],
                       capture_output=True, text=True)
    assert r.returncode == 1 and "Debug (dbg), Release (rel)" in r.stderr, r.stderr
    print("ok  manual constructs (appendix C)")


def test_source_dir_search(tmp):
    """:sourceDir is inherited from parent projects; one with an unresolved
    macro is reported, together with where the file really is."""
    root = os.path.join(tmp, "srcdir")
    common = {
        "bsp/bsp.gpj": "#!gbuild\n[Subproject]\nINTEGRITY_BSP.gpj\n",
        "bsp/kernel/INTEGRITY_BSP.gpj": "#!gbuild\n[Library]\nk.c\n",
        "bsp/kernel/k.c": "",
    }
    # 1) set on the Top Project, used two levels down
    a = os.path.join(root, "a")
    for k, v in common.items():
        write(a, k, v)
    write(a, "default.gpj", "#!gbuild\n[Project]\n :sourceDir=bsp/kernel\nbsp/bsp.gpj\n")
    text, err = convert(os.path.join(a, "default.gpj"), os.path.join(a, "out.txt"))
    assert "not found" not in err, err
    assert "bsp/kernel/k.c" in text and "add_library(INTEGRITY_BSP STATIC)" in text, text

    # 2) the path uses a macro nobody defined
    b = os.path.join(root, "b")
    for k, v in common.items():
        write(b, k, v)
    write(b, "default.gpj", "#!gbuild\n[Project]\n :sourceDirNonRelative=$TOP/bsp/kernel\nbsp/bsp.gpj\n")
    _, err = convert(os.path.join(b, "default.gpj"), os.path.join(b, "out.txt"), "--no-env")
    assert "INTEGRITY_BSP.gpj not found" in err, err
    assert ":sourceDir=$TOP/bsp/kernel" in err, err
    assert "bsp/kernel/INTEGRITY_BSP.gpj" in err.split("exists at", 1)[1], err
    assert "$TOP: first used at" in err, err
    # ... and -m fixes it
    text, err = convert(os.path.join(b, "default.gpj"), os.path.join(b, "out.txt"), "--no-env",
                        "-m", "TOP=" + b.replace(os.sep, "/"))
    assert "not found" not in err and "bsp/kernel/k.c" in text, err
    print("ok  :sourceDir inheritance and not-found hints")


def test_toolchain_macros(tmp):
    """Macros from a CMake toolchain file, the environment and gbuild on PATH:
    used to find files now, written back as ${NAME} in the output."""
    root = os.path.join(tmp, "tc")
    ghs = os.path.join(root, "ghs")                 # outside the project tree
    proj = os.path.join(root, "proj")
    write(ghs, "int178/bsp/kernel/INTEGRITY_BSP.gpj", "#!gbuild\n[Library]\nk.c\n")
    write(ghs, "int178/bsp/kernel/k.c", "")
    write(ghs, "comp/ccintppc.exe", "")
    write(ghs, "bin/gbuild.bat", "@echo off\n")
    write(proj, "default.gpj", """
        #!gbuild
        [Project]
         :sourceDirNonRelative=$GHS_RTOS_BASE/bsp/kernel
         -I$GHS_TOOLS_DIR/include
         -I$TOP/inc
         -DBOARD=$BOARD
        bsp.gpj
        """)
    write(proj, "bsp.gpj", "#!gbuild\n[Subproject]\nINTEGRITY_BSP.gpj\n")
    write(proj, "inc/x.h", "")
    g = ghs.replace(os.sep, "/")
    write(root, "toolchain.cmake", f"""
        # INTEGRITY-178 toolchain
        set(GHS_ROOT "{g}")
        set(CMAKE_C_COMPILER "${{GHS_ROOT}}/comp/ccintppc.exe")
        set(GHS_OS_DIR ${{GHS_ROOT}}/int178 CACHE PATH "INTEGRITY folder")
        set(BOARD "sim800")
        """)
    env = dict(os.environ, TOP=proj.replace(os.sep, "/"),
               PATH=os.path.join(ghs, "bin") + os.pathsep + os.environ.get("PATH", ""))
    env.pop("CMAKE_TOOLCHAIN_FILE", None)
    out = os.path.join(proj, "out", "CMakeLists.txt")
    r = subprocess.run([sys.executable, TOOL, os.path.join(proj, "default.gpj"), "-o", out,
                        "--toolchain", os.path.join(root, "toolchain.cmake")],
                       capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr
    with open(out) as f:
        text = f.read()
    err = r.stderr
    assert "not found" not in err and "unresolved" not in err, err
    assert "$GHS_RTOS_BASE = " in err and "GHS_OS_DIR" in err, err
    for want in ('"${GHS_RTOS_BASE}/bsp/kernel/k.c"',            # file found via the toolchain
                 '"${GHS_TOOLS_DIR}/include"',                   # from CMAKE_C_COMPILER
                 '"${CMAKE_CURRENT_LIST_DIR}/../inc"',           # $TOP is the project: relative
                 '"BOARD=${BOARD}"',                             # non-path value stays a variable
                 'find_program(GPJ2CMAKE_GBUILD NAMES gbuild HINTS "${_gpj2cmake_cc_dir}")',
                 'set(GHS_RTOS_BASE "${GHS_OS_DIR}" CACHE STRING',
                 'set(BOARD "sim800" CACHE STRING'):
        assert want in text, want + "\n---\n" + text
    baked = [ln for ln in text.splitlines() if g in ln and not ln.startswith("    set(GHS_TOOLS_DIR")]
    assert not baked, baked                    # install paths only as the last fallback

    # without a toolchain file, gbuild on PATH still gives GHS_TOOLS_DIR
    r = subprocess.run([sys.executable, TOOL, os.path.join(proj, "default.gpj"), "-o", out,
                        "-m", f"GHS_RTOS_BASE={g}/int178", "-m", "BOARD=x"],
                       capture_output=True, text=True, env=env)
    with open(out) as f:
        text = f.read()
    assert "gbuild on PATH" in r.stderr and '"${GHS_TOOLS_DIR}/include"' in text, r.stderr + text
    print("ok  macros from a toolchain file, the environment and PATH")


def test_macro_order(tmp):
    """A macro used above its definition, and %expand_path() without ${ }
    (as INTEGRITY trees write it)."""
    root = os.path.join(tmp, "order")
    write(root, "default.gpj", """
        #!gbuild
        macro GHS_RTOS=${TOP}/bsp
        macro TOP=%expand_path(.)
        macro LOOP=$LOOP/x
        [Project]
         -I$GHS_RTOS/include
         :sourceDirNonRelative=$GHS_RTOS/kernel
        bsp/bsp.gpj
        """)
    write(root, "bsp/bsp.gpj", "#!gbuild\n[Subproject]\nINTEGRITY_BSP.gpj\n -DL=$LOOP\n")
    write(root, "bsp/kernel/INTEGRITY_BSP.gpj", "#!gbuild\n[Library]\nk.c\n")
    write(root, "bsp/kernel/k.c", "")
    text, err = convert(os.path.join(root, "default.gpj"), os.path.join(root, "out", "CMakeLists.txt"),
                        "--no-env")
    assert '"${CMAKE_CURRENT_LIST_DIR}/../bsp/include"' in text, text
    assert "bsp/kernel/k.c" in text and "not found" not in err, err
    assert "TOP" not in err.split("unresolved", 1)[-1] or "unresolved" not in err, err
    assert "macro LOOP refers to itself" in err, err
    print("ok  macros used before their definition, bare %expand_path()")


def test_output_folder(tmp):
    """-o naming a folder that does not exist yet (no extension) writes
    CMakeLists.txt inside it, and the summary gives the full path."""
    root = os.path.join(tmp, "outfolder")
    write(root, "default.gpj", "#!gbuild\n[Program]\nmain.c\n")
    write(root, "main.c", "")
    r = subprocess.run([sys.executable, TOOL, "default.gpj", "-o", "cmake_out"],
                       capture_output=True, text=True, cwd=root)
    assert r.returncode == 0, r.stderr
    want = os.path.join(root, "cmake_out", "CMakeLists.txt")
    assert os.path.isfile(want), os.listdir(root)
    assert os.path.normpath(want) in r.stderr, r.stderr
    # an existing extensionless file is still overwritten as a file only if gpj2cmake made it
    r = subprocess.run([sys.executable, TOOL, "default.gpj", "-o", "x.cmake"],
                       capture_output=True, text=True, cwd=root)
    assert os.path.isfile(os.path.join(root, "x.cmake")), r.stderr
    print("ok  -o folder without a trailing slash; full paths in the summary")


def test_spaced_option_values(tmp):
    """'-opt value' written as two words: numbers and file paths stay with
    their option; a data file makes it a link option. File paths are written
    relative to the CMake file (also with --split); a bare file in the options
    goes to the link step, as the GHS driver does."""
    root = os.path.join(tmp, "spaced")
    write(root, "default.gpj", """
        #!gbuild
        [Program]
         --diag_suppress 228
         --diag_suppress 223,144
         -rawimport data/fw.bin
         -extra=data/fw.bin
         data/img2.bin
         -stack 64
         -std=c99
         stray_word
        main.c
        """)
    write(root, "main.c", "")
    write(root, "data/fw.bin", "")
    write(root, "data/img2.bin", "")
    text, err = convert(os.path.join(root, "default.gpj"), os.path.join(root, "out", "CMakeLists.txt"))
    comp = text.split("target_compile_options(", 1)[1].split(")", 1)[0]
    link = text.split("target_link_options(", 1)[1].split(")", 1)[0]
    for want in ('"${GPJ2CMAKE_SHELL}--diag_suppress 228"', '"${GPJ2CMAKE_SHELL}--diag_suppress 223,144"', '"${GPJ2CMAKE_SHELL}-stack 64"',
                 '"-std=c99"'):
        assert want in comp, want + "\n" + text
    for want in ('"${GPJ2CMAKE_SHELL}-rawimport ${CMAKE_CURRENT_LIST_DIR}/../data/fw.bin"',
                 '"-extra=${CMAKE_CURRENT_LIST_DIR}/../data/fw.bin"'):
        assert want in link, want + "\n" + text
    assert 'target_link_options(ghs_common INTERFACE "${CMAKE_CURRENT_LIST_DIR}/../data/img2.bin")' in text, text
    assert root.replace(os.sep, "/") not in text, text            # nothing absolute
    assert "unexpected token" not in err and err.count("stray_word") == 2, err   # warning + summary
    assert "--diag_suppress x2" in err and "is passed to the link step" in err, err
    # --split: relative to the file that holds it
    r = subprocess.run([sys.executable, TOOL, "default.gpj", "--split", "-q"],
                       capture_output=True, text=True, cwd=root)
    assert r.returncode == 0, r.stderr
    with open(os.path.join(root, "CMakeLists.txt")) as f:
        top = f.read()
    assert '"${GPJ2CMAKE_SHELL}-rawimport ${CMAKE_CURRENT_LIST_DIR}/data/fw.bin"' in top, top
    print("ok  option values written as a separate word, file paths in options")


def test_split_external(tmp):
    """--split never writes into folders outside the project (e.g. an RTOS
    install): those targets get a folder under the top-level output."""
    root = os.path.join(tmp, "splitext")
    ghs = os.path.join(root, "ghs", "int178")
    proj = os.path.join(root, "proj")
    write(ghs, "bsp/kernel/INTEGRITY_BSP.gpj", "#!gbuild\n[Library]\nk.c\n")
    write(ghs, "bsp/kernel/k.c", "")
    write(proj, "default.gpj", "#!gbuild\n[Project]\napp/app.gpj [Program]\n"
                               "$GHS_RTOS_BASE/bsp/kernel/INTEGRITY_BSP.gpj\n")
    write(proj, "app/app.gpj", "#!gbuild\n[Program]\nmain.c\n")
    write(proj, "app/main.c", "")
    env = dict(os.environ, GHS_RTOS_BASE=ghs.replace(os.sep, "/"))
    r = subprocess.run([sys.executable, TOOL, "default.gpj", "--split"],
                       capture_output=True, text=True, cwd=proj, env=env)
    assert r.returncode == 0, r.stderr
    assert not os.path.exists(os.path.join(ghs, "bsp", "kernel", "CMakeLists.txt")), r.stderr
    ext = os.path.join(proj, "_gpj_external", "kernel", "CMakeLists.txt")
    with open(ext) as f:
        text = f.read()
    assert '"${GHS_RTOS_BASE}/bsp/kernel/k.c"' in text, text      # from the environment
    with open(os.path.join(proj, "CMakeLists.txt")) as f:
        assert 'add_subdirectory("_gpj_external/kernel")' in f.read()
    print("ok  --split keeps targets from outside the project in the output tree")


def test_option_values_per_generator(tmp):
    """'-os_dir <dir>' must reach the compiler as an option plus its value with
    Ninja (SHELL:, and separate items for per-file options, which have no
    SHELL: support), and as one '.gpj' line with CMake's Green Hills MULTI
    generator, which writes one option per line."""
    if not (shutil.which("cmake") and shutil.which("ninja")):
        print("skip option values per generator (cmake/ninja missing)")
        return
    root = os.path.join(tmp, "pergen")
    os_dir = os.path.join(root, "os dir").replace(os.sep, "/")
    write(root, "src/default.gpj", f"""
        #!gbuild
        [Program]
         -os_dir {root.replace(os.sep, "/")}/os
         --diag_suppress 228
        main.c
        sub/sub.gpj
        """)
    write(root, "src/sub/sub.gpj", f'#!gbuild\n[Subproject]\n -os_dir "{os_dir}"\n --diag_suppress 223\ns.c\n')
    write(root, "src/main.c", "")
    write(root, "src/sub/s.c", "")
    os.makedirs(os_dir, exist_ok=True)
    gen = os.path.join(root, "src", "gen")
    convert(os.path.join(root, "src", "default.gpj"), os.path.join(gen, "CMakeLists.txt"),
            "--standalone", "t")
    b = os.path.join(root, "b")
    r = subprocess.run(["cmake", "-S", gen, "-B", b, "-G", "Ninja"], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    with open(os.path.join(b, "build.ninja")) as f:
        ninja = f.read()
    assert "SHELL:" not in ninja, ninja
    assert f'-os_dir "{os_dir}" --diag_suppress 223' in ninja, ninja        # per-file
    assert "--diag_suppress 228" in ninja, ninja

    help_ = subprocess.run(["cmake", "--help"], capture_output=True, text=True).stdout
    if "Green Hills MULTI" not in help_:
        print("ok  option values per generator (Ninja; Green Hills MULTI not available)")
        return
    tools = os.path.join(root, "ghs", "comp")
    for t in ("gbuild", "ccintppc", "cxintppc"):
        write(tools, t + ".exe", "")
    t_ = tools.replace(os.sep, "/")
    write(root, "tc.cmake", f"""
        set(CMAKE_SYSTEM_NAME GHS-MULTI)
        set(CMAKE_MAKE_PROGRAM "{t_}/gbuild.exe")
        set(CMAKE_C_COMPILER "{t_}/ccintppc.exe")
        set(CMAKE_C_COMPILER_ID GHS)
        set(CMAKE_C_COMPILER_FORCED TRUE)
        set(CMAKE_C_COMPILER_ID_RUN TRUE)
        set(GHS_PRIMARY_TARGET ppc_integrity.tgt)
        set(GHS_TARGET_PLATFORM integrity)
        """)
    bg = os.path.join(root, "bg")
    r = subprocess.run(["cmake", "-S", gen, "-B", bg, "-G", "Green Hills MULTI", "-T", tools,
                        "-A", "ppc", "--toolchain", os.path.join(root, "tc.cmake")],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    gpjs = ""
    for dp, _, fs in os.walk(os.path.join(bg, "CMakeFiles")):
        for f_ in fs:
            if f_.endswith(".gpj"):
                with open(os.path.join(dp, f_)) as fh:
                    gpjs += fh.read()
    lines = [ln.strip() for ln in gpjs.splitlines()]
    assert f"-os_dir {root.replace(os.sep, '/')}/os" in lines, gpjs
    assert f'-os_dir "{os_dir}"' in lines and "--diag_suppress 223" in lines, gpjs
    assert "-os_dir" not in lines and not any(ln.startswith("SHELL:") for ln in lines), gpjs
    print("ok  option values per generator (Ninja and Green Hills MULTI)")


def test_os_dir_int178(tmp):
    """CMake finds only INTEGRITY folders named like int1144 and otherwise writes
    -os_dir "GHS_OS_DIR-NOT-SPECIFIED" into the Green Hills top project. The
    output must put the real folder there: found under GHS_OS_ROOT (int178)
    when the .gpj files have no -os_dir, else the one from the .gpj files."""
    if not shutil.which("cmake"):
        print("skip os_dir int178 (cmake missing)")
        return
    help_ = subprocess.run(["cmake", "--help"], capture_output=True, text=True).stdout
    if "Green Hills MULTI" not in help_:
        print("skip os_dir int178 (Green Hills MULTI generator not available)")
        return
    root = os.path.join(tmp, "int178")
    r_ = root.replace(os.sep, "/")
    tools = os.path.join(root, "ghs", "comp")
    for t in ("gbuild", "ccintppc"):
        write(tools, t + ".exe", "")
    os.makedirs(os.path.join(root, "ghs", "int178"), exist_ok=True)
    os.makedirs(os.path.join(root, "mine", "os"), exist_ok=True)
    write(root, "tc.cmake", f"""
        set(CMAKE_SYSTEM_NAME GHS-MULTI)
        set(CMAKE_MAKE_PROGRAM "{r_}/ghs/comp/gbuild.exe")
        set(CMAKE_C_COMPILER "{r_}/ghs/comp/ccintppc.exe")
        set(CMAKE_C_COMPILER_ID GHS)
        set(CMAKE_C_COMPILER_FORCED TRUE)
        set(CMAKE_C_COMPILER_ID_RUN TRUE)
        set(GHS_OS_ROOT "{r_}/ghs")
        """)
    cases = {"none": ("", f"{r_}/ghs/int178"),
             "tree": (f" -os_dir {r_}/mine/os\n", f"{r_}/mine/os")}
    for name, (opt, want) in cases.items():
        src = os.path.join(root, name)
        write(src, "default.gpj", f"#!gbuild\n[Program]\n{opt}main.c\n")
        write(src, "main.c", "")
        gen = os.path.join(src, "gen")
        convert(os.path.join(src, "default.gpj"), os.path.join(gen, "CMakeLists.txt"),
                "--standalone", "t")
        b = os.path.join(src, "b")
        r = subprocess.run(["cmake", "-S", gen, "-B", b, "-G", "Green Hills MULTI", "-T", tools,
                            "-A", "ppc", "--toolchain", os.path.join(root, "tc.cmake")],
                           capture_output=True, text=True)
        assert r.returncode == 0, r.stdout + r.stderr
        top = read(os.path.join(b, "t.top.gpj"))
        assert f'-os_dir "{want}"' in top, (name, top)
        assert "NOT-SPECIFIED" not in top, (name, top)
    print("ok  os_dir int178 (Green Hills MULTI top project)")


def test_asm_ghs_generator(tmp):
    """With the Green Hills MULTI generator, assembly files must reach gbuild with
    no file type, so gbuild goes by the extension: CMake writes the source
    language as the type, and 'tcr.ppc [C]' compiles assembly as C."""
    if not shutil.which("cmake"):
        print("skip asm with Green Hills MULTI (cmake missing)")
        return
    if "Green Hills MULTI" not in subprocess.run(["cmake", "--help"], capture_output=True,
                                                 text=True).stdout:
        print("skip asm with Green Hills MULTI (generator not available)")
        return
    root = os.path.join(tmp, "asmghs")
    r_ = root.replace(os.sep, "/")
    for t in ("gbuild", "ccintppc"):
        write(os.path.join(root, "comp"), t + ".exe", "")
    os.makedirs(os.path.join(root, "int178"), exist_ok=True)
    write(root, "tc.cmake", f"""
        set(CMAKE_SYSTEM_NAME GHS-MULTI)
        set(CMAKE_MAKE_PROGRAM "{r_}/comp/gbuild.exe")
        set(CMAKE_C_COMPILER "{r_}/comp/ccintppc.exe")
        set(CMAKE_C_COMPILER_ID GHS)
        set(CMAKE_C_COMPILER_FORCED TRUE)
        set(CMAKE_C_COMPILER_ID_RUN TRUE)
        set(GHS_OS_DIR "{r_}/int178")
        """)
    write(root, "src/default.gpj", "#!gbuild\n[Library]\nmain.c\ntcr.ppc\nx.s\nsub.gpj\n")
    write(root, "src/sub.gpj", "#!gbuild\n[Subproject]\n -DSUBASM\ny.800\n")
    for f in ("main.c", "tcr.ppc", "x.s", "y.800"):
        write(root, "src/" + f, "")
    gen = os.path.join(root, "gen")
    convert(os.path.join(root, "src", "default.gpj"), os.path.join(gen, "CMakeLists.txt"),
            "--standalone", "t")
    b = os.path.join(root, "b")
    r = subprocess.run(["cmake", "-S", gen, "-B", b, "-G", "Green Hills MULTI",
                        "-T", os.path.join(root, "comp"), "-A", "ppc",
                        "--toolchain", os.path.join(root, "tc.cmake")], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    gpjs = ""
    for dp, _, fs in os.walk(os.path.join(b, "CMakeFiles", "default.dir")):
        for f_ in fs:
            gpjs += read(os.path.join(dp, f_))
    lines = [ln.strip() for ln in gpjs.splitlines()]
    for f in ("tcr.ppc", "x.s", "y.800"):
        hits = [ln for ln in lines if ln.endswith(f) or (f + " [") in ln]
        assert hits and all(ln.endswith(f) for ln in hits), (f, gpjs)   # no [C] / [ASM]
    assert "-DSUBASM" in lines, gpjs                                     # per-file option kept
    print("ok  assembly with Green Hills MULTI (no file type, gbuild uses the extension)")


def have_build_tools():
    return shutil.which("cmake") and shutil.which("ninja") and shutil.which("gcc")


def test_option_order(tmp):
    """gbuild passes inherited options first and a project's own after them, so
    the child's setting wins (manual: a top-level -cpu overridden in a
    sub-project). The CMake output must keep that order: top-level -D/-I/options
    first, the target's after, and no second copy from linking <ns>_common."""
    if not have_build_tools():
        print("skip option order (cmake/ninja/gcc missing)")
        return
    root = os.path.join(tmp, "order")
    write(root, "default.gpj", "#!gbuild\n[Project]\n -DMODE=1\n -Iri\n -O1\napp.gpj [Program]\n")
    write(root, "app.gpj", "#!gbuild\n[Program]\n -DMODE=2\n -Iti\n -O2\n -o app\nmain.c\n")
    write(root, "ri/who.h", '#define WHO "root"\n')
    write(root, "ti/who.h", '#define WHO "target"\n')
    write(root, "main.c", '#include <stdio.h>\n#include "who.h"\n'
                          'int main(void) { printf("%s %d\\n", WHO, MODE); return 0; }\n')
    gen = os.path.join(root, "gen")
    convert(os.path.join(root, "default.gpj"), os.path.join(gen, "CMakeLists.txt"),
            "--standalone", "o")
    b = os.path.join(root, "b")
    env = dict(os.environ, CC="gcc", CXX="g++")
    for cmd in (["cmake", "-S", gen, "-B", b, "-G", "Ninja"], ["cmake", "--build", b]):
        r = subprocess.run(cmd, capture_output=True, text=True, env=env)
        assert r.returncode == 0, r.stdout + r.stderr
    ninja = read(os.path.join(b, "build.ninja"))
    assert "DEFINES = -DMODE=1 -DMODE=2" in ninja, ninja
    assert "FLAGS = -O1 -O2" in ninja, ninja
    exe = [os.path.join(b, f) for f in os.listdir(b) if f.startswith("app")][0]
    r = subprocess.run([exe], capture_output=True, text=True)
    # gbuild order: the top project's -I is searched first, the program's -D wins
    assert r.stdout.strip() == "root 2", r.stdout
    print("ok  option order: inherited options first, a project's own win")


def test_shared_file_scopes(tmp):
    """The same source compiled by two targets with different per-file options
    (subprojects with other options, or none): CMake keeps one set of per-file
    options per file per directory, so the second target goes to its own folder
    under _gpj_scope/, and each target compiles the file with its own options."""
    root = os.path.join(tmp, "scopes")
    write(root, "default.gpj", "#!gbuild\n[Project]\nprog.gpj [Program]\n")
    write(root, "prog.gpj", "#!gbuild\n[Program]\n -o prog\nmain.c\nliba.gpj [Library]\n"
                            "libb.gpj [Library]\nlibc.gpj [Library]\n")
    write(root, "liba.gpj", "#!gbuild\n[Library]\nffs_a.gpj [Subproject]\n")
    write(root, "ffs_a.gpj", "#!gbuild\n[Subproject]\n -DINT_178\n -DWHICH=a\nffs/shared.c\n")
    write(root, "libb.gpj", "#!gbuild\n[Library]\nffs_b.gpj [Subproject]\n")
    write(root, "ffs_b.gpj", "#!gbuild\n[Subproject]\n -DWHICH=b\nffs/shared.c\n")
    write(root, "libc.gpj", "#!gbuild\n[Library]\nffs/shared.c\n")   # no per-file options
    write(root, "ffs/shared.c", "#ifdef INT_178\n#define V 178\n#else\n#define V 0\n#endif\n"
                                "#ifndef WHICH\n#define WHICH c\n#endif\n#define CAT(x) shared_##x\n"
                                "#define F(x) CAT(x)\nint F(WHICH)(void) { return V; }\n")
    write(root, "main.c", "#include <stdio.h>\nint shared_a(void); int shared_b(void); int shared_c(void);\n"
                          'int main(void) { printf("%d %d %d\\n", shared_a(), shared_b(), shared_c());'
                          " return 0; }\n")
    gen = os.path.join(root, "gen")
    _, out = convert(os.path.join(root, "default.gpj"), os.path.join(gen, "CMakeLists.txt"),
                  "--standalone", "s")
    assert "different per-file options" not in out, out
    scoped = [d for d in os.listdir(os.path.join(gen, "_gpj_scope"))]
    assert len(scoped) == 2, scoped                      # liba stays, libb and libc move
    if have_build_tools():
        b = os.path.join(root, "b")
        env = dict(os.environ, CC="gcc", CXX="g++")
        for cmd in (["cmake", "-S", gen, "-B", b, "-G", "Ninja"], ["cmake", "--build", b]):
            r = subprocess.run(cmd, capture_output=True, text=True, env=env)
            assert r.returncode == 0, r.stdout + r.stderr
        exe = [os.path.join(b, f) for f in os.listdir(b) if f.startswith("prog")][0]
        r = subprocess.run([exe], capture_output=True, text=True)
        assert r.stdout.strip() == "178 0 0", r.stdout
    help_ = subprocess.run(["cmake", "--help"], capture_output=True, text=True).stdout \
        if shutil.which("cmake") else ""
    if "Green Hills MULTI" in help_:
        r_ = root.replace(os.sep, "/")
        for t in ("gbuild", "ccintppc"):
            write(os.path.join(root, "comp"), t + ".exe", "")
        os.makedirs(os.path.join(root, "int178"), exist_ok=True)
        write(root, "tc.cmake", f"""
            set(CMAKE_SYSTEM_NAME GHS-MULTI)
            set(CMAKE_MAKE_PROGRAM "{r_}/comp/gbuild.exe")
            set(CMAKE_C_COMPILER "{r_}/comp/ccintppc.exe")
            set(CMAKE_C_COMPILER_ID GHS)
            set(CMAKE_C_COMPILER_FORCED TRUE)
            set(CMAKE_C_COMPILER_ID_RUN TRUE)
            set(GHS_OS_DIR "{r_}/int178")
            """)
        bg = os.path.join(root, "bg")
        r = subprocess.run(["cmake", "-S", gen, "-B", bg, "-G", "Green Hills MULTI",
                            "-T", os.path.join(root, "comp"), "-A", "ppc",
                            "--toolchain", os.path.join(root, "tc.cmake")], capture_output=True, text=True)
        assert r.returncode == 0, r.stdout + r.stderr
        seen = {}
        for dp, _, fs in os.walk(bg):
            for f_ in fs:
                if f_.endswith(".gpj") and os.path.basename(dp) in ("liba.dir", "libb.dir", "libc.dir"):
                    seen.setdefault(os.path.basename(dp)[3], "")
                    seen[os.path.basename(dp)[3]] += read(os.path.join(dp, f_))
        assert "-DINT_178" in seen["a"] and "-DWHICH=a" in seen["a"], seen
        assert "-DINT_178" not in seen["b"] and "-DWHICH=b" in seen["b"], seen
        assert "-DINT_178" not in seen["c"] and "-DWHICH" not in seen["c"], seen
    print("ok  a file shared by targets keeps each target's per-file options")


def build_and_run(src, build, exe_rel):
    env = dict(os.environ, CC="gcc", CXX="g++", ASM="gcc")
    for cmd in (["cmake", "-S", src, "-B", build, "-G", "Ninja"], ["cmake", "--build", build]):
        r = subprocess.run(cmd, capture_output=True, text=True, env=env)
        assert r.returncode == 0, f"{' '.join(cmd)} failed:\n{r.stdout}\n{r.stderr}"
    r = subprocess.run([os.path.join(build, exe_rel)], capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout.strip() == "OK", (r.returncode, r.stdout, r.stderr)


def read(path):
    with open(path) as f:
        return f.read()


def test_split(tmp):
    # Layout A: top-level file next to default.gpj, a [Library] in that folder too.
    root = os.path.join(tmp, "split_in")
    for k, v in SAMPLE.items():
        write(root, k, v)
    with open(os.path.join(root, "default.gpj"), "a", newline="\n") as f:
        f.write("rootlib.gpj\t\t[Library]\n")
    write(root, "rootlib.gpj", "#!gbuild\n[Library]\nrootlib.c\n")
    write(root, "rootlib.c", "int rootlib(void) { return 1; }\n")
    top = os.path.join(root, "CMakeLists.txt")
    convert(os.path.join(root, "default.gpj"), top, "--split", "--standalone", "host",
            "--asm-language", "ASM")
    t_top, t_math, t_app = (read(os.path.join(root, p, "CMakeLists.txt"))
                            for p in ("", "libs/mathlib", "app"))
    assert 'add_subdirectory("libs/mathlib")' in t_top and 'add_subdirectory("app")' in t_top, t_top
    assert "project(host LANGUAGES C CXX ASM)" in t_top
    assert "add_library(rootlib STATIC)" in t_top            # target in the top folder
    assert "add_library(mathlib STATIC)" not in t_top
    assert "add_library(ghs_common INTERFACE)" in t_top
    assert "add_library(mathlib STATIC)" in t_math and "add_executable" not in t_math
    # per-file properties live with the target that compiles the files
    assert 'set_source_files_properties("${CMAKE_CURRENT_LIST_DIR}/src/mul.cpp"' in t_math, t_math
    assert '"${CMAKE_CURRENT_LIST_DIR}/helpers/helper.c"' in t_math
    assert "add_executable(app)" in t_app and "util" in t_app
    assert not os.path.exists(os.path.join(root, "libs", "mathlib", "helpers", "CMakeLists.txt"))
    # regenerating over generated files is fine
    convert(os.path.join(root, "default.gpj"), top, "--split", "--standalone", "host",
            "--asm-language", "ASM", "-q")
    print("ok  split layout A text checks")

    # Layout B: top-level file outside the .gpj folders -> explicit binary dirs.
    rootb = os.path.join(tmp, "split_out")
    for k, v in SAMPLE.items():
        write(rootb, k, v)
    topb = os.path.join(rootb, "cmake", "ghs", "CMakeLists.txt")
    convert(os.path.join(rootb, "default.gpj"), topb, "--split", "--asm-language", "ASM")
    t_topb = read(topb)
    assert ('add_subdirectory("${CMAKE_CURRENT_LIST_DIR}/../../libs/mathlib" _gpj/mathlib)'
            in t_topb), t_topb
    print("ok  split layout B text checks")

    # A hand-written CMakeLists.txt is never overwritten, and nothing is written.
    rootc = os.path.join(tmp, "split_guard")
    for k, v in SAMPLE.items():
        write(rootc, k, v)
    write(rootc, "app/CMakeLists.txt", "# mine\n")
    r = subprocess.run([sys.executable, TOOL, os.path.join(rootc, "default.gpj"), "--split",
                        "-o", os.path.join(rootc, "CMakeLists.txt")], capture_output=True, text=True)
    assert r.returncode == 1 and "not generated by gpj2cmake" in r.stderr, r.stderr
    assert read(os.path.join(rootc, "app", "CMakeLists.txt")) == "# mine\n"
    assert not os.path.exists(os.path.join(rootc, "libs", "mathlib", "CMakeLists.txt"))
    r = subprocess.run([sys.executable, TOOL, os.path.join(rootc, "default.gpj"), "--split",
                        "--dry-run", "--force", "-o", os.path.join(rootc, "CMakeLists.txt")],
                       capture_output=True, text=True)
    assert r.returncode == 0 and "would write" in r.stderr
    assert read(os.path.join(rootc, "app", "CMakeLists.txt")) == "# mine\n"
    print("ok  split never overwrites hand-written files; --dry-run writes nothing")

    if not have_build_tools():
        print("skip split builds: cmake/ninja/gcc not found")
        return
    build_and_run(root, os.path.join(root, "build"), os.path.join("app", "app.exe"))
    write(rootb, "CMakeLists.txt", """
        cmake_minimum_required(VERSION 3.16)
        project(host LANGUAGES C CXX ASM)
        add_subdirectory(cmake/ghs)
        """)
    build_and_run(rootb, os.path.join(rootb, "build"),
                  os.path.join("cmake", "ghs", "_gpj", "app", "app.exe"))
    print("ok  both split layouts build and run")


if __name__ == "__main__":
    tmp = tempfile.mkdtemp(prefix="gpj2cmake-")
    try:
        test_ghs_text(tmp)
        test_manual_constructs(tmp)
        test_source_dir_search(tmp)
        test_toolchain_macros(tmp)
        test_macro_order(tmp)
        test_output_folder(tmp)
        test_spaced_option_values(tmp)
        test_split_external(tmp)
        test_option_values_per_generator(tmp)
        test_os_dir_int178(tmp)
        test_asm_ghs_generator(tmp)
        test_option_order(tmp)
        test_shared_file_scopes(tmp)
        test_sample_build(tmp)
        test_split(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("all tests passed")
