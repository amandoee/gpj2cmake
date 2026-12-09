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
        [Project]
        \t-cpu=cortexr5
        \t-bsp generic
        \t--gnu_asm
        \t-I$GHS_SDK/include
        \t-L"$(GHS_SDK)/lib"
        drivers/drivers.gpj\t\t[Library]
        firmware/firmware.gpj\t\t[Program]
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
        """,
    "drivers/uart.c": "",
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
        '"SHELL:-bsp generic"',
        'target_link_options(ghs_common INTERFACE',
        '"${GHS_SDK}/include"',
        '"${GHS_SDK}/lib"',
        'set(GHS_SDK "$ENV{GHS_SDK}" CACHE STRING',
        'add_library(drivers STATIC)',
        'set_target_properties(drivers PROPERTIES PREFIX "" OUTPUT_NAME "libdrivers" SUFFIX ".a")',
        '"VERSION_STR=\\"1.2\\""',
        '"LIST=a\\;b"',
        '"${CMAKE_CURRENT_LIST_DIR}/../drivers/vectors.arm"\n    PROPERTIES LANGUAGE C)',
        'add_executable(fw)',
        'OUTPUT_NAME "fw" SUFFIX ".elf"',
        '"SHELL:-e __start"',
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


if __name__ == "__main__":
    tmp = tempfile.mkdtemp(prefix="gpj2cmake-")
    try:
        test_ghs_text(tmp)
        test_sample_build(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("all tests passed")
