#!/usr/bin/env python3
"""
gpj2cmake - translate a Green Hills gbuild project tree (default.gpj and every
.gpj it references) into native CMake targets.

    python gpj2cmake.py path/to/default.gpj -o cmake/ghs/CMakeLists.txt

The output can be pulled into an existing CMake project with
add_subdirectory(cmake/ghs) or include(cmake/ghs/CMakeLists.txt). Every
[Library] becomes add_library(STATIC), every [Program] becomes add_executable,
and [Project]/[Subproject]/[Container] levels are flattened, with gbuild's
option inheritance applied:

  * options in the top-level .gpj header    -> INTERFACE target <ns>_common
  * options on/inside a Library or Program   -> target_* commands
  * options below the target (subprojects,
    individual files)                        -> set_source_files_properties

Anything that cannot be translated faithfully is reported on stderr and, where
it matters, left as a TODO comment in the output. Only the standard library is
used.
"""
from __future__ import annotations

import argparse
import os
import posixpath
import re
import shutil
import sys
from dataclasses import dataclass, field

__version__ = "0.5.5"

SENT = "\x00"  # wraps unresolved macro names: \x00NAME\x00 -> ${NAME} in CMake

C_EXT = {".c", ".i"}
CXX_EXT = {".cc", ".cpp", ".cxx", ".c++", ".ii"}  # compared lower-case; ".C" handled apart
ASM_EXT = {".s", ".asm", ".arm", ".arm64", ".ppc", ".850", ".800", ".v850",
           ".rh850", ".68", ".mip", ".tri", ".sx", ".cppasm"}
HDR_EXT = {".h", ".hh", ".hpp", ".hxx", ".h++", ".inl", ".inc"}
LD_EXT = {".ld", ".lnk"}
OBJ_EXT = {".o", ".obj"}
ARCHIVE_EXT = {".a", ".lib"}
# Listed in projects but never compiled: board setup, connections, MULTI
# scripts, INTEGRITY files, build configs, options files, documentation.
NOBUILD_EXT = {".mbs", ".dbs", ".con", ".rc", ".irc", ".prc", ".bsp", ".int", ".gpc",
               ".opt", ".pdf", ".txt", ".md", ".htm", ".html", ".doc", ".docx"}

TYPE_MAP = {
    # project files (appendix C, "File Types")
    "program": "program",
    "library": "library",
    "merged library": "library",
    "singleton library": "singleton",
    "relocatable object": "relobj",
    "shared object": "shared",
    "dll": "shared",
    "project": "group",
    "subproject": "group",
    "container": "group",
    "select one": "select",
    "reference": "reference",
    "auto include": "auto",
    "integrity application": "integrity",
    "build configuration": "ignore",
    # source, object and other files
    "c": "c",
    "c++": "cxx",
    "cxx": "cxx",
    "c/c++": None,          # infer from extension
    "asm": "asm",
    "assembly": "asm",
    "assembler": "asm",
    "linker directives": "ld",
    "header": "header",
    "object": "obj",
    "object file": "obj",
    "prebuilt library": "obj",
    "linker raw file": "raw",
    "text": "ignore",
    "doc": "ignore",
    "portable document format": "ignore",
    "board setup": "ignore",
    "target connections": "ignore",
    "script": "ignore",
    "bsp description": "ignore",
    "integrate file": "ignore",
    "integrate": "ignore",
}
PROJECT_KINDS = {"program", "library", "singleton", "relobj", "shared", "group", "select",
                 "reference", "auto", "integrity"}
TARGET_KINDS = {"program", "library", "singleton", "relobj", "shared"}
LIB_KINDS = {"library", "singleton", "relobj", "shared"}
OBJECT_KINDS = {"singleton", "relobj"}   # emitted as add_library(OBJECT)

# Driver options that take their value as the next token.
TWO_TOKEN = {"-o", "-I", "-D", "-U", "-L", "-l", "-bsp", "-os_dir", "-e", "-T",
             "-include", "-object_dir"}
# Driver options that only matter when linking.
LINK_EXACT = {"-nostdlib", "-nostartfiles", "-e", "-delete", "-strip", "-Mn",
              "-Mx", "-Ml", "-Mu", "-map", "-callgraph", "-relprog", "-keepmap"}
LINK_PREFIX = ("-map=", "-entry=", "-keep=", "-Wl,", "-lnk=", "-e=")
# Driver options that matter for both compiling and linking (target selection).
BOTH_EXACT = {"-G", "-g", "-bigendian", "-littleendian", "-fsoft", "-fsingle",
              "-fhard", "-fnone", "-thumb", "-arm", "-sda", "-pic", "-pid",
              "-dual_debug", "-non_shared", "-shared", "-dynamic", "-bsp",
              "-os_dir"}
BOTH_PREFIX = ("-cpu=", "-sda=", "-fpu=", "-fp=", "-bsp=", "-os_dir=")
DROPPED_PREFIX = ("-object_dir",)
# '-opt=value' forms whose value is never rewritten as a file path
NO_FILE_VALUE = ("-D", "-U", "-I", "-L", "-l", "-cpu=", "-bsp=", "-fpu=", "-fp=", "-sda=")
BACKSLASH = chr(92)  # CMake owns object placement


class Unknown(Exception):
    """A conditional referenced something we cannot evaluate."""


# --------------------------------------------------------------------------
# small helpers

def norm(p: str) -> str:
    return posixpath.normpath(p.replace("\\", "/"))


def is_abs(p: str) -> bool:
    return p.startswith("/") or bool(re.match(r"^[A-Za-z]:/", p))


def resolve_path(p: str, base: str) -> str:
    p = p.replace("\\", "/")
    if p.startswith(SENT) or is_abs(p):
        return norm(p) if not p.startswith(SENT) else p
    return norm(posixpath.join(base, p))


def read_cmake_vars(path: str) -> tuple[dict, list]:
    """The variables a CMake toolchain file sets, by reading its set()
    commands in order (${VAR}, $ENV{VAR} and CMAKE_CURRENT_LIST_DIR are
    expanded). Control flow is not evaluated: notes says what was skipped."""
    with open(path, encoding="utf-8", errors="replace") as f:
        text = f.read()
    here = norm(os.path.dirname(os.path.abspath(path)))
    vars_ = {"CMAKE_CURRENT_LIST_DIR": here, "CMAKE_CURRENT_LIST_FILE": norm(os.path.abspath(path))}
    out, notes = {}, []
    text = re.sub(r"#\[(=*)\[.*?\]\1\]", "", text, flags=re.S)      # bracket comments
    i, n = 0, len(text)

    def expand(v):
        for _ in range(10):
            new = re.sub(r"\$ENV\{(\w+)\}", lambda m: os.environ.get(m.group(1), ""), v)
            new = re.sub(r"\$\{(\w+)\}", lambda m: vars_.get(m.group(1), ""), new)
            if new == v:
                break
            v = new
        return v

    while i < n:
        m = re.compile(r'#[^\n]*|"(?:[^"\\]|\\.)*"|([A-Za-z_]\w*)\s*\(').search(text, i)
        if not m:
            break
        i = m.end()
        if not m.group(1):
            continue
        cmd = m.group(1).lower()
        args, cur, depth = [], None, 0
        while i < n:
            ch = text[i]
            if ch == '"':
                j = i + 1
                buf = []
                while j < n and text[j] != '"':
                    if text[j] == "\\" and j + 1 < n:
                        buf.append({"n": "\n", "t": "\t", '"': '"', "\\": "\\"}.get(text[j + 1],
                                                                                text[j + 1]))
                        j += 2
                        continue
                    buf.append(text[j]); j += 1
                args.append(("".join(buf), True)); i = j + 1
                continue
            if ch == "#":
                while i < n and text[i] != "\n":
                    i += 1
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                if depth == 0:
                    i += 1
                    break
                depth -= 1
            if ch.isspace() or ch in "()":
                i += 1
                continue
            j = i
            while j < n and not text[j].isspace() and text[j] not in '()"#':
                j += 1
            args.append((text[i:j], False)); i = j
        if cmd == "set" and args:
            name = expand(args[0][0])
            vals = [a for a in args[1:]]
            for kw in ("PARENT_SCOPE",):
                vals = [a for a in vals if not (not a[1] and a[0] == kw)]
            for k, a in enumerate(vals):
                if not a[1] and a[0] == "CACHE":
                    vals = vals[:k]
                    break
            value = ";".join(expand(a[0]) for a in vals)
            m2 = re.fullmatch(r"ENV\{(\w+)\}", name)
            if m2:
                name = m2.group(1)
            vars_[name] = value
            out[name] = value
        elif cmd in ("if", "elseif", "else", "foreach", "while", "function", "macro"):
            if "control flow" not in notes:
                notes.append("control flow")
        elif cmd == "include":
            notes.append("include(" + " ".join(a[0] for a in args) + ")")
    return out, notes


def show_macros(s: str) -> str:
    """An internal path with unresolved macros, as the user wrote it ($NAME)."""
    return re.sub(SENT + r"(\w+)" + SENT, r"$\1", s)


def strip_comment(s: str) -> str:
    """Drop a '#' comment: a '#' outside double quotes, at the start or after
    whitespace, comments out the rest of the line (appendix C)."""
    inq = False
    i = 0
    while i < len(s):
        ch = s[i]
        if inq and ch == "\\" and i + 1 < len(s):
            i += 2
            continue
        if ch == '"':
            inq = not inq
        elif ch == "#" and not inq and (i == 0 or s[i - 1].isspace()):
            return s[:i].rstrip()
        i += 1
    return s


def tokenize(s: str) -> list[str]:
    """Split on whitespace; "..." groups (quotes removed). Inside quotes a
    doubled backslash is one backslash, as gbuild requires. A backslash before
    a quote is a literal quote. Other backslashes are kept (Windows paths)."""
    toks, cur, inq, have = [], [], False, False
    i = 0
    while i < len(s):
        ch = s[i]
        if ch == "\\" and i + 1 < len(s) and (s[i + 1] == '"' or (inq and s[i + 1] == "\\")):
            cur.append(s[i + 1]); have = True; i += 2; continue
        if ch == '"':
            inq = not inq; have = True; i += 1; continue
        if ch.isspace() and not inq:
            if have:
                toks.append("".join(cur)); cur = []; have = False
            i += 1; continue
        cur.append(ch); have = True; i += 1
    if have:
        toks.append("".join(cur))
    return toks


MACRO_RE = re.compile(r"\$(?:\{(\w+)\}|\((\w+)\)|(\w+))")
# ${%expand_path(..)} / ${%option_value(..)}, and the same without ${ } as some trees write it
FUNC_RE = re.compile(r"\$\{%(\w+)\(([^()]*)\)\}|%(expand_path|option_value)\(([^()]*)\)")


# Absolute paths that came from the toolchain file, the environment or PATH:
# written back as ${NAME} so CMake decides them when it runs. Set by Emitter.
VAR_PATHS: list = []   # (compiled regex, NAME), longest value first


TOOLS_MACROS = ("GHS_TOOLS_DIR", "__TOOLS_DIR__")   # gbuild's own folder


def to_vars(s: str) -> str:
    for rx, name in VAR_PATHS:
        s = rx.sub(lambda m: SENT + name + SENT, s)
    return s


SCOPE_DIR = "_gpj_scope"         # targets that need their own per-file options
EXTERNAL_DIR = "_gpj_external"   # --split: targets whose .gpj is outside the project
LISTDIR = "\x01"   # becomes ${CMAKE_CURRENT_LIST_DIR} after escaping
# Where paths inside the project are written relative to: set by Emitter for
# the file it is writing (it changes per file with --split).
PATH_CTX = {"top": None, "outdir": None}
_PATH_CHARS = r"[^\s\"';,=]*"


def to_listdir(s: str) -> str:
    """Absolute paths inside the project tree, written relative to the CMake
    file being generated, so the output still works when the tree moves."""
    top, outdir = PATH_CTX["top"], PATH_CTX["outdir"]
    if not top or not outdir or top.lower() not in s.lower():
        return s
    flags = re.I if os.name == "nt" else 0

    def sub(m):
        try:
            rel = os.path.relpath(m.group(0), outdir).replace("\\", "/")
        except ValueError:
            return m.group(0)
        return LISTDIR if rel == "." else LISTDIR + "/" + rel
    return re.sub(re.escape(top) + r"(?=/|$|[\s\"';,])" + _PATH_CHARS, sub, s, flags=flags)


def cm_escape(s: str) -> str:
    s = to_listdir(to_vars(s))
    s = s.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace(";", "\\;")
    s = s.replace(LISTDIR, "${CMAKE_CURRENT_LIST_DIR}")
    return re.sub(SENT + r"(\w+)" + SENT, r"${\1}", s)


def cm_str(s: str) -> str:
    return '"' + cm_escape(s) + '"'


def cm_list(items: list) -> str:
    """One quoted CMake list (items joined by an unescaped ';')."""
    return '"' + ";".join(cm_escape(x) for x in dict.fromkeys(items)) + '"'


# An option and its value ('-os_dir dir') are kept as "SHELL:-os_dir dir" inside.
# CMake groups SHELL: items for Ninja/Makefiles, but the Green Hills MULTI
# generator writes each word on its own .gpj line, where gbuild then finds
# '-os_dir' without its value; there a plain "-os_dir dir" item is one line.
# The preamble picks the form when CMake runs (GPJ2CMAKE_SHELL/_SEP/_Q).
def cm_opt(x: str) -> str:
    if x.startswith("SHELL:"):
        return '"${GPJ2CMAKE_SHELL}' + cm_escape(x[6:]) + '"'
    return cm_str(x)


def cm_opt_list(items: list) -> str:
    """Source-file COMPILE_OPTIONS: no SHELL: support in CMake, so the value is
    a separate list item (Ninja/Makefiles) or on the same line (GHS MULTI)."""
    out = []
    for x in dict.fromkeys(items):
        if not x.startswith("SHELL:"):
            out.append(cm_escape(x))
            continue
        opt, _, val = x[6:].partition(" ")
        if len(val) >= 2 and val[0] == val[-1] == '"':
            val = "${GPJ2CMAKE_Q}" + cm_escape(val[1:-1]) + "${GPJ2CMAKE_Q}"
        else:
            val = cm_escape(val)
        out.append(cm_escape(opt) + "${GPJ2CMAKE_SEP}" + val)
    return '"' + ";".join(out) + '"'


# --------------------------------------------------------------------------
# data model

@dataclass
class Opts:
    defines: list = field(default_factory=list)
    includes: list = field(default_factory=list)
    compile: list = field(default_factory=list)
    link: list = field(default_factory=list)
    link_dirs: list = field(default_factory=list)
    link_libs: list = field(default_factory=list)
    linker_files: list = field(default_factory=list)
    link_inputs: list = field(default_factory=list)

    def plus(self, other: "Opts") -> "Opts":
        return Opts(*(getattr(self, f) + getattr(other, f) for f in self.__dataclass_fields__))

    def empty(self) -> bool:
        return not any(getattr(self, f) for f in self.__dataclass_fields__)

    def key(self):
        return tuple(tuple(getattr(self, f)) for f in self.__dataclass_fields__)


@dataclass
class Directives:
    """Per-node settings that are not inherited by children."""
    output: str | None = None
    source_dirs: list = field(default_factory=list)  # :sourceDir search path
    select: list = field(default_factory=list)       # :select extension priority
    reference: str | None = None                     # :reference=a;b;c
    output_dir: str | None = None
    commands: list = field(default_factory=list)  # (kind, text)


@dataclass
class Entry:
    name: str
    type: str | None
    tokens: list
    lineno: int
    macros: dict
    optional: bool = False   # {optional}: skip quietly if the file does not exist


@dataclass
class GpjFile:
    path: str
    header_type: str | None
    header_tokens: list
    entries: list


@dataclass
class Source:
    path: str
    lang: str          # c | cxx | asm
    opts: Opts


@dataclass
class Target:
    name: str
    kind: str          # library | program | shared
    gpj: str
    opts: Opts
    directives: Directives
    sources: list = field(default_factory=list)
    headers: list = field(default_factory=list)
    linker_files: list = field(default_factory=list)
    link_inputs: list = field(default_factory=list)
    deps: list = field(default_factory=list)       # Target objects
    commands: list = field(default_factory=list)
    output_file: str | None = None
    no_common: bool = False   # inside a [Reference]: no inherited options at all


# --------------------------------------------------------------------------
# converter

class Converter:
    def __init__(self, macros: dict, use_env: bool = True):
        self.cli_macros = dict(macros)
        self.use_env = use_env
        self.warnings: list[str] = []
        self.unresolved: dict[str, str] = {}      # name -> first location
        self.gpj_files: list[str] = []
        self.primary_target: str | None = None
        self.root_opts = Opts()
        self.targets: dict[str, Target] = {}
        self.orphans: list[str] = []
        self.dropped: dict[str, int] = {}
        self._stack: list[str] = []
        self._names: set[str] = set()
        self.prefix = ""
        self.top_dir = ""
        self.settings: dict[str, str] = {}      # top-level key=value lines (not translated)
        self.imported: list[str] = []           # names from 'import' lines
        self.optional_missing: list[str] = []   # {optional} entries whose file is absent
        self._unknown_quals: dict[str, int] = {}
        self.want_config: str | None = None      # --config
        self.configs: list[tuple] = []           # defineConfig (descriptive, short)
        self.current_config: str | None = None   # short name of the active one
        self.opt_values: dict[str, str] = {}     # for ${%option_value(-opt)}
        self.approx: dict[str, int] = {}         # {command=}/{filetype=} kept as-is
        self.select_skipped = 0
        self.pending_refs: list[tuple] = []
        self._file_index: dict[str, dict] = {}
        # gbuild macros from outside the .gpj files: name -> (value, source, cmake default)
        self.toolchain: dict[str, tuple] = {}
        self.detected: dict[str, tuple] = {}
        self.used_ext: dict[str, tuple] = {}
        self._expanding: set[str] = set()
        self.spaced: dict[str, int] = {}          # '-opt value' options seen
        self.os_dir: tuple[str, str] | None = None  # (INTEGRITY folder, where from)
        self.stray: dict[str, int] = {}           # words in options that follow no option
        self._noted: set[str] = set()

    # ---- diagnostics
    def warn(self, loc: str, msg: str):
        self.warnings.append(f"{loc}: {msg}")

    # ---- macros
    def expand(self, s: str, macros: dict, loc: str) -> str:
        def func(m):
            name = m.group(1) or m.group(3)
            arg = self.expand(m.group(2) if m.group(1) else m.group(4), macros, loc).strip().strip('"')
            if name == "expand_path":   # relative to the Top Project's folder
                return resolve_path(arg, self.top_dir)
            if name == "option_value":
                if arg in self.opt_values:
                    return self.opt_values[arg]
                self.warn(loc, f"${{%option_value({arg})}}: {arg} is not set above this point; "
                               "expanded to an empty string")
                return ""
            self.warn(loc, f"unknown macro function %{name}(); left as is")
            return m.group(0)
        s = FUNC_RE.sub(func, s)

        def rep(m):
            name = m.group(1) or m.group(2) or m.group(3)
            if name in macros:
                return self.macro_text(name, macros, loc)
            ext = self.ext_lookup(name)
            if ext is not None:
                self.used_ext.setdefault(name, ext)
                # a path is needed now to find files; the output gets ${NAME} back
                v = ext[0].replace("\\", "/")
                return v if is_abs(v) else SENT + name + SENT
            self.unresolved.setdefault(name, loc)
            return SENT + name + SENT
        return MACRO_RE.sub(rep, s)

    def ext_lookup(self, name: str):
        """A macro from outside the .gpj files: the toolchain file, then the
        environment, then what was found on PATH. (value, source, cmake default)."""
        if name in self.toolchain:
            return self.toolchain[name]
        if self.use_env and name in os.environ:
            return (os.environ[name], "environment", f"$ENV{{{name}}}")
        return self.detected.get(name)

    def macro_text(self, name: str, macros: dict, loc: str) -> str:
        """A macro's value, expanded now: gbuild expands a macro where it is
        used, so 'macro A=${B}/x' may come before 'macro B=...'."""
        if name in self._expanding:
            self.note_once("cycle:" + name, loc, f"macro {name} refers to itself; left unexpanded")
            self.unresolved.setdefault(name, loc)
            return SENT + name + SENT
        self._expanding.add(name)
        try:
            return self.expand(macros[name], macros, loc)
        finally:
            self._expanding.discard(name)

    def macro_value(self, name: str, macros: dict):
        if name in macros:
            return self.macro_text(name, macros, "condition")
        ext = self.ext_lookup(name)
        if ext is not None:
            return ext[0]
        raise Unknown(name)

    # ---- conditionals:  #if expr   and   {isdefined(X)} line prefixes
    EXPR_TOK = re.compile(r'\s*(\d+|"(?:[^"\\]|\\.)*"|\$\{\w+\}|\$\(\w+\)|\$\w+|[A-Za-z_]\w*'
                          r'|&&|\|\||==|!=|>=|<=|[<>!(),])')

    def eval_expr(self, expr: str, macros: dict) -> bool:
        """A gbuild condition expression (appendix C, "Valid Conditions"):
        macros (bare C identifiers or $NAME), unsigned integers, "strings",
        ! && ||, == != < > <= >=, and isdefined(), isundefined(), istarget(),
        streq(), strprefix() (plus defined() for #if). Raises Unknown when the
        result depends on something we do not know."""
        toks, pos = [], 0
        while expr[pos:].strip():
            m = self.EXPR_TOK.match(expr, pos)
            if not m:
                raise Unknown(f"cannot parse '{expr[pos:].strip()}'")
            toks.append(m.group(1))
            pos = m.end()
        i = 0

        def B(b):
            return "1" if b else "0"

        def truthy(v):
            return v not in ("", "0")

        def peek():
            return toks[i] if i < len(toks) else None

        def take():
            nonlocal i
            if i >= len(toks):
                raise Unknown("unexpected end of expression")
            i += 1
            return toks[i - 1]

        def defined(name):
            return name in macros or self.ext_lookup(name) is not None

        def name_of(t):          # a macro NAME argument
            return t[1:-1] if t.startswith('"') else t.lstrip("$").strip("{}()")

        def literal(t):          # a string argument
            if t.startswith('"'):
                return t[1:-1].replace('\\"', '"')
            if t.startswith("$"):
                return self.macro_value(name_of(t), macros)
            return t

        def args():
            if take() != "(":
                raise Unknown("expected (")
            out = []
            if peek() == ")":
                take()
                return out
            while True:
                out.append(take())
                t = take()
                if t == ")":
                    return out
                if t != ",":
                    raise Unknown("expected , or )")

        def primary():
            t = take()
            if t == "(":
                v = orx()
                if take() != ")":
                    raise Unknown("missing )")
                return v
            if t.startswith('"'):
                return literal(t)
            if t.isdigit():
                return t
            if t.startswith("$"):
                return self.macro_value(name_of(t), macros)
            if t in ("isdefined", "defined", "isundefined", "istarget", "streq", "strprefix") \
                    and peek() == "(":
                a = args()
                if not a:
                    raise Unknown(f"{t}() needs an argument")
                if t in ("isdefined", "defined"):
                    return B(defined(name_of(a[0])))
                if t == "isundefined":
                    return B(not defined(name_of(a[0])))
                if t == "istarget":
                    if not self.primary_target:
                        raise Unknown("istarget() but no primaryTarget")
                    tgt = re.sub(r"\.tgt$", "", posixpath.basename(self.primary_target.replace("\\", "/")),
                                 flags=re.I)
                    return B(tgt.lower() == literal(a[0]).lower())
                n = name_of(a[0])
                if not defined(n):
                    return "0"
                v = self.macro_value(n, macros)
                strs = [literal(x) for x in a[1:]]
                return B(v in strs) if t == "streq" else B(any(v.startswith(x) for x in strs))
            if t == "defined":   # '#if defined NAME'
                return B(defined(name_of(take())))
            if re.fullmatch(r"[A-Za-z_]\w*", t):
                return self.macro_value(t, macros)
            raise Unknown(f"unexpected '{t}'")

        def cmp():
            a = primary()
            if peek() in ("==", "!=", ">", "<", ">=", "<="):
                op, b = take(), None
                b = primary()
                if a.isdigit() and b.isdigit():
                    x, y = int(a), int(b)
                elif op in ("==", "!="):
                    x, y = a, b
                else:
                    raise Unknown(f"'{a} {op} {b}' compares non-numbers")
                return B({"==": x == y, "!=": x != y, ">": x > y, "<": x < y,
                          ">=": x >= y, "<=": x <= y}[op])
            return a

        def unary():
            if peek() == "!":
                take()
                return B(not truthy(unary()))
            return cmp()

        def andx():
            v = unary()
            while peek() == "&&":
                take()
                r = unary()
                v = B(truthy(v) and truthy(r))
            return v

        def orx():
            v = andx()
            while peek() == "||":
                take()
                r = andx()
                v = B(truthy(v) or truthy(r))
            return v

        if not toks:
            raise Unknown("empty expression")
        result = truthy(orx())
        if i != len(toks):
            raise Unknown(f"unexpected '{toks[i]}'")
        return result

    def eval_if(self, expr: str, macros: dict) -> bool:
        return self.eval_expr(expr, macros)

    def eval_quals(self, quals: list, macros: dict, loc: str):
        """The {...} qualifiers in front of one line. Returns (include,
        optional, passes): include=False drops the line, optional marks a file
        that may be missing, passes is the {pass=...} set or None."""
        include, optional, passes = True, False, None
        for q in quals:
            low = q.lower()
            if low == "optional":
                optional = True        # on an option: kept (target support is not checked)
            elif low in ("comment", "nobuild"):
                include = False
            elif low in ("rebuild", "selectone_optional", "selectone_required") \
                    or low.startswith("optgroup="):
                pass
            elif low.startswith("pass="):
                passes = {x.upper() for x in re.split(r"[\s,]+", q[5:]) if x}
            elif low.startswith(("command=", "filetype=")):
                key = q.split("=")[0]
                self.approx[key] = self.approx.get(key, 0) + 1
            elif re.fullmatch(r"config\(\s*\w+\s*\)", q, re.I):
                short = re.search(r"\(\s*(\w+)", q).group(1)
                if not (self.current_config and short.lower() == self.current_config.lower()):
                    include = False
            else:
                try:
                    if not self.eval_expr(q, macros):
                        include = False
                except Unknown as e:
                    key = re.split(r"[(=\s]", q, maxsplit=1)[0]
                    if re.fullmatch(r"[A-Za-z_]\w*", q.strip()) and key not in ("isdefined",):
                        # a bare word: most likely a qualifier this tool does not know
                        if key not in self._unknown_quals:
                            self.warn(loc, f"unsupported line qualifier {{{q}}}; line kept "
                                           "(further uses are counted in the summary)")
                        self._unknown_quals[key] = self._unknown_quals.get(key, 0) + 1
                        continue
                    self.warn(loc, f"cannot evaluate {{{q}}} ({e}); treated as false "
                                   "(pass -m NAME=VALUE to decide it)")
                    include = False
        return include, optional, passes

    def note_once(self, key: str, loc: str, msg: str):
        if key not in self._noted:
            self._noted.add(key)
            self.warn(loc, msg)

    def expand_strict(self, s: str, macros: dict) -> str:
        return MACRO_RE.sub(lambda m: self.macro_value(m.group(1) or m.group(2) or m.group(3), macros), s)

    # ---- parsing one .gpj file
    def parse(self, path: str, macros: dict) -> GpjFile:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        except OSError as e:
            raise SystemExit(f"error: cannot read {path}: {e}")
        rel = os.path.relpath(path).replace(os.sep, "/")
        # A macro may be used above the line that defines it (gbuild reads the
        # header first): know this file's plain 'macro X=...' lines up front.
        for line in lines:
            if line[:1] in (" ", "\t"):
                continue
            fm = re.match(r"macro\s+(\w+)\s*=\s*(.*)$", strip_comment(line).strip())
            if fm and fm.group(1) not in macros:
                v = fm.group(2).strip()
                if len(v) >= 2 and v[0] == v[-1] == '"':
                    v = v[1:-1]
                macros[fm.group(1)] = v
            if re.fullmatch(r"\[[^\]]+\]", line.strip()):
                break                                   # end of the header
        header_type, header_tokens, entries = None, [], []
        cfg_tokens: list = []   # from the build configuration file, applied first
        conds: list[list] = []  # [active, taken, parent_active]

        def active():
            return all(c[0] for c in conds)

        for lineno, line in enumerate(lines, 1):
            loc = f"{rel}:{lineno}"
            raw = line.strip()
            if not raw:
                continue
            # '#if' family (not in appendix C, but used in some trees); written
            # without a space so that a comment such as "# else ..." stays a comment
            m = re.match(r"#(if|ifdef|ifndef|elif|else|endif)\b(.*)", raw)
            if m:
                kw, rest = m.group(1), strip_comment(m.group(2)).strip()
                if kw in ("if", "ifdef", "ifndef"):
                    parent = active()
                    if kw == "ifdef":
                        rest = f"defined({rest})"
                    elif kw == "ifndef":
                        rest = f"!defined({rest})"
                    val = self._cond(rest, macros, loc) if parent else False
                    conds.append([val, val, parent])
                elif kw == "elif":
                    if not conds:
                        self.warn(loc, "#elif without #if"); continue
                    c = conds[-1]
                    if c[1] or not c[2]:
                        c[0] = False
                    else:
                        c[0] = self._cond(rest, macros, loc); c[1] = c[0]
                elif kw == "else":
                    if not conds:
                        self.warn(loc, "#else without #if"); continue
                    c = conds[-1]
                    c[0] = c[2] and not c[1]; c[1] = True
                else:
                    if conds:
                        conds.pop()
                    else:
                        self.warn(loc, "#endif without #if")
                continue
            if raw.startswith("#"):
                if re.match(r"#\s*include\b", raw):
                    self.warn(loc, "#include in .gpj is not supported; ignored")
                continue            # comment, or the #!gbuild line
            if not active():
                continue
            s = strip_comment(line).strip()
            if not s:
                continue

            quals = []
            while True:
                m = re.match(r"\{([^}]*)\}\s*", s)
                if not m:
                    break
                quals.append(m.group(1).strip())
                s = s[m.end():]
            include, optional, passes = self.eval_quals(quals, macros, loc)
            if not include or not s:
                continue

            indented = line[:1] in (" ", "\t")
            if not indented:
                m = re.match(r"macro\s+(\w+)\s*=\s*(.*)$", s)
                if m:
                    val = m.group(2).strip()
                    if len(val) >= 2 and val[0] == val[-1] == '"':
                        val = val[1:-1]
                    macros[m.group(1)] = val      # expanded where it is used
                    continue
                m = re.match(r"import\s+(.+)$", s)
                if m:
                    # import NAME: an environment variable used as a macro. Unknown
                    # macros already become CMake variables defaulting to $ENV{NAME}.
                    for name in re.split(r"[\s,]+", m.group(1).strip()):
                        if name and name not in self.imported:
                            self.imported.append(name)
                    continue
                m = re.match(r"defineConfig\s*\((.*)\)\s*$", s)
                if m:
                    self.define_config(tokenize(m.group(1)), macros, cfg_tokens, loc)
                    continue
                m = re.match(r"([A-Za-z_]\w*)\s*=\s*(.*)$", s)
                if m:
                    key, val = m.group(1), self.expand(m.group(2).strip(), macros, loc)
                    if key == "primaryTarget":
                        self.primary_target = self.primary_target or val
                    else:
                        self.settings.setdefault(key, val)
                        if key == "externalDepends":
                            self.warn(loc, "externalDepends: libraries built by that other project "
                                           "tree are not converted; -l references to them stay plain "
                                           "library names (convert that tree separately)")
                        elif key == "customization":
                            self.warn(loc, f"customization file {val}: macros defined there are not "
                                           "read; pass them with -m NAME=VALUE")
                    continue
                hm = re.fullmatch(r"\[([^\]]+)\]", s)
                if hm and not entries and header_type is None and not header_tokens:
                    header_type = hm.group(1).strip()
                    continue
            if indented or s[0] in "-:":
                toks = self.option_tokens(s, macros, entries[-1].macros if entries else macros,
                                          loc, passes)
                (entries[-1].tokens if entries else header_tokens).extend(toks)
                continue
            m = re.match(r'("(?:[^"\\]|\\.)*"|\S+)\s*(?:\[([^\]]+)\])?\s*(.*)$', s)
            name = tokenize(m.group(1))[0] if m.group(1) else m.group(1)
            toks = self.option_tokens(m.group(3), macros, macros, loc, passes) if m.group(3) else []
            entries.append(Entry(self.expand(name, macros, loc), m.group(2), toks, lineno,
                                 dict(macros), optional))
        if conds:
            self.warn(rel, "unterminated #if")
        return GpjFile(path, header_type, cfg_tokens + header_tokens, entries)

    def option_tokens(self, text: str, macros: dict, macro_target: dict, loc: str, passes):
        """Tokens of one options line as (token, loc, passes). :macro=K=V defines
        a macro (for the child it is set on); :optionsFile= is read in place."""
        out = []
        for raw in tokenize(text):
            t = self.expand(raw, macros, loc)
            m = re.match(r":macro=(\w+)=(.*)$", t, re.S)
            if m:
                macro_target[m.group(1)] = m.group(2)
                continue
            m = re.match(r":optionsFile=(.+)$", t, re.I | re.S)
            if m:
                out.extend(self.read_options_file(m.group(1), macros, loc, passes))
                continue
            out.append((t, loc, passes))
        # remember string option values for ${%option_value(-opt)}
        for k, (t, _, _) in enumerate(out):
            if t.startswith("-") and "=" in t:
                self.opt_values[t.split("=", 1)[0]] = t.split("=", 1)[1]
            elif k + 1 < len(out) and (t in TWO_TOKEN or self.takes_spaced_value(t, out[k + 1][0])):
                self.opt_values[t] = out[k + 1][0]
        return out

    def read_options_file(self, fname: str, macros: dict, loc: str, passes) -> list:
        """:optionsFile=file (relative to the Top Project): one option per
        indented line, or a linker directives file per unindented line."""
        if SENT in fname:
            self.warn(loc, f":optionsFile={fname.replace(SENT, '$')}: unresolved macro, file not "
                           "read (pass it with -m NAME=VALUE)")
            return []
        path = resolve_path(fname, self.top_dir)
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        except OSError:
            self.warn(loc, f":optionsFile={fname}: file not found ({path})")
            return []
        if path not in self.gpj_files:
            self.gpj_files.append(path)     # also a configure dependency
        rel = os.path.relpath(path).replace(os.sep, "/")
        out = []
        for n, line in enumerate(lines, 1):
            oloc = f"{rel}:{n}"
            s = strip_comment(line)
            if not s.strip() or line.lstrip().startswith("#"):
                continue
            body = s.strip()
            quals = []
            while True:
                m = re.match(r"\{([^}]*)\}\s*", body)
                if not m:
                    break
                quals.append(m.group(1).strip())
                body = body[m.end():]
            include, _, p2 = self.eval_quals(quals, macros, oloc)
            if not include or not body:
                continue
            if line[:1] in (" ", "\t"):
                out.extend(self.option_tokens(body, macros, macros, oloc, p2 or passes))
            else:
                ld = self.expand(tokenize(body)[0], macros, oloc)
                near = resolve_path(ld, posixpath.dirname(path))
                out.append((near if os.path.exists(near) else ld, oloc, p2 or passes))
        return out

    def define_config(self, parts: list, macros: dict, header_tokens: list, loc: str):
        """defineConfig(Descriptive short file.gpc): the first one (or --config)
        is used; its .gpc options and macros apply to the whole project."""
        if len(parts) < 2:
            self.warn(loc, "malformed defineConfig; ignored")
            return
        desc, short, gpc = parts[0], parts[1], (parts[2] if len(parts) > 2 else "")
        self.configs.append((desc, short))
        want = self.want_config
        if self.current_config is not None:
            return
        if want and want.lower() not in (desc.lower(), short.lower()):
            return
        self.current_config = short
        macros["__CURRCFG"] = short
        if not gpc:
            return
        gpath = resolve_path(self.expand(gpc, macros, loc), self.top_dir)
        if not os.path.isfile(gpath):
            self.warn(loc, f"build configuration file {gpc} not found ({gpath})")
            return
        if gpath not in self.gpj_files:
            self.gpj_files.append(gpath)
        cfg = self.parse(gpath, macros)      # its macros land in `macros`
        header_tokens.extend(cfg.header_tokens)
        for e in cfg.entries:
            self.warn(f"{os.path.relpath(gpath)}:{e.lineno}",
                      f"unexpected entry '{e.name}' in a build configuration file; ignored")

    def _cond(self, expr: str, macros: dict, loc: str) -> bool:
        try:
            return self.eval_if(expr, macros)
        except Unknown as e:
            self.warn(loc, f"cannot evaluate '#if {expr}' ({e}); treated as false "
                           f"(pass -m NAME=VALUE to decide it)")
            return False

    # ---- options
    def file_value(self, v: str, base: str) -> tuple[str, bool]:
        """An option value that names a file next to the .gpj becomes an
        absolute path (CMake compiles from another folder; the emitter writes
        it relative to the CMake file again). The flag says it is a data file,
        such as a .bin, which makes the option one for the link step."""
        if not v or SENT in v:
            return v, False
        p = v.replace("\\", "/")
        if not is_abs(p):
            if not ("/" in p or "." in p):
                return v, False                 # a plain word or number
            near = resolve_path(p, base)
            if not os.path.exists(near):
                return v, False
            p = near
        elif not os.path.exists(p):
            return v, False
        p = norm(p)
        data = os.path.isfile(p) and os.path.splitext(p)[1].lower() not in (
            C_EXT | CXX_EXT | ASM_EXT | HDR_EXT)
        return p, data

    def takes_spaced_value(self, opt: str, nxt) -> bool:
        """gbuild passes an option and its value as two words when the option
        is written '-opt value'. Any '-option' without '=' followed by a word
        that is not itself an option or a file gbuild handles is read that way."""
        if nxt is None or not opt.startswith("-") or "=" in opt or opt in TWO_TOKEN:
            return False
        if nxt.startswith(("-", ":")):
            return False
        ext = os.path.splitext(nxt)[1].lower()
        return ext not in LD_EXT | OBJ_EXT | ARCHIVE_EXT

    def parse_opts(self, toks: list, base: str, ctx: str) -> tuple[Opts, Directives]:
        o, d = Opts(), Directives()
        i = 0
        while i < len(toks):
            t, loc, passes = toks[i]
            arg = None
            data_file = False
            if t in TWO_TOKEN and i + 1 < len(toks):
                arg = toks[i + 1][0]; i += 1
            elif self.takes_spaced_value(t, toks[i + 1][0] if i + 1 < len(toks) else None):
                # '--diag_suppress 228', '-opt file.bin': the value is the next word
                arg = toks[i + 1][0]; i += 1
                self.spaced[t] = self.spaced.get(t, 0) + 1
            i += 1
            if arg is not None and t not in ("-o", "-D", "-U", "-I", "-L", "-l", "-T"):
                arg, data_file = self.file_value(arg, base)
            elif arg is None and t.startswith("-") and "=" in t and \
                    not t.startswith(NO_FILE_VALUE) and not t.startswith(DROPPED_PREFIX):
                key, _, val = t.partition("=")
                val, data_file = self.file_value(val, base)
                t = key + "=" + val

            if t.startswith(":"):
                key, _, val = t[1:].partition("=")
                k = key.lower()
                if k == "sourcedir":
                    d.source_dirs.append(resolve_path(val, base))
                elif k == "sourcedirnonrelative":
                    d.source_dirs.append(resolve_path(val, self.top_dir))
                elif k == "outputname":
                    d.output = val
                elif k == "bindir":           # final outputs, relative to the Top Project
                    d.output_dir = resolve_path(val, self.top_dir)
                elif k == "bindirrelative":   # final outputs, relative to this .gpj
                    d.output_dir = resolve_path(val, base)
                elif k == "select":
                    d.select += [x.strip().lstrip(".").lower() for x in val.split(",") if x.strip()]
                elif k == "reference":
                    d.reference = val
                elif k in ("preexec", "preexecshell", "postexec", "postexecshell",
                           "preexecsafe", "postexecsafe", "preexecshellsafe", "postexecshellsafe"):
                    d.commands.append((k, val))
                else:
                    self.dropped[":" + key] = self.dropped.get(":" + key, 0) + 1
                continue
            if t.startswith(DROPPED_PREFIX):
                self.dropped[t.split("=")[0]] = self.dropped.get(t.split("=")[0], 0) + 1
                continue
            if t == "-o":
                d.output = arg
                continue
            if t.startswith("-D"):
                o.defines.append(arg if t == "-D" else t[2:]); continue
            if t.startswith("-I"):
                v = arg if t == "-I" else t[2:]
                if v:
                    o.includes.append(resolve_path(v, base))
                continue
            if t.startswith("-U"):
                o.compile.append("-U" + (arg if t == "-U" else t[2:])); continue
            if t.startswith("-L"):
                o.link_dirs.append(resolve_path(arg if t == "-L" else t[2:], base)); continue
            if t.startswith("-l") and not t.startswith(("-lnk", "-list", "-language")):
                v = arg if t == "-l" else t[2:]
                if "/" in v or BACKSLASH in v or v.lower().endswith(tuple(ARCHIVE_EXT)):
                    o.link_inputs.append(resolve_path(v, base))   # -l"<path>" form
                else:
                    o.link_libs.append(v)
                continue
            if t == "-T":
                o.linker_files.append(resolve_path(arg, base)); continue
            if t.endswith(tuple(LD_EXT)) and not t.startswith("-"):
                o.linker_files.append(resolve_path(t, base)); continue

            if arg is not None and " " in arg and not arg.startswith('"'):
                arg = f'"{arg}"'
            opt = f"SHELL:{t} {arg}" if arg is not None else t
            if passes and "ALL" not in passes:    # {pass=COMPILE|LINK|...}
                if "LINK" in passes and "COMPILE" not in passes:
                    o.link.append(opt)
                elif "COMPILE" in passes and "LINK" not in passes:
                    o.compile.append(opt)
                elif "COMPILE" in passes:
                    o.compile.append(opt); o.link.append(opt)
                else:
                    key = "{pass=" + ",".join(sorted(passes)) + "}"
                    self.dropped[key] = self.dropped.get(key, 0) + 1
                continue
            if t in LINK_EXACT or t.startswith(LINK_PREFIX) or data_file:
                o.link.append(opt)
            elif t in BOTH_EXACT or t.startswith(BOTH_PREFIX):
                o.compile.append(opt); o.link.append(opt)
            elif t.startswith("-"):
                o.compile.append(opt)
            elif os.path.splitext(t)[1].lower() in OBJ_EXT | ARCHIVE_EXT:
                o.link_inputs.append(resolve_path(t, base))      # object/archive in options
            elif SENT not in t and os.path.isfile(resolve_path(t, base)):
                # the GHS driver passes a file it does not compile to the linker
                o.linker_files.append(resolve_path(t, base))
                self.note_once("bare:" + os.path.splitext(t)[1].lower(), loc,
                               f"file {t} in the options of {ctx} is passed to the link step, "
                               "as the GHS driver does (further files like it are not reported)")
            else:
                self.stray[t] = self.stray.get(t, 0) + 1
                if self.stray[t] == 1:
                    self.warn(loc, f"'{t}' in the options of {ctx} follows no option that "
                                   "takes a value; ignored (further uses are counted in the summary)")
        return o, d

    # ---- tree walk
    def entry_kind(self, name: str, declared: str | None, loc: str, macros: dict) -> str:
        """gpj (any project), auto, c, cxx, asm, header, ld, obj, raw, ignore or
        text (no default type: gbuild treats it as [Text] and does not build it)."""
        if declared:
            k = declared.strip().lower()
            kk = TYPE_MAP.get(k, "?")
            if kk in PROJECT_KINDS:
                return "auto" if kk == "auto" else "gpj"
            if kk not in ("?", None):
                return kk
            if kk == "?":
                if name.lower().endswith(".gpj"):
                    return "gpj"
                self.warn(loc, f"file type [{declared}] unknown; inferred from extension")
        ext = os.path.splitext(name)[1]
        if ext == ".C":
            return "c" if macros.get("GHS_IGNORE_CAPS_FOR_C_FILE_EXT") == "1" else "cxx"
        ext = ext.lower()
        if ext == ".gpj":
            return "gpj"
        if ext == ".auto":
            return "auto"
        if ext in C_EXT:
            return "c"
        if ext in CXX_EXT:
            return "cxx"
        if ext in ASM_EXT:
            return "asm"
        if ext in HDR_EXT:
            return "header"
        if ext in LD_EXT:
            return "ld"
        if ext in OBJ_EXT or ext in ARCHIVE_EXT:
            return "obj"
        if ext in NOBUILD_EXT:
            return "ignore"
        return "text"

    def unique_name(self, base: str) -> str:
        base = re.sub(r"[^A-Za-z0-9_.+-]", "_", base) or "target"
        name, n = base, 2
        while name.lower() in self._names:
            name = f"{base}_{n}"; n += 1
        self._names.add(name.lower())
        return name

    def run(self, top: str):
        top = norm(os.path.abspath(top))
        self.top_dir = posixpath.dirname(top)
        # gbuild defines GHS_TOOLS_DIR (and __TOOLS_DIR__) as its own install folder
        gb = shutil.which("gbuild")
        if gb:
            tools = norm(os.path.dirname(os.path.abspath(gb)))
            for name in ("GHS_TOOLS_DIR", "__TOOLS_DIR__"):
                self.detected.setdefault(name, (tools, "gbuild on PATH", tools))
        self.walk(top, None, Opts(), None, Directives(), None, dict(self.cli_macros),
                  is_root=True, loc=os.path.relpath(top).replace(os.sep, "/"))
        while self.pending_refs:
            dest, target, macros, loc = self.pending_refs.pop(0)
            done = self.targets.get(norm(dest))
            if done is not None:
                if target is not None and done.kind != "program" and done not in target.deps:
                    target.deps.append(done)
                continue
            self.walk(dest, None, Opts(), Opts() if target is not None else None, Directives(),
                      target, macros, loc=loc, no_common=True)
        self.os_dir = self.find_os_dir()

    def find_os_dir(self) -> tuple[str, str] | None:
        """The INTEGRITY folder for -os_dir, found when converting: GHS_OS_DIR
        from the toolchain file or the environment, else the last int* folder
        in GHS_OS_ROOT, next to the compiler's folder, or in C:/ghs (/usr/ghs)."""
        for val, src in ((self.toolchain.get("GHS_OS_DIR", (None,))[0], "toolchain GHS_OS_DIR"),
                         (os.environ.get("GHS_OS_DIR"), "environment GHS_OS_DIR")):
            if val and os.path.isdir(val):
                return norm(os.path.abspath(val)), src
        roots = []
        if self.toolchain.get("GHS_OS_ROOT"):
            roots.append((self.toolchain["GHS_OS_ROOT"][0], "GHS_OS_ROOT"))
        tools = (self.toolchain.get("GHS_TOOLS_DIR") or self.detected.get("GHS_TOOLS_DIR") or (None,))[0]
        if tools:
            roots.append((os.path.dirname(tools.rstrip("/\\")), "next to the compiler folder"))
        roots.append(("C:/ghs" if os.name == "nt" else "/usr/ghs", "default GHS folder"))
        for root, src in roots:
            try:
                names = sorted(n for n in os.listdir(root) if n.lower().startswith("int")
                               and os.path.isdir(os.path.join(root, n)))
            except OSError:
                continue
            if names:
                return norm(os.path.join(root, names[-1])), f"last int* folder in {norm(root)}, {src}"
        return None

    def walk(self, path, declared, full: Opts, below: Opts | None, ref_d: Directives,
             target: Target | None, macros: dict, is_root=False, loc="", no_common=False,
             src_dirs: tuple = ()):
        path = norm(path)
        if path in self._stack:
            self.warn(loc, f"recursive reference to {os.path.relpath(path)}; skipped")
            return
        if not os.path.isfile(path):
            self.warn(loc, f"referenced project {os.path.relpath(path)} not found; skipped")
            return
        if path not in self.gpj_files:
            self.gpj_files.append(path)
        self._stack.append(path)
        try:
            self._walk(path, declared, full, below, ref_d, target, macros, is_root, loc, no_common,
                       src_dirs)
        finally:
            self._stack.pop()

    def find_elsewhere(self, name: str, roots: list) -> list[str]:
        """Files called like `name` below the given folders (a few levels deep),
        only to make a 'not found' warning say where the file actually is."""
        if SENT in name:
            return []
        want = posixpath.basename(name.replace("\\", "/")).lower()
        hits = []
        for root in roots:
            if not root or SENT in root:
                continue
            idx = self._file_index.get(root)
            if idx is None:
                idx = {}
                seen = 0
                base_depth = root.rstrip("/").count("/")
                for dirpath, dirnames, filenames in os.walk(root):
                    dp = dirpath.replace(os.sep, "/")
                    if dp.count("/") - base_depth >= 4:
                        dirnames[:] = []
                    dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                    for f in filenames:
                        idx.setdefault(f.lower(), []).append(norm(posixpath.join(dp, f)))
                    seen += len(filenames)
                    if seen > 100000:
                        break
                self._file_index[root] = idx
            for h in idx.get(want, []):
                if h not in hits:
                    hits.append(h)
        return hits

    def load_toolchain(self, path: str):
        """Every set() in a CMake toolchain file becomes a gbuild macro. Also
        GHS_TOOLS_DIR from CMAKE_C_COMPILER and GHS_RTOS_BASE from GHS_OS_DIR
        (the variable CMake's own Green Hills support uses), unless set."""
        vals, notes = read_cmake_vars(path)
        src = f"toolchain {os.path.basename(path)}"
        for k, v in vals.items():
            self.toolchain[k] = (v, src, v)
        cc = vals.get("CMAKE_C_COMPILER") or vals.get("CMAKE_CXX_COMPILER")
        if cc:
            exe = cc if is_abs(cc.replace("\\", "/")) else shutil.which(cc)
            if exe:
                tools = norm(os.path.dirname(exe))
                lang = "C" if vals.get("CMAKE_C_COMPILER") else "CXX"
                for name in ("GHS_TOOLS_DIR", "__TOOLS_DIR__"):
                    self.toolchain.setdefault(
                        name, (tools, f"{src}, folder of CMAKE_{lang}_COMPILER",
                               f"@DIR:CMAKE_{lang}_COMPILER"))
        if "GHS_OS_DIR" in vals:
            self.toolchain.setdefault("GHS_RTOS_BASE", (vals["GHS_OS_DIR"], f"{src}, GHS_OS_DIR",
                                                        "${GHS_OS_DIR}"))
        for note in notes:
            if note == "control flow":
                self.warn(path, "the toolchain file has if()/foreach() blocks; every set() was "
                                "read in order, whatever the conditions")
            else:
                self.warn(path, f"{note} in the toolchain file is not followed; pass the "
                                "included file with another --toolchain")

    def default_select_exts(self) -> list[str]:
        """[Select One] without :select: the assembly file for this target, else C."""
        t = (self.primary_target or "").lower()
        if re.search(r"v8|v850|rh850", t):
            return ["800", "850", "c"]
        if "arm" in t:
            return ["arm", "c"]
        if "ppc" in t:
            return ["ppc", "c"]
        return ["c"]

    def list_children(self, path: str) -> list[str]:
        """Child entry names of a .gpj as written (no conditions evaluated)."""
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        except OSError:
            return []
        out = []
        for line in lines:
            if not line.strip() or line[:1] in " \t" or line.lstrip().startswith("#"):
                continue
            s = strip_comment(line).strip()
            s = re.sub(r"^(\{[^}]*\}\s*)+", "", s)
            if not s or s.startswith(("[", "-", ":")) or re.match(r"(macro|import)\s", s) \
                    or re.match(r"\w+\s*(=|\()", s):
                continue
            out.append(tokenize(s)[0])
        return out

    def resolve_reference(self, spec: str, loc: str) -> str | None:
        """:reference=root;child;...;target: a path through the project tree,
        from the Top Project, or from the Reference's parent when it starts
        with '..'."""
        items = [x.strip() for x in spec.split(";") if x.strip()]
        if not items:
            return None
        top = self._stack[0]
        if items[0] == "..":
            chain = list(self._stack)
        else:
            chain = [top]
            if posixpath.basename(items[0].replace("\\", "/")).lower() == posixpath.basename(top).lower():
                items = items[1:]
        for it in items:
            if it == "..":
                if len(chain) > 1:
                    chain.pop()
                continue
            cur = chain[-1]
            want = norm(it)
            hit = next((c for c in self.list_children(cur) if norm(c) == want), None)
            if hit is None:
                self.warn(loc, f":reference={spec}: '{it}' is not a child of "
                               f"{os.path.relpath(cur)}; reference skipped")
                return None
            chain.append(resolve_path(hit, posixpath.dirname(cur)))
        return chain[-1]

    def _walk(self, path, declared, full, below, ref_d, target, macros, is_root, loc, no_common,
              src_dirs=()):
        gpj = self.parse(path, macros)
        base = posixpath.dirname(path)
        rel = os.path.relpath(path).replace(os.sep, "/")
        own, own_d = self.parse_opts(gpj.header_tokens, base, rel)

        kind = None
        for t in (declared, gpj.header_type):
            if t:
                k = TYPE_MAP.get(t.strip().lower())
                if k in PROJECT_KINDS:
                    kind = k; break
                self.warn(loc, f"project type [{t}] not supported; treated as [Subproject]")
                kind = "group"; break
        kind = kind or "group"
        if declared and gpj.header_type and \
                TYPE_MAP.get(declared.strip().lower()) != TYPE_MAP.get(gpj.header_type.strip().lower()):
            self.warn(loc, f"listed as [{declared}] but {rel} declares [{gpj.header_type}]; "
                           f"using [{declared}] (gbuild requires them to match)")

        if kind == "reference":
            spec = own_d.reference or ref_d.reference
            if not spec:
                self.warn(loc, f"[Reference] {rel} has no :reference option; skipped")
                return
            dest = self.resolve_reference(spec, loc)
            if dest:
                # Walked after the main tree, so a project that is also listed in its
                # real place gets that place's macros and options; the reference only
                # links it. A subtree reached only through a reference inherits nothing.
                self.pending_refs.append((dest, target, dict(macros), loc))
            return
        if kind == "auto":
            self.warn(loc, f"[Auto Include] {rel} is not supported; list its files explicitly")
            return
        if kind == "integrity":
            self.warn(loc, "[INTEGRITY Application] is converted as a [Subproject]")
            kind = "group"
        if kind == "shared":
            self.warn(loc, "[Shared Object] converted to add_library(SHARED); check the GHS shared-library options")
        if kind == "relobj":
            self.warn(loc, "[Relocatable Object] converted to an OBJECT library: its objects are "
                           "linked directly, without gbuild's partial link")

        if is_root:
            self.root_opts = own
            full = own
            own = Opts()
        else:
            full = full.plus(own)

        if kind in TARGET_KINDS:
            if target is not None and target.kind == "program" and kind == "program":
                self.warn(loc, "[Program] nested inside a [Program]; converted as a separate executable")
            existing = self.targets.get(path)
            if existing:
                if not no_common and existing.opts.key() != full.key():
                    self.warn(loc, f"{rel} is referenced more than once with different inherited "
                                   f"options; the first set is used")
                if target is not None and existing.kind != "program" and existing not in target.deps:
                    target.deps.append(existing)
                return
            out = own_d.output or ref_d.output
            stem = posixpath.basename(out) if out else os.path.splitext(posixpath.basename(path))[0]
            name = stem
            if out and kind in LIB_KINDS:
                name = os.path.splitext(stem)[0]
                if name.startswith("lib") and len(name) > 3:
                    name = name[3:]
            elif out:
                name = os.path.splitext(stem)[0]
            directives = Directives(output=out, output_dir=own_d.output_dir or ref_d.output_dir,
                                    commands=ref_d.commands + own_d.commands)
            t = Target(self.unique_name(self.prefix + name), kind, path, full, directives,
                       output_file=out, no_common=no_common)
            self.targets[path] = t
            if target is not None and kind != "program":
                target.deps.append(t)   # a library inside a target is linked into it
            target, below = t, Opts()
        else:
            if own_d.output:
                self.warn(loc, f"-o on a non-target project is ignored")
            if own_d.commands:
                if target:
                    target.commands.extend(own_d.commands)
                else:
                    self.warn(loc, "pre/post-exec commands on a project outside any target are not converted")
            if below is not None:
                below = below.plus(own)
            if target is not None and (declared or gpj.header_type or "").strip().lower() == "project" \
                    and any(self.entry_kind(e.name, e.type, "", e.macros) in ("c", "cxx", "asm")
                            for e in gpj.entries):
                self.warn(loc, f"[Project] {rel} inside {target.name}: gbuild does not link a "
                               "[Project]'s own files into its parent; they are added to "
                               f"{target.name} as if it were a [Subproject]")

        chosen = None
        if kind == "select":
            prio = own_d.select or ref_d.select or self.default_select_exts()
            srcs = [e for e in gpj.entries
                    if self.entry_kind(e.name, e.type, "", e.macros) in ("c", "cxx", "asm")]
            for ext in prio:
                hit = [e for e in srcs if os.path.splitext(e.name)[1].lstrip(".").lower() == ext]
                if hit:
                    chosen = hit[0]
                    break
            if chosen is None and srcs:
                chosen = srcs[0]
                self.warn(loc, f"[Select One] {rel}: no file matches {','.join(prio)}; "
                               f"using {chosen.name} (set :select or pass the right primaryTarget)")

        # :sourceDir is a Builder option, so it is inherited: this file's own,
        # then the ones on its entry line, then those of the projects above it.
        search = []
        for d in own_d.source_dirs + ref_d.source_dirs + list(src_dirs):
            if d not in search:
                search.append(d)

        def find(name: str, eloc: str, optional: bool = False) -> str | None:
            """Next to the .gpj first, then each :sourceDir, like gbuild's search path.
            None for an {optional} entry that does not exist."""
            first = resolve_path(name, base)
            if first.startswith(SENT) or os.path.exists(first):
                return first
            for d in search:
                if SENT in d:
                    continue
                cand = resolve_path(name, d)
                if os.path.exists(cand):
                    return cand
            if optional:
                self.optional_missing.append(f"{eloc}: {name}")
                return None
            looked = [base] + [d for d in search if SENT not in d]
            msg = f"{name} not found (searched {', '.join(looked)})"
            blind = [show_macros(d) for d in search if SENT in d]
            if blind:
                msg += (f"; not searched because of unresolved macros: :sourceDir="
                        + ", :sourceDir=".join(blind) + " (pass them with -m NAME=VALUE)")
            elsewhere = self.find_elsewhere(name, [base, self.top_dir])
            if elsewhere:
                msg += "; a file of that name exists at " + ", ".join(elsewhere[:3])
            self.warn(eloc, msg)
            return first

        for e in gpj.entries:
            eloc = f"{rel}:{e.lineno}"
            ek = self.entry_kind(e.name, e.type, eloc, e.macros)
            if ek in ("ignore", "text"):
                continue
            if ek == "auto":
                self.warn(eloc, f"[Auto Include] {e.name} is not supported; list its files explicitly")
                continue
            if ek == "raw":
                self.warn(eloc, f"[Linker Raw File] {e.name} is not converted")
                continue
            if ek == "gpj":
                eo, ed = self.parse_opts(e.tokens, base, e.name)
                child = find(e.name, eloc, e.optional)
                if child is None:
                    continue
                if SENT in child:
                    self.warn(eloc, f"{show_macros(child)} skipped: its path uses an unresolved macro "
                                    "(pass it with -m NAME=VALUE)")
                    continue
                if not os.path.isfile(child):
                    continue            # find() already said so
                child_full = full.plus(eo)
                child_below = below.plus(eo) if below is not None else None
                self.walk(child, e.type, child_full, child_below, ed, target, e.macros, loc=eloc,
                          no_common=no_common, src_dirs=tuple(search))
                continue
            if kind == "select" and ek in ("c", "cxx", "asm") and e is not chosen:
                self.select_skipped += 1
                continue
            fpath = find(e.name, eloc, e.optional)
            if fpath is None:
                continue
            eo, ed = self.parse_opts(e.tokens, base, e.name)
            if ed.output:
                self.dropped["-o (object name)"] = self.dropped.get("-o (object name)", 0) + 1
            if ed.commands:
                self.warn(eloc, f"exec directives on file {e.name} are not converted")
            if ek in ("c", "cxx", "asm"):
                if target is None:
                    self.orphans.append(f"{eloc}: {e.name}")
                    continue
                per_file = (below or Opts()).plus(eo)
                if per_file.link or per_file.link_libs or per_file.link_dirs:
                    self.warn(eloc, f"link options on source file {e.name} are ignored")
                    per_file.link, per_file.link_libs, per_file.link_dirs = [], [], []
                target.sources.append(Source(fpath, ek, per_file))
            elif ek == "header":
                if target is not None:
                    target.headers.append(fpath)
            elif ek == "ld":
                if target is None or target.kind in LIB_KINDS:
                    self.warn(eloc, f"linker directives {e.name} outside a [Program]; ignored")
                else:
                    target.linker_files.append(fpath)
            elif ek == "obj":
                if target is None:
                    self.warn(eloc, f"object/archive {e.name} outside any target; ignored")
                else:
                    target.link_inputs.append(fpath)


# --------------------------------------------------------------------------
# CMake emission

class Emitter:
    def __init__(self, conv: Converter, out_file: str, ns: str, asm_lang: str,
                 public_includes: bool, absolute: bool, configure_depends: bool,
                 standalone: bool, project_name: str):
        self.c = conv
        self.outdir = norm(os.path.dirname(os.path.abspath(out_file)))
        PATH_CTX["top"] = None if absolute else conv.top_dir
        self.out_file = norm(os.path.abspath(out_file))
        self.ns = ns
        self.asm_lang = asm_lang
        self.vis_inc = "PUBLIC" if public_includes else "PRIVATE"
        self.absolute = absolute
        self.configure_depends = configure_depends
        self.standalone = standalone
        self.project_name = project_name
        self.common = f"{ns}_common"
        self.lines: list[str] = []
        # paths outside the project tree that came from the toolchain/env/PATH
        VAR_PATHS.clear()
        flags = re.I if os.name == "nt" else 0
        top = conv.top_dir.lower() if flags else conv.top_dir
        pairs = []
        for name, (value, _, _) in conv.used_ext.items():
            v = norm(value.replace("\\", "/"))
            vv = v.lower() if flags else v
            if is_abs(v) and len(v) > 3 and not (vv == top or vv.startswith(top + "/")):
                pairs.append((v, name))
        for v, name in sorted(pairs, key=lambda x: -len(x[0])):
            VAR_PATHS.append((re.compile(re.escape(v) + r"(?=[/\\\s\"';=,]|$)", flags), name))

    def p(self, path: str) -> str:
        if path.startswith(SENT) or self.absolute:
            return cm_str(path)
        if not self.in_project(path) and to_vars(path) != path:
            return cm_str(path)          # ${NAME}/... from the toolchain file
        try:
            rel = os.path.relpath(path, self.outdir).replace("\\", "/")
        except ValueError:  # different drive
            return cm_str(path)
        if rel == ".":
            return '"${CMAKE_CURRENT_LIST_DIR}"'
        return '"${CMAKE_CURRENT_LIST_DIR}/' + cm_escape(rel) + '"'

    def w(self, s: str = ""):
        self.lines.append(s)

    def block(self, cmd: str, head: str, items: list[str]):
        items = list(dict.fromkeys(items))  # dedupe, keep order
        if not items:
            return
        if len(items) == 1 and len(items[0]) < 60:
            self.w(f"{cmd}({head} {items[0]})")
            return
        self.w(f"{cmd}({head}")
        for it in items:
            self.w(f"    {it}")
        self.w(")")

    def opts(self, tname: str, o: Opts, vis: str, kind: str):
        q = cm_str
        self.block("target_compile_definitions", f"{tname} {vis}", [q(x) for x in o.defines])
        self.block("target_include_directories", f"{tname} {self.vis_inc if vis == 'PRIVATE' else vis}",
                   [self.p(x) for x in o.includes])
        self.block("target_compile_options", f"{tname} {vis}", [cm_opt(x) for x in o.compile])
        if kind in ("program", "shared", "interface"):
            self.block("target_link_options", f"{tname} {vis}", [cm_opt(x) for x in o.link])
            self.block("target_link_directories", f"{tname} {vis}", [self.p(x) for x in o.link_dirs])
        elif o.link or o.link_dirs:
            self.w(f"# NOTE: link-only options on a static library have no effect in CMake: "
                   + re.sub(SENT + r"(\w+)" + SENT, r"${\1}",
                            to_listdir(to_vars(" ".join(o.link + o.link_dirs).replace("SHELL:", "")))
                            .replace(LISTDIR, "${CMAKE_CURRENT_LIST_DIR}")))

    GENERATED = "# Generated by gpj2cmake"

    @property
    def outdir(self) -> str:
        return self._outdir

    @outdir.setter
    def outdir(self, d: str):
        self._outdir = d
        PATH_CTX["outdir"] = d      # in-project paths in option strings follow it

    def in_project(self, path: str) -> bool:
        top = self.c.top_dir
        a, b = (path.lower(), top.lower()) if os.name == "nt" else (path, top)
        return a == b or a.startswith(b + "/")

    def rel(self, path: str) -> str:
        try:
            return os.path.relpath(path, self.outdir).replace("\\", "/")
        except ValueError:
            return path

    def preamble(self, top: str):
        """Everything that must exist once, before any target: languages,
        macro variables, and the <ns>_common INTERFACE target."""
        c = self.c
        if c.settings:
            self.w("# gbuild settings with no CMake equivalent (not translated):")
            for k, v in c.settings.items():
                self.w(f"#   {k}={cm_escape(v)}")
            self.w()
        if c.primary_target:
            self.w(f"# primaryTarget={c.primary_target}  -> make sure your CMake toolchain file "
                   "selects the same compiler/CPU/BSP.")
            self.w()
        if self.standalone:
            self.w("cmake_minimum_required(VERSION 3.16)")
            self.w(f"project({self.project_name} LANGUAGES {' '.join(self.languages())})")
        else:
            self.w("if(CMAKE_VERSION VERSION_LESS 3.16)")
            self.w('  message(FATAL_ERROR "gpj2cmake output needs CMake >= 3.16")')
            self.w("endif()")
            for lang in self.languages():
                self.w(f"enable_language({lang})")
        self.w()

        # GHS_TOOLS_DIR: gbuild's own folder. Always looked up when CMake runs,
        # whether or not it was known when converting.
        tools = [n for n in TOOLS_MACROS if n in c.used_ext or n in c.unresolved]
        if tools:
            self.w("# gbuild defines GHS_TOOLS_DIR as its own folder. Unless your toolchain file")
            self.w("# or -D sets it: the environment variable, else the folder of gbuild next to")
            self.w("# the compiler or on PATH, else the folder found when converting.")
            for name in tools:
                self.w(f"if(NOT DEFINED {name} AND DEFINED ENV{{{name}}})")
                self.w(f'  file(TO_CMAKE_PATH "$ENV{{{name}}}" {name})')
                self.w("endif()")
                self.w(f"if(NOT DEFINED {name})")
                self.w('  get_filename_component(_gpj2cmake_cc_dir "${CMAKE_C_COMPILER}" DIRECTORY)')
                self.w('  find_program(GPJ2CMAKE_GBUILD NAMES gbuild HINTS "${_gpj2cmake_cc_dir}")')
                self.w("  if(GPJ2CMAKE_GBUILD)")
                self.w(f'    get_filename_component({name} "${{GPJ2CMAKE_GBUILD}}" DIRECTORY)')
                if name in c.used_ext:
                    v = c.used_ext[name][0].replace("\\", "/").replace('"', '\\"')
                    self.w("  else()")
                    self.w(f'    set({name} "{v}")')
                self.w("  endif()")
                self.w("endif()")
                self.w(f'if("${{{name}}}" STREQUAL "")')
                self.w(f'  message(WARNING "gbuild macro {name} is empty: put gbuild on PATH or set -D{name}=...")')
                self.w("endif()")
            self.w()

        others = {k: v for k, v in c.used_ext.items() if k not in TOOLS_MACROS}
        if others:
            self.w("# gbuild macros taken from outside the .gpj files when converting. Paths")
            self.w("# under them are written as ${NAME}; set them in your toolchain file or with -D.")
            for name, (value, src, default) in others.items():
                self.w(f"if(NOT DEFINED {name})")
                if default.startswith("@DIR:"):
                    var = default[5:]
                    self.w(f'  get_filename_component({name} "${{{var}}}" DIRECTORY)')
                else:
                    dv = default if default.startswith("$") else default.replace("\\", "/").replace('"', '\\"')
                    self.w(f'  set({name} "{dv}" CACHE STRING "gbuild macro ${name} ({src})")')
                self.w("endif()")
            self.w()

        unresolved = {k: v for k, v in c.unresolved.items() if k not in TOOLS_MACROS}
        if unresolved:
            self.w("# gbuild macros that were not defined in the .gpj files or with -m.")
            self.w("# They default to the environment variable of the same name.")
            for name, loc in unresolved.items():
                self.w(f"if(NOT DEFINED {name})")
                self.w(f'  set({name} "$ENV{{{name}}}" CACHE STRING "gbuild macro ${name} (first used at {cm_escape(loc)})")')
                self.w("endif()")
                self.w(f'if("${{{name}}}" STREQUAL "")')
                self.w(f'  message(WARNING "gbuild macro {name} is empty; set -D{name}=...")')
                self.w("endif()")
            self.w()

        if self.configure_depends:
            self.w("# Re-run CMake when any .gpj changes (regenerate the CMake files then).")
            self.block("set_property", "DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS",
                       [self.p(f) for f in c.gpj_files])
            self.w()

        self.w("# Options with a separate value ('-os_dir <dir>') must stay together. Most")
        self.w("# generators do that with SHELL:; the Green Hills MULTI generator writes one")
        self.w("# option per .gpj line, so there the option and its value go on one line.")
        self.w('if(CMAKE_GENERATOR MATCHES "^Green Hills")')
        self.w('  set(GPJ2CMAKE_SHELL "")')
        self.w('  set(GPJ2CMAKE_SEP " ")')
        self.w('  set(GPJ2CMAKE_Q "\\"")')
        self.w("else()")
        self.w('  set(GPJ2CMAKE_SHELL "SHELL:")')
        self.w('  set(GPJ2CMAKE_SEP ";")')
        self.w('  set(GPJ2CMAKE_Q "")')
        self.w("endif()")
        self.w()
        self.w("# gbuild passes the options a project inherits first and its own after them, so")
        self.w("# its own win ('-c99' in a library over '-ansi' at the top). CMake would put a")
        self.w("# linked INTERFACE target's options last, so each target takes the top-level")
        self.w("# options first here; CMake then drops the copies that linking adds.")
        self.w("function(gpj2cmake_inherit target common)")
        self.w("  foreach(_p COMPILE_OPTIONS COMPILE_DEFINITIONS INCLUDE_DIRECTORIES)")
        self.w('    set_property(TARGET ${target} APPEND PROPERTY ${_p} "$<TARGET_PROPERTY:${common},INTERFACE_${_p}>")')
        self.w("  endforeach()")
        self.w("endfunction()")
        self.w()

        common = self.common
        self.w(f"# Options from the top-level project ({top})")
        self.w(f"add_library({common} INTERFACE)")
        self.opts(common, c.root_opts, "INTERFACE", "interface")
        self.block("target_link_libraries", f"{common} INTERFACE", self.link_items(c.root_opts, []))
        self.block("target_link_options", f"{common} INTERFACE",
                   [self.p(x) for x in c.root_opts.linker_files])
        self.w()
        self.os_dir_block()

    def tree_os_dir(self) -> str | None:
        """The -os_dir value of the top-level project, if it has one."""
        for x in self.c.root_opts.compile:
            if x.startswith("SHELL:-os_dir "):
                return x[len("SHELL:-os_dir "):].strip().strip('"')
            if x.startswith("-os_dir="):
                return x[len("-os_dir="):].strip('"')
        return None

    def os_dir_block(self):
        """INTEGRITY compilers need '-os_dir <INTEGRITY folder>' on every compile
        and link. CMake's Green Hills MULTI generator writes it into its top
        project from GHS_OS_DIR, but CMake looks only for folders named like
        int1144: for C:/ghs/int178 it writes -os_dir "GHS_OS_DIR-NOT-SPECIFIED"."""
        tree = self.tree_os_dir()
        found = self.c.os_dir
        int_cc = 'CMAKE_C_COMPILER MATCHES "int[^/]*$" OR CMAKE_CXX_COMPILER MATCHES "int[^/]*$"'
        placeholder = 'GHS_OS_DIR STREQUAL "GHS_OS_DIR-NOT-SPECIFIED"'
        self.w("# INTEGRITY folder for -os_dir. CMake looks only for folders named like")
        self.w("# int1144 (not int178); set GHS_OS_DIR in your toolchain file to choose it.")
        self.w("if(NOT GPJ2CMAKE_OS_DIR)")
        self.w('  if(GHS_OS_DIR AND IS_DIRECTORY "${GHS_OS_DIR}")')
        self.w('    set(GPJ2CMAKE_OS_DIR "${GHS_OS_DIR}")')
        if tree:
            self.w("  else()")
            self.w(f'    set(GPJ2CMAKE_OS_DIR "{cm_escape(tree)}")   # -os_dir in the .gpj files')
        else:
            self.w('  elseif(DEFINED ENV{GHS_OS_DIR} AND IS_DIRECTORY "$ENV{GHS_OS_DIR}")')
            self.w('    file(TO_CMAKE_PATH "$ENV{GHS_OS_DIR}" GPJ2CMAKE_OS_DIR)')
            self.w(f"  elseif({placeholder} OR {int_cc})")
            self.w("    # the last int* folder in GHS_OS_ROOT, next to the compiler's folder, or in C:/ghs")
            self.w('    get_filename_component(_gpj2cmake_cc_dir "${CMAKE_C_COMPILER}" DIRECTORY)')
            self.w('    get_filename_component(_gpj2cmake_cc_up "${_gpj2cmake_cc_dir}" DIRECTORY)')
            self.w('    foreach(_gpj2cmake_root "${GHS_OS_ROOT}" "${_gpj2cmake_cc_up}" "C:/ghs" "/usr/ghs")')
            self.w('      if(NOT GPJ2CMAKE_OS_DIR AND IS_DIRECTORY "${_gpj2cmake_root}")')
            self.w('        file(GLOB _gpj2cmake_int LIST_DIRECTORIES true "${_gpj2cmake_root}/int*" "${_gpj2cmake_root}/INT*")')
            self.w("        list(SORT _gpj2cmake_int)")
            self.w("        foreach(_d IN LISTS _gpj2cmake_int)")
            self.w('          if(IS_DIRECTORY "${_d}")')
            self.w('            set(GPJ2CMAKE_OS_DIR "${_d}")   # the last one in name order')
            self.w("          endif()")
            self.w("        endforeach()")
            self.w("      endif()")
            self.w("    endforeach()")
            if found and not found[1].endswith("GHS_OS_DIR"):   # those are read above
                v = found[0].replace('"', '\\"')
                self.w("    if(NOT GPJ2CMAKE_OS_DIR)")
                self.w(f'      set(GPJ2CMAKE_OS_DIR "{v}")   # found when converting: {found[1]}')
                self.w("    endif()")
        self.w("  endif()")
        self.w("endif()")
        self.w("if(GPJ2CMAKE_OS_DIR)")
        self.w('  message(STATUS "gpj2cmake: INTEGRITY folder (-os_dir): ${GPJ2CMAKE_OS_DIR}")')
        self.w("endif()")
        self.w('if(CMAKE_GENERATOR MATCHES "^Green Hills" AND NOT (GHS_OS_DIR AND IS_DIRECTORY "${GHS_OS_DIR}")')
        self.w('   AND NOT GHS_OS_DIR STREQUAL "IGNORE")')
        self.w("  # The generator writes -os_dir from GHS_OS_DIR into the top project, which")
        self.w("  # every target inherits; replace CMake's placeholder with the folder found.")
        self.w("  if(GPJ2CMAKE_OS_DIR)")
        self.w('    message(STATUS "gpj2cmake: GHS_OS_DIR was \'${GHS_OS_DIR}\'; set to ${GPJ2CMAKE_OS_DIR}")')
        self.w('    set(GHS_OS_DIR "${GPJ2CMAKE_OS_DIR}" CACHE PATH "GHS platform OS directory" FORCE)')
        self.w("  else()")
        self.w('    message(FATAL_ERROR "gpj2cmake: GHS_OS_DIR is \'${GHS_OS_DIR}\' and no INTEGRITY folder "')
        self.w('      "was found, so gbuild would report \\"Required option(s) missing: -os_dir\\". "')
        self.w('      "Add set(GHS_OS_DIR \\"C:/ghs/int178\\") (your INTEGRITY folder) to your toolchain "')
        self.w('      "file, or pass -DGHS_OS_DIR=..., and configure a new build folder.")')
        self.w("  endif()")
        self.w("endif()")
        if not tree:
            self.w(f'if(NOT CMAKE_GENERATOR MATCHES "^Green Hills" AND ({int_cc}))')
            self.w("  if(GPJ2CMAKE_OS_DIR)")
            for cmd in ("target_compile_options", "target_link_options"):
                self.w(f'    {cmd}({self.common} INTERFACE "SHELL:-os_dir \\"${{GPJ2CMAKE_OS_DIR}}\\"")')
            self.w("  else()")
            self.w('    message(WARNING "gpj2cmake: no INTEGRITY folder found for -os_dir; set GHS_OS_DIR")')
            self.w("  endif()")
            self.w("endif()")
        self.w()

    def per_file_block(self, per_file: dict):
        """set_source_files_properties is directory-scoped, so this must go in
        the same CMakeLists.txt as the targets that compile these files."""
        if not per_file:
            return
        self.w("# ------------------------------------------------------------------")
        self.w("# Per-file options (from subprojects and file-level options in the .gpj files)")
        for path, (o, owner) in per_file.items():
            props = []
            if o.defines:
                props.append(f"COMPILE_DEFINITIONS {cm_list(o.defines)}")
            if o.compile:
                props.append(f"COMPILE_OPTIONS {cm_opt_list(o.compile)}")
            if o.includes:
                incs = ";".join(self.p(x)[1:-1] for x in dict.fromkeys(o.includes))
                props.append(f'INCLUDE_DIRECTORIES "{incs}"')
            if props:
                self.w(f"set_source_files_properties({self.p(path)} PROPERTIES")
                for pr in props:
                    self.w(f"    {pr}")
                self.w(")")
        self.w()

    def orphans_block(self):
        if self.c.orphans:
            self.w("# Sources that are not inside any [Library] or [Program] (not built):")
            for o in self.c.orphans:
                self.w(f"#   {cm_escape(o)}")

    def text(self) -> str:
        out = "\n".join(self.lines).rstrip() + "\n"
        self.lines = []
        return out

    def emit(self) -> str:
        """Single file: preamble + every target."""
        c = self.c
        top = self.rel(c.gpj_files[0]) if c.gpj_files else "?"
        self.w(f"{self.GENERATED} {__version__} from {top}")
        self.w("# gbuild semantics: options are PRIVATE; top-level project options live in "
               f"{self.common}.")
        self.preamble(top)
        files: dict[str, str] = {}
        self.emit_group(list(c.targets.values()), files)
        self.orphans_block()
        files[self.out_file] = self.text()
        return files

    @staticmethod
    def scopes(targets: list) -> list[list]:
        """Groups of targets in which every source file compiled by more than one
        target has the same per-file options. set_source_files_properties holds
        one set per file per CMake directory, so each group gets a directory."""
        groups: list[tuple[list, dict]] = []
        for t in targets:
            fmap: dict = {}
            for src in t.sources:
                fmap.setdefault(src.path, src.opts.key())
            for ts, seen in groups:
                if all(seen.get(path, k) == k for path, k in fmap.items()):
                    ts.append(t)
                    seen.update(fmap)
                    break
            else:
                groups.append(([t], dict(fmap)))
        return [ts for ts, _ in groups]

    def emit_group(self, targets: list, files: dict):
        """The targets of one CMakeLists.txt (at self.outdir). A target that
        compiles a file another one compiles too, but with other per-file
        options, goes to its own folder _gpj_scope/<target>/ (add_subdirectory)."""
        groups = self.scopes(targets)
        per_file: dict[str, tuple] = {}
        for t in groups[0] if groups else []:
            self.target(t, self.common, per_file)
        self.per_file_block(per_file)
        if len(groups) < 2:
            return
        here, saved = self.outdir, self.lines
        subs = []
        for ts in groups[1:]:
            name = re.sub(r"[^A-Za-z0-9_.-]", "_", ts[0].name)
            dest = posixpath.join(here, SCOPE_DIR, name)
            self.lines = []
            self.outdir = dest
            self.w(f"{self.GENERATED} {__version__} from "
                   + ", ".join(sorted({self.rel(t.gpj) for t in ts})))
            self.w("# These targets compile some of the same files as targets elsewhere, with")
            self.w("# other per-file options; per-file options belong to a CMake directory.")
            self.w()
            per_file = {}
            for t in ts:
                self.target(t, self.common, per_file)
            self.per_file_block(per_file)
            files[posixpath.join(dest, "CMakeLists.txt")] = self.text()
            subs.append(name)
        self.outdir, self.lines = here, saved
        self.w("# Targets that compile some of the same files with other per-file options")
        self.w("# (as gbuild does); CMake keeps per-file options per directory.")
        for name in subs:
            self.w(f'add_subdirectory("{SCOPE_DIR}/{name}")')
        self.w()

    def emit_split(self) -> dict[str, str]:
        """One CMakeLists.txt in the folder of each Library/Program .gpj (targets
        whose .gpj files share a folder share the file), plus the top-level file
        at --output with the preamble and the add_subdirectory() calls."""
        c = self.c
        top_dir = self.outdir
        top_file = self.out_file
        groups: dict[str, list] = {}
        for t in c.targets.values():
            groups.setdefault(posixpath.dirname(t.gpj), []).append(t)

        files: dict[str, str] = {}
        top_gpj = c.gpj_files[0] if c.gpj_files else "?"

        # Folders first, so the top-level file can list them.
        subdirs: list[tuple[str, str | None]] = []   # (source dir expr, binary dir or None)
        used_bins: set[str] = set()
        used_ext: set[str] = set()
        for d, targets in groups.items():
            if d == top_dir:
                continue
            # Never write into folders outside the project (an RTOS or BSP
            # install such as C:/ghs/int178): those targets get a folder
            # under the top-level output instead.
            dest = d
            if not self.in_project(d):
                base = re.sub(r"[^A-Za-z0-9_.-]", "_", posixpath.basename(d)) or "dir"
                name, n = base, 2
                while name.lower() in used_ext:
                    name = f"{base}_{n}"; n += 1
                used_ext.add(name.lower())
                dest = posixpath.join(top_dir, EXTERNAL_DIR, name)
            self.outdir = dest
            self.w(f"{self.GENERATED} {__version__} from "
                   + ", ".join(sorted({self.rel(t.gpj) for t in targets})))
            self.w(f"# Added by {self.rel(top_file)}, which defines {self.common} and the "
                   "gbuild macro variables.")
            if dest != d:
                self.w(f"# These .gpj files are outside the project ({show_macros(to_vars(d))}),")
                self.w("# so this file is kept with the generated ones instead of next to them.")
            self.w()
            self.emit_group(targets, files)
            files[posixpath.join(dest, "CMakeLists.txt")] = self.text()

            self.outdir = top_dir
            d = dest
            r = self.rel(d)
            if r.startswith("../") or is_abs(r):
                # Outside the top-level folder: CMake needs an explicit binary dir.
                base = re.sub(r"[^A-Za-z0-9_.-]", "_", posixpath.basename(d)) or "dir"
                b, n = f"_gpj/{base}", 2
                while b in used_bins:
                    b = f"_gpj/{base}_{n}"; n += 1
                used_bins.add(b)
                subdirs.append((self.p(d), b))
            else:
                subdirs.append((cm_str(r), None))

        self.outdir = top_dir
        self.w(f"{self.GENERATED} {__version__} from {self.rel(top_gpj)} (--split)")
        self.w("# gbuild semantics: options are PRIVATE; top-level project options live in "
               f"{self.common}.")
        self.preamble(self.rel(top_gpj))
        if subdirs:
            self.w("# One CMakeLists.txt per folder holding a [Library] or [Program] .gpj")
            for src, b in subdirs:
                self.w(f"add_subdirectory({src}{' ' + b if b else ''})")
            self.w()
        self.emit_group(groups.get(top_dir, []), files)
        self.orphans_block()
        files[top_file] = self.text()
        return files

    def link_items(self, o: Opts, extra_inputs: list) -> list[str]:
        """-lNAME that names a converted library becomes that target; everything
        else stays a plain library name or a file path."""
        by_out = {}
        for other in self.c.targets.values():
            if other.kind == "program":
                continue
            by_out.setdefault(other.name, other.name)
            if other.output_file:
                stem = os.path.splitext(posixpath.basename(other.output_file))[0]
                by_out[stem[3:] if stem.startswith("lib") else stem] = other.name
        items = [by_out.get(l, cm_str(l)) for l in o.link_libs]
        for path in o.link_inputs + extra_inputs:
            # a -l"<path>" to an archive that we now build ourselves -> the target
            hit = next((tt.name for tt in self.c.targets.values()
                        if tt.kind != "program" and tt.output_file
                        and posixpath.basename(tt.output_file) == posixpath.basename(path)), None)
            items.append(hit or self.p(path))
        return items

    def languages(self) -> list[str]:
        langs = set()
        for t in self.c.targets.values():
            for s in t.sources:
                if s.lang == "cxx":
                    langs.add("CXX")
                elif s.lang == "asm":
                    langs.add(self.asm_lang)
                else:
                    langs.add("C")
        order = ["C", "CXX", "ASM"]
        return [l for l in order if l in langs] or ["C"]

    def target(self, t: Target, common: str, per_file: dict):
        c = self.c
        self.w("# ------------------------------------------------------------------")
        label = {"library": "Library", "program": "Program", "shared": "Shared Object",
                 "singleton": "Singleton Library", "relobj": "Relocatable Object"}[t.kind]
        self.w(f"# [{label}] {t.name}  <-  {self.rel(t.gpj)}")
        if t.kind == "program":
            self.w(f"add_executable({t.name})")
        else:
            ltype = "SHARED" if t.kind == "shared" else "OBJECT" if t.kind in OBJECT_KINDS else "STATIC"
            if t.kind == "singleton":
                self.w("# Singleton Library: forced into the executable, so an OBJECT library")
            self.w(f"add_library({t.name} {ltype})")
            self.w(f"add_library({self.ns}::{t.name} ALIAS {t.name})")

        srcs = [self.p(s.path) for s in t.sources] + [self.p(h) for h in t.headers]
        self.block("target_sources", f"{t.name} PRIVATE", srcs)
        if not t.sources:
            self.w(f"# WARNING: {t.name} has no source files")
        asm = list(dict.fromkeys(self.p(s.path) for s in t.sources if s.lang == "asm"))
        if asm:
            if self.asm_lang == "C":
                self.w("# The GHS driver picks the assembler from the file extension, so assembly")
                self.w("# goes through the C compiler driver (use --asm-language ASM to change).")
            self.w("# The Green Hills MULTI generator writes the language as the gbuild file type")
            self.w("# ('x.ppc [C]' would compile it as C); without one, gbuild goes by the extension.")
            self.w('if(NOT CMAKE_GENERATOR MATCHES "^Green Hills")')
            self.w("  set_source_files_properties(")
            for a in asm:
                self.w(f"      {a}")
            self.w(f"      PROPERTIES LANGUAGE {self.asm_lang})")
            self.w("endif()")

        props = []
        if t.output_file and t.kind not in OBJECT_KINDS:
            stem, ext = os.path.splitext(posixpath.basename(t.output_file))
            props += ['PREFIX ""', f"OUTPUT_NAME {cm_str(stem)}", f"SUFFIX {cm_str(ext)}"]
        if t.directives.output_dir and t.kind not in OBJECT_KINDS:
            d = self.p(t.directives.output_dir)
            prop = "RUNTIME_OUTPUT_DIRECTORY" if t.kind == "program" else "ARCHIVE_OUTPUT_DIRECTORY"
            props.append(f"{prop} {d}")
        if props:
            self.w(f"set_target_properties({t.name} PROPERTIES {' '.join(props)})")

        if t.no_common:
            self.w(f"# From a [Reference]: inherits no project options, so not linked to {common}")
        else:
            self.w(f"target_link_libraries({t.name} PRIVATE {common})")
            self.w(f"gpj2cmake_inherit({t.name} {common})")
        # target-level options = everything inherited minus the root project's
        o = Opts(*(getattr(t.opts, f)[len(getattr(c.root_opts, f)):]
                   if getattr(t.opts, f)[:len(getattr(c.root_opts, f))] == getattr(c.root_opts, f)
                   else getattr(t.opts, f)
                   for f in Opts.__dataclass_fields__))
        self.opts(t.name, o, "PRIVATE", t.kind)

        # A static library never links, so -l/-L it inherits (e.g. from a Program
        # that contains it) mean nothing in gbuild; only its child libraries and
        # archives listed as entries are passed on.
        libs = [d.name for d in t.deps] + self.link_items(o if t.kind in ("program", "shared") else Opts(),
                                                          t.link_inputs)
        if t.kind in ("program", "shared"):
            self.block("target_link_libraries", f"{t.name} PRIVATE", libs)
            lds = t.linker_files + o.linker_files
            if lds:
                self.w("# Linker directives and other link inputs: the GHS driver takes them as plain files.")
                self.block("target_link_options", f"{t.name} PRIVATE", [self.p(x) for x in lds])
                self.block("set_property", f"TARGET {t.name} APPEND PROPERTY LINK_DEPENDS",
                           [self.p(x) for x in lds])
        elif libs:
            # a static library cannot link, so its libraries are passed on to whoever links it
            self.block("target_link_libraries", f"{t.name} PUBLIC", libs)

        cmds = t.directives.commands + t.commands
        for kind, text in cmds:
            when = "PRE_BUILD" if kind.startswith("pre") else "POST_BUILD"
            self.w(f"# TODO gbuild :{kind} - translate by hand if still needed:")
            self.w(f"# add_custom_command(TARGET {t.name} {when} COMMAND {cm_escape(text)})")

        for s in t.sources:
            prev = per_file.get(s.path)
            if prev and prev[0].key() != s.opts.key():
                # other targets with other options are in another folder (emit_group)
                c.warn(os.path.relpath(t.gpj), f"{os.path.relpath(s.path)} is listed more than once "
                                               f"in {t.name} with different per-file options; "
                                               "using the first")
                continue
            per_file.setdefault(s.path, (s.opts, t.name))
        self.w()


# --------------------------------------------------------------------------

def write_files(files: dict, split: bool, err) -> bool:
    """Write all files or none: each goes to a temporary file first, and the
    real files are only replaced once every temporary file was written."""
    def rel(p):
        try:
            r = os.path.relpath(p)
        except ValueError:  # other drive
            return os.path.normpath(p)
        return os.path.normpath(p) if r.startswith("..") else r

    read_only = [p for p in files if os.path.isfile(p) and not os.access(p, os.W_OK)]
    if read_only:
        print("error: these files are read-only (under source control? check them out, e.g. "
              "'p4 edit', or clear the read-only flag):", file=err)
        for p in read_only:
            print(f"  {rel(p)}", file=err)
        return False

    temps: dict[str, str] = {}
    try:
        for path, text in files.items():
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".gpj2cmake-tmp"
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
            temps[path] = tmp
    except OSError as e:
        for tmp in temps.values():
            try:
                os.remove(tmp)
            except OSError:
                pass
        where = e.filename if getattr(e, "filename", None) else "?"
        if where.endswith(".gpj2cmake-tmp"):
            where = where[:-len(".gpj2cmake-tmp")]
        print(f"error: cannot write {rel(where)}: {e.strerror}", file=err)
        print("  Choose a folder you can write to with -o, e.g. "
              "-o %USERPROFILE%\\ghs-cmake\\CMakeLists.txt (no admin rights needed there).",
              file=err)
        if split:
            print("  --split also writes a CMakeLists.txt next to each [Library]/[Program] .gpj, "
                  "so those folders must be writable too; without --split only -o is written.",
                  file=err)
        print("  Nothing was written.", file=err)
        return False

    done = []
    for path, tmp in temps.items():
        try:
            os.replace(tmp, path)
            done.append(path)
        except OSError as e:
            print(f"error: cannot replace {rel(path)}: {e.strerror} (is it open in another "
                  "program?)", file=err)
            for t in temps.values():
                if os.path.exists(t):
                    os.remove(t)
            if done:
                print("  already written: " + ", ".join(rel(p) for p in done), file=err)
            return False
    return True


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Convert a Green Hills gbuild .gpj project tree to CMake targets.")
    ap.add_argument("gpj", help="top-level project file, usually default.gpj")
    ap.add_argument("-o", "--output", default="CMakeLists.txt",
                    help="file to write, or a folder to write CMakeLists.txt into "
                         "(default: CMakeLists.txt in the current directory)")
    ap.add_argument("-m", "--macro", action="append", default=[], metavar="NAME=VALUE",
                    help="define a gbuild macro (for $NAME and #if); repeatable")
    ap.add_argument("--toolchain", action="append", default=[], metavar="FILE",
                    help="CMake toolchain file whose set() variables define gbuild macros "
                         "(repeatable; default: $CMAKE_TOOLCHAIN_FILE if set)")
    ap.add_argument("--config", metavar="NAME",
                    help="build configuration to use, by defineConfig descriptive or short name "
                         "(default: the first one, like gbuild)")
    ap.add_argument("--namespace", default="ghs",
                    help="ALIAS namespace and name of the common options target (default: ghs)")
    ap.add_argument("--prefix", default="", help="prefix for every generated target name")
    ap.add_argument("--asm-language", choices=["C", "ASM"], default="C",
                    help="CMake language for assembly files (default C: the GHS driver dispatches "
                         "on file extension)")
    ap.add_argument("--public-includes", action="store_true",
                    help="make target include directories PUBLIC instead of PRIVATE")
    ap.add_argument("--absolute", action="store_true", help="write absolute paths")
    ap.add_argument("--configure-depends", action="store_true",
                    help="re-run CMake when a .gpj changes (for regenerating at configure time)")
    ap.add_argument("--standalone", metavar="PROJECT",
                    help="emit cmake_minimum_required + project(PROJECT) so the file is a top-level "
                         "CMakeLists.txt")
    ap.add_argument("--no-env", action="store_true",
                    help="do not use environment variables when evaluating #if / {isdefined}")
    ap.add_argument("--split", action="store_true",
                    help="write one CMakeLists.txt next to each [Library]/[Program] .gpj and make "
                         "--output the top-level file that add_subdirectory()s them")
    ap.add_argument("--force", action="store_true",
                    help="overwrite existing files that gpj2cmake did not generate")
    ap.add_argument("--dry-run", action="store_true", help="list the files that would be written")
    ap.add_argument("-q", "--quiet", action="store_true", help="only print warnings")
    ap.add_argument("--version", action="version", version=__version__)
    a = ap.parse_args(argv)

    # -o may name a folder: write CMakeLists.txt inside it. A name without an
    # extension that is not an existing file is a folder too (-o cmake_out).
    out_base = os.path.basename(a.output.rstrip("/\\"))
    if (os.path.isdir(a.output) or a.output.endswith(("/", "\\"))
            or (not os.path.isfile(a.output) and "." not in out_base)):
        a.output = os.path.join(a.output, "CMakeLists.txt")
    if not os.path.isfile(a.gpj):
        print(f"error: {a.gpj} not found", file=sys.stderr)
        return 1

    macros = {}
    for m in a.macro:
        k, _, v = m.partition("=")
        macros[k] = v if _ else "1"

    conv = Converter(macros, use_env=not a.no_env)
    toolchains = a.toolchain
    if not toolchains and not a.no_env and os.environ.get("CMAKE_TOOLCHAIN_FILE"):
        toolchains = [os.environ["CMAKE_TOOLCHAIN_FILE"]]
    for tc in toolchains:
        if not os.path.isfile(tc):
            print(f"error: toolchain file {tc} not found", file=sys.stderr)
            return 1
        conv.load_toolchain(tc)
    conv.prefix = a.prefix
    conv.want_config = a.config
    conv.run(a.gpj)
    if a.config and conv.current_config is None:
        have = ", ".join(f"{d} ({s})" for d, s in conv.configs) or "none"
        print(f"error: no build configuration named {a.config}; defineConfig entries: {have}",
              file=sys.stderr)
        return 1
    em = Emitter(conv, a.output, a.namespace, a.asm_language, a.public_includes, a.absolute,
                 a.configure_depends, a.standalone is not None, a.standalone or "")
    files = em.emit_split() if a.split else em.emit()

    err = sys.stderr
    for w in conv.warnings:
        print(f"warning: {w}", file=err)

    # Never replace a CMakeLists.txt that gpj2cmake did not write.
    blocked = []
    for path in files:
        if os.path.exists(path) and not a.force:
            with open(path, encoding="utf-8", errors="replace") as f:
                if not f.readline().startswith(Emitter.GENERATED):
                    blocked.append(path)
    if blocked:
        print("error: these files exist and were not generated by gpj2cmake (use --force "
              "to overwrite, or -o elsewhere):", file=err)
        for path in blocked:
            print(f"  {os.path.relpath(path)}", file=err)
        return 1

    if a.dry_run:
        for path in files:
            print(f"would write {os.path.relpath(path)}", file=err)
    elif not write_files(files, a.split, err):
        return 1
    if not a.dry_run and not a.quiet:
        shown = list(files)
        print(f"gpj2cmake: wrote {len(files)} file{'s' if len(files) != 1 else ''}:", file=err)
        for path in shown[:20]:
            print(f"  {os.path.normpath(path)}", file=err)
        if len(shown) > 20:
            print(f"  ... and {len(shown) - 20} more next to their .gpj files", file=err)
    if not a.quiet:
        libs = [t for t in conv.targets.values() if t.kind != "program"]
        progs = [t for t in conv.targets.values() if t.kind == "program"]
        print(f"gpj2cmake: {len(conv.gpj_files)} .gpj files -> {len(libs)} libraries, "
              f"{len(progs)} programs, "
              f"{sum(len(t.sources) for t in conv.targets.values())} sources", file=err)
        for name, (val, src, _) in conv.used_ext.items():
            print(f"  ${name} = {val}  (from {src})", file=err)
        if conv.unresolved:
            print(f"  unresolved macros (now CMake variables): {', '.join(conv.unresolved)}", file=err)
            for name, where in conv.unresolved.items():
                print(f"    ${name}: first used at {where}", file=err)
            print("    Macros in :sourceDir or .gpj paths must be known now: pass -m NAME=VALUE "
                  "(or set the environment variable) and convert again.", file=err)
        if conv.dropped:
            print("  gbuild-only settings dropped: " +
                  ", ".join(f"{k} x{v}" for k, v in sorted(conv.dropped.items())), file=err)
        if conv.orphans:
            print(f"  {len(conv.orphans)} source files outside any Library/Program were skipped", file=err)
        if conv.settings:
            print("  gbuild settings ignored: " +
                  ", ".join(f"{k}={v}" for k, v in conv.settings.items()), file=err)
        if conv.imported:
            print(f"  imported environment variables: {', '.join(conv.imported)}", file=err)
        if conv.optional_missing:
            print(f"  {len(conv.optional_missing)} {{optional}} entries not present, skipped: " +
                  "; ".join(conv.optional_missing), file=err)
        if conv.current_config:
            desc = next(d for d, s in conv.configs if s == conv.current_config)
            print(f"  build configuration: {desc} ({conv.current_config})"
                  + ("" if a.config else "  [first defineConfig; choose with --config]"), file=err)
        if conv.select_skipped:
            print(f"  [Select One]: {conv.select_skipped} alternative source files not used", file=err)
        if conv.approx:
            print("  {command=}/{filetype=} conditions kept without checking: " +
                  ", ".join(f"{{{k}=}} x{v}" for k, v in conv.approx.items()), file=err)
        if conv.os_dir:
            print(f"  INTEGRITY folder for -os_dir: {conv.os_dir[0]}  (from {conv.os_dir[1]})", file=err)
        if conv.spaced:
            print("  options given their value as the next word (kept together): " +
                  ", ".join(f"{k} x{v}" for k, v in sorted(conv.spaced.items())), file=err)
        if conv.stray:
            print(f"  words in options that follow no option, ignored: {sum(conv.stray.values())} "
                  f"({', '.join(list(conv.stray)[:5])}{', ...' if len(conv.stray) > 5 else ''})",
                  file=err)
        if conv._unknown_quals:
            print("  unsupported {qualifiers} (lines kept): " +
                  ", ".join(f"{{{k}}} x{v}" for k, v in conv._unknown_quals.items()), file=err)
    return 0


if __name__ == "__main__":
    sys.exit(main())
