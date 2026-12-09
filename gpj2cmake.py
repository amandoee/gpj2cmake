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
import sys
from dataclasses import dataclass, field

__version__ = "0.2.2"

SENT = "\x00"  # wraps unresolved macro names: \x00NAME\x00 -> ${NAME} in CMake

C_EXT = {".c", ".i"}
CXX_EXT = {".cc", ".cpp", ".cxx", ".c++", ".ii"}  # plus case-sensitive ".C"
ASM_EXT = {".s", ".asm", ".arm", ".arm64", ".ppc", ".850", ".800", ".v850",
           ".rh850", ".68", ".mip", ".tri", ".sx"}
HDR_EXT = {".h", ".hh", ".hpp", ".hxx", ".inl", ".inc"}
LD_EXT = {".ld", ".lnk"}
OBJ_EXT = {".o", ".obj"}
ARCHIVE_EXT = {".a", ".lib"}

TYPE_MAP = {
    "program": "program",
    "library": "library",
    "shared object": "shared",
    "dll": "shared",
    "project": "group",
    "subproject": "group",
    "container": "group",
    "select one": "select",
    "c": "c",
    "c++": "cxx",
    "cxx": "cxx",
    "c/c++": None,          # infer from extension
    "asm": "asm",
    "assembly": "asm",
    "assembler": "asm",
    "linker directives": "ld",
    "header": "header",
    "text": "ignore",
    "doc": "ignore",
    "object file": "obj",
    "object": "obj",
}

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


def tokenize(s: str) -> list[str]:
    """Split on whitespace; "..." groups and is removed; \\" is a literal quote.
    Other backslashes are kept (Windows paths)."""
    toks, cur, inq, have = [], [], False, False
    i = 0
    while i < len(s):
        ch = s[i]
        if ch == "\\" and i + 1 < len(s) and s[i + 1] == '"':
            cur.append('"'); have = True; i += 2; continue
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


def cm_escape(s: str) -> str:
    s = s.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace(";", "\\;")
    return re.sub(SENT + r"(\w+)" + SENT, r"${\1}", s)


def cm_str(s: str) -> str:
    return '"' + cm_escape(s) + '"'


def cm_list(items: list) -> str:
    """One quoted CMake list (items joined by an unescaped ';')."""
    return '"' + ";".join(cm_escape(x) for x in dict.fromkeys(items)) + '"'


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

    # ---- diagnostics
    def warn(self, loc: str, msg: str):
        self.warnings.append(f"{loc}: {msg}")

    # ---- macros
    def expand(self, s: str, macros: dict, loc: str) -> str:
        def rep(m):
            name = m.group(1) or m.group(2) or m.group(3)
            if name in macros:
                return macros[name]
            self.unresolved.setdefault(name, loc)
            return SENT + name + SENT
        return MACRO_RE.sub(rep, s)

    def macro_value(self, name: str, macros: dict):
        if name in macros:
            return macros[name]
        if self.use_env and name in os.environ:
            return os.environ[name]
        raise Unknown(name)

    # ---- conditionals:  #if expr   and   {isdefined(X)} line prefixes
    def eval_if(self, expr: str, macros: dict) -> bool:
        toks = re.findall(r'\s*(defined\b|\(|\)|&&|\|\||==|!=|!|"(?:[^"\\]|\\.)*"|'
                          r'\$\{\w+\}|\$\(\w+\)|\$\w+|[^\s()!=&|"]+)', expr)
        pos = 0

        def peek():
            return toks[pos] if pos < len(toks) else None

        def take():
            nonlocal pos
            pos += 1
            return toks[pos - 1]

        def value(t):
            if t.startswith('"'):
                return t[1:-1]
            m = MACRO_RE.fullmatch(t)
            if m:
                return self.macro_value(m.group(1) or m.group(2) or m.group(3), macros)
            if t in macros:
                return macros[t]
            return t

        def truthy(v):
            return v not in ("", "0", "false", "FALSE")

        def primary():
            t = take()
            if t == "(":
                v = orx()
                if take() != ")":
                    raise Unknown("missing )")
                return v
            if t == "defined":
                if peek() == "(":
                    take(); name = take(); take()
                else:
                    name = take()
                name = name.lstrip("$").strip("{}()")
                return "1" if (name in macros or (self.use_env and name in os.environ)) else "0"
            return value(t)

        def cmp():
            a = primary()
            if peek() in ("==", "!="):
                op = take(); b = primary()
                return "1" if ((a == b) == (op == "==")) else "0"
            return a

        def unary():
            if peek() == "!":
                take()
                return "0" if truthy(unary()) else "1"
            return cmp()

        def andx():
            v = unary()
            while peek() == "&&":
                take(); r = unary()
                v = "1" if truthy(v) and truthy(r) else "0"
            return v

        def orx():
            v = andx()
            while peek() == "||":
                take(); r = andx()
                v = "1" if truthy(v) or truthy(r) else "0"
            return v

        if not toks:
            raise Unknown("empty expression")
        result = truthy(orx())
        if pos != len(toks):
            raise Unknown("trailing tokens")
        return result

    def eval_brace(self, cond: str, macros: dict, loc: str) -> bool:
        neg = cond.startswith("!")
        body = cond[1:].strip() if neg else cond
        if body.startswith("optgroup="):
            return True
        if body == "comment":
            return neg
        m = re.fullmatch(r"isdefined\(\s*\$?\{?(\w+)\}?\s*\)", body)
        if m:
            name = m.group(1)
            r = name in macros or (self.use_env and name in os.environ)
            return r != neg
        m = re.fullmatch(r"streq\((.*),(.*)\)", body)
        if m:
            try:
                a, b = (self.expand_strict(x.strip().strip('"'), macros) for x in m.groups())
                return (a == b) != neg
            except Unknown as e:
                self.warn(loc, f"cannot evaluate {{{cond}}} (unknown macro {e}); treated as false")
                return False
        key = re.split(r"[(=\s]", body, maxsplit=1)[0]
        if key not in self._unknown_quals:
            self.warn(loc, f"unsupported line qualifier {{{cond}}}; line kept "
                           f"(further uses are counted in the summary)")
        self._unknown_quals[key] = self._unknown_quals.get(key, 0) + 1
        return True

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
        header_type, header_tokens, entries = None, [], []
        conds: list[list] = []  # [active, taken, parent_active]

        def active():
            return all(c[0] for c in conds)

        for lineno, line in enumerate(lines, 1):
            loc = f"{rel}:{lineno}"
            s = line.strip()
            if not s:
                continue
            if s.startswith("#"):
                m = re.match(r"#\s*(if|ifdef|ifndef|elif|else|endif)\b(.*)", s)
                if not m:
                    if not s.startswith("#!") and re.match(r"#\s*include\b", s):
                        self.warn(loc, "#include in .gpj is not supported; ignored")
                    continue  # comment or #!gbuild
                kw, rest = m.group(1), m.group(2).strip()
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
            if not active():
                continue

            skip = optional = False
            while True:
                m = re.match(r"\{([^}]*)\}\s*", s)
                if not m:
                    break
                s = s[m.end():]
                q = m.group(1).strip()
                if q == "optional":
                    optional = True
                elif not self.eval_brace(q, macros, loc):
                    skip = True
            if skip or not s:
                continue

            indented = line[:1] in (" ", "\t")
            m = re.match(r"macro\s+(\w+)\s*=?\s*(.*)$", s)
            if m:
                val = m.group(2).strip()
                if len(val) >= 2 and val[0] == val[-1] == '"':
                    val = val[1:-1]
                macros[m.group(1)] = self.expand(val, macros, loc)
                continue
            m = re.match(r"import\s+(.+)$", s)
            if m:
                # import NAME: an environment variable used as a macro. Unknown
                # macros already become CMake variables defaulting to $ENV{NAME}.
                for name in re.split(r"[\s,]+", m.group(1).strip()):
                    if name and name not in self.imported:
                        self.imported.append(name)
                continue
            m = re.match(r"([A-Za-z_]\w*)\s*=\s*(.*)$", s)
            if m and not indented:
                key, val = m.group(1), m.group(2).strip()
                if key == "primaryTarget":
                    self.primary_target = self.primary_target or val
                else:
                    self.settings.setdefault(key, self.expand(val, macros, loc))
                continue
            if re.match(r"defineConfig\b", s):
                self.warn(loc, "'defineConfig' is not supported; ignored")
                continue
            hm = re.fullmatch(r"\[([^\]]+)\]", s)
            if hm and not entries and header_type is None and not header_tokens:
                header_type = hm.group(1).strip()
                continue
            if indented or s[0] in "-:":
                toks = [(self.expand(t, macros, loc), loc) for t in tokenize(s)]
                (entries[-1].tokens if entries else header_tokens).extend(toks)
                continue
            m = re.match(r'("[^"]*"|\S+)\s*(?:\[([^\]]+)\])?\s*(.*)$', s)
            name = m.group(1).strip('"')
            toks = [(self.expand(t, macros, loc), loc) for t in tokenize(m.group(3))]
            entries.append(Entry(self.expand(name, macros, loc), m.group(2), toks, lineno, dict(macros),
                                 optional))
        if conds:
            self.warn(rel, "unterminated #if")
        return GpjFile(path, header_type, header_tokens, entries)

    def _cond(self, expr: str, macros: dict, loc: str) -> bool:
        try:
            return self.eval_if(expr, macros)
        except Unknown as e:
            self.warn(loc, f"cannot evaluate '#if {expr}' ({e}); treated as false "
                           f"(pass -m NAME=VALUE to decide it)")
            return False

    # ---- options
    def parse_opts(self, toks: list, base: str, ctx: str) -> tuple[Opts, Directives]:
        o, d = Opts(), Directives()
        i = 0
        while i < len(toks):
            t, loc = toks[i]
            arg = None
            if t in TWO_TOKEN and i + 1 < len(toks):
                arg = toks[i + 1][0]; i += 1
            i += 1

            if t.startswith(":"):
                key, _, val = t[1:].partition("=")
                k = key.lower()
                if k == "sourcedir":
                    d.source_dirs.append(resolve_path(val, base))
                elif k == "sourcedirnonrelative":
                    d.source_dirs.append(resolve_path(val, self.top_dir))
                elif k == "outputname":
                    d.output = val
                elif k == "outputdir":
                    d.output_dir = resolve_path(val, base)
                elif k in ("preexec", "preexecshell", "postexec", "postexecshell",
                           "preexecsafe", "postexecsafe"):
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

            opt = f"SHELL:{t} {arg}" if arg is not None else t
            if t in LINK_EXACT or t.startswith(LINK_PREFIX):
                o.link.append(opt)
            elif t in BOTH_EXACT or t.startswith(BOTH_PREFIX):
                o.compile.append(opt); o.link.append(opt)
            elif t.startswith("-"):
                o.compile.append(opt)
            else:
                self.warn(loc, f"unexpected token '{t}' in options of {ctx}; ignored")
        return o, d

    # ---- tree walk
    def entry_kind(self, name: str, declared: str | None, loc: str) -> str:
        if declared:
            k = declared.strip().lower()
            if k in TYPE_MAP and TYPE_MAP[k] is not None:
                return TYPE_MAP[k]
            if k not in TYPE_MAP:
                if name.lower().endswith(".gpj"):
                    self.warn(loc, f"project type [{declared}] not supported; treated as [Subproject]")
                    return "group"
                self.warn(loc, f"file type [{declared}] unknown; inferred from extension")
        ext = os.path.splitext(name)[1]
        if ext == ".C":
            return "cxx"
        ext = ext.lower()
        if ext == ".gpj":
            return "gpj"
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
        return "other"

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
        self.walk(top, None, Opts(), None, Directives(), None, dict(self.cli_macros),
                  is_root=True, loc=os.path.relpath(top).replace(os.sep, "/"))

    def walk(self, path, declared, full: Opts, below: Opts | None, ref_d: Directives,
             target: Target | None, macros: dict, is_root=False, loc=""):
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
            self._walk(path, declared, full, below, ref_d, target, macros, is_root, loc)
        finally:
            self._stack.pop()

    def _walk(self, path, declared, full, below, ref_d, target, macros, is_root, loc):
        gpj = self.parse(path, macros)
        base = posixpath.dirname(path)
        rel = os.path.relpath(path).replace(os.sep, "/")
        own, own_d = self.parse_opts(gpj.header_tokens, base, rel)

        kind = None
        for t in (declared, gpj.header_type):
            if t:
                k = TYPE_MAP.get(t.strip().lower())
                if k in ("program", "library", "shared", "group", "select"):
                    kind = k; break
                self.warn(loc, f"project type [{t}] not supported; treated as [Subproject]")
                kind = "group"; break
        kind = kind or "group"
        if kind == "select":
            self.warn(loc, "[Select One] project: every child is converted; delete the ones you don't build")
            kind = "group"
        if kind == "shared":
            self.warn(loc, "[Shared Object] converted to add_library(SHARED); check the GHS shared-library options")

        if is_root:
            self.root_opts = own
            full = own
            own = Opts()
        else:
            full = full.plus(own)

        if kind in ("program", "library", "shared"):
            if target is not None and target.kind == "program" and kind == "program":
                self.warn(loc, "[Program] nested inside a [Program]; converted as a separate executable")
            existing = self.targets.get(path)
            if existing:
                if existing.opts.key() != full.key():
                    self.warn(loc, f"{rel} is referenced more than once with different inherited "
                                   f"options; the first set is used")
                if target is not None and existing.kind != "program" and existing not in target.deps:
                    target.deps.append(existing)
                return
            out = own_d.output or ref_d.output
            stem = posixpath.basename(out) if out else os.path.splitext(posixpath.basename(path))[0]
            name = stem
            if out and kind in ("library", "shared"):
                name = os.path.splitext(stem)[0]
                if name.startswith("lib") and len(name) > 3:
                    name = name[3:]
            elif out:
                name = os.path.splitext(stem)[0]
            directives = Directives(out, [], own_d.output_dir or ref_d.output_dir,
                                    ref_d.commands + own_d.commands)
            t = Target(self.unique_name(self.prefix + name), kind, path, full, directives,
                       output_file=out)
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

        def find(name: str, eloc: str, optional: bool = False) -> str | None:
            """Next to the .gpj first, then each :sourceDir, like gbuild's search path.
            None for an {optional} entry that does not exist."""
            first = resolve_path(name, base)
            if first.startswith(SENT) or os.path.exists(first):
                return first
            for d in own_d.source_dirs:
                cand = resolve_path(name, d)
                if os.path.exists(cand):
                    return cand
            if optional:
                self.optional_missing.append(f"{eloc}: {name}")
                return None
            self.warn(eloc, f"{name} not found (searched {base}"
                            f"{''.join(', ' + d for d in own_d.source_dirs)})")
            return first
        for e in gpj.entries:
            eloc = f"{rel}:{e.lineno}"
            ek = self.entry_kind(e.name, e.type, eloc)
            if ek == "gpj" or (e.name.lower().endswith(".gpj") and ek in ("group", "program", "library", "shared", "select")):
                eo, ed = self.parse_opts(e.tokens, base, e.name)
                child = find(e.name, eloc, e.optional)
                if child is None:
                    continue
                child_full = full.plus(eo)
                child_below = below.plus(eo) if below is not None else None
                self.walk(child, e.type, child_full, child_below, ed, target, e.macros, loc=eloc)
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
                if target is None or target.kind == "library":
                    self.warn(eloc, f"linker directives {e.name} outside a [Program]; ignored")
                else:
                    target.linker_files.append(fpath)
            elif ek == "obj":
                if target is None:
                    self.warn(eloc, f"object/archive {e.name} outside any target; ignored")
                else:
                    target.link_inputs.append(fpath)
            elif ek in ("ignore",):
                continue
            else:
                self.warn(eloc, f"{e.name}: unhandled entry type; ignored")


# --------------------------------------------------------------------------
# CMake emission

class Emitter:
    def __init__(self, conv: Converter, out_file: str, ns: str, asm_lang: str,
                 public_includes: bool, absolute: bool, configure_depends: bool,
                 standalone: bool, project_name: str):
        self.c = conv
        self.outdir = norm(os.path.dirname(os.path.abspath(out_file)))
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

    def p(self, path: str) -> str:
        if path.startswith(SENT) or self.absolute:
            return cm_str(path)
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
        self.block("target_compile_options", f"{tname} {vis}", [q(x) for x in o.compile])
        if kind != "library" or vis == "INTERFACE":
            self.block("target_link_options", f"{tname} {vis}", [q(x) for x in o.link])
            self.block("target_link_directories", f"{tname} {vis}", [self.p(x) for x in o.link_dirs])
        elif o.link or o.link_dirs:
            self.w(f"# NOTE: link-only options on a static library have no effect in CMake: "
                   f"{' '.join(o.link + o.link_dirs)}")

    GENERATED = "# Generated by gpj2cmake"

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

        if c.unresolved:
            self.w("# gbuild macros that were not defined in the .gpj files or with -m.")
            self.w("# They default to the environment variable of the same name.")
            for name, loc in c.unresolved.items():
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

        common = self.common
        self.w(f"# Options from the top-level project ({top})")
        self.w(f"add_library({common} INTERFACE)")
        self.opts(common, c.root_opts, "INTERFACE", "interface")
        self.block("target_link_libraries", f"{common} INTERFACE", self.link_items(c.root_opts, []))
        self.block("target_link_options", f"{common} INTERFACE",
                   [self.p(x) for x in c.root_opts.linker_files])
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
                props.append(f"COMPILE_OPTIONS {cm_list(o.compile)}")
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
        per_file: dict[str, tuple] = {}
        for t in c.targets.values():
            self.target(t, self.common, per_file)
        self.per_file_block(per_file)
        self.orphans_block()
        return self.text()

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
        for d, targets in groups.items():
            if d == top_dir:
                continue
            self.outdir = d
            self.w(f"{self.GENERATED} {__version__} from "
                   + ", ".join(sorted({self.rel(t.gpj) for t in targets})))
            self.w(f"# Added by {self.rel(top_file)}, which defines {self.common} and the "
                   "gbuild macro variables.")
            self.w()
            per_file: dict[str, tuple] = {}
            for t in targets:
                self.target(t, self.common, per_file)
            self.per_file_block(per_file)
            files[posixpath.join(d, "CMakeLists.txt")] = self.text()

            self.outdir = top_dir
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
        per_file = {}
        for t in groups.get(top_dir, []):
            self.target(t, self.common, per_file)
        self.per_file_block(per_file)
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
        label = {"library": "Library", "program": "Program", "shared": "Shared Object"}[t.kind]
        self.w(f"# [{label}] {t.name}  <-  {self.rel(t.gpj)}")
        if t.kind == "program":
            self.w(f"add_executable({t.name})")
        else:
            self.w(f"add_library({t.name} {'SHARED' if t.kind == 'shared' else 'STATIC'})")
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
            self.w("set_source_files_properties(")
            for a in asm:
                self.w(f"    {a}")
            self.w(f"    PROPERTIES LANGUAGE {self.asm_lang})")

        props = []
        if t.output_file:
            stem, ext = os.path.splitext(posixpath.basename(t.output_file))
            props += ['PREFIX ""', f"OUTPUT_NAME {cm_str(stem)}", f"SUFFIX {cm_str(ext)}"]
        if t.directives.output_dir:
            d = self.p(t.directives.output_dir)
            prop = "RUNTIME_OUTPUT_DIRECTORY" if t.kind == "program" else "ARCHIVE_OUTPUT_DIRECTORY"
            props.append(f"{prop} {d}")
        if props:
            self.w(f"set_target_properties({t.name} PROPERTIES {' '.join(props)})")

        self.w(f"target_link_libraries({t.name} PRIVATE {common})")
        # target-level options = everything inherited minus the root project's
        o = Opts(*(getattr(t.opts, f)[len(getattr(c.root_opts, f)):]
                   if getattr(t.opts, f)[:len(getattr(c.root_opts, f))] == getattr(c.root_opts, f)
                   else getattr(t.opts, f)
                   for f in Opts.__dataclass_fields__))
        self.opts(t.name, o, "PRIVATE", t.kind)

        # A static library never links, so -l/-L it inherits (e.g. from a Program
        # that contains it) mean nothing in gbuild; only its child libraries and
        # archives listed as entries are passed on.
        libs = [d.name for d in t.deps] + self.link_items(o if t.kind != "library" else Opts(),
                                                          t.link_inputs)
        if t.kind != "library":
            self.block("target_link_libraries", f"{t.name} PRIVATE", libs)
            lds = t.linker_files + o.linker_files
            if lds:
                self.w("# Linker directives: the GHS driver takes .ld/.lnk files as plain inputs.")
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
            if s.opts.empty():
                continue
            prev = per_file.get(s.path)
            if prev and prev[0].key() != s.opts.key():
                c.warn(os.path.relpath(t.gpj), f"{os.path.relpath(s.path)} has different per-file options "
                                               f"in {prev[1]} and {t.name}; using those from {prev[1]}")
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

    # -o may name a folder: write CMakeLists.txt inside it.
    if os.path.isdir(a.output) or a.output.endswith(("/", "\\")):
        a.output = os.path.join(a.output, "CMakeLists.txt")
    if not os.path.isfile(a.gpj):
        print(f"error: {a.gpj} not found", file=sys.stderr)
        return 1

    macros = {}
    for m in a.macro:
        k, _, v = m.partition("=")
        macros[k] = v if _ else "1"

    conv = Converter(macros, use_env=not a.no_env)
    conv.prefix = a.prefix
    conv.run(a.gpj)
    em = Emitter(conv, a.output, a.namespace, a.asm_language, a.public_includes, a.absolute,
                 a.configure_depends, a.standalone is not None, a.standalone or "")
    files = em.emit_split() if a.split else {norm(os.path.abspath(a.output)): em.emit()}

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
    if a.split and not a.quiet:
        print(f"gpj2cmake: wrote {len(files)} CMake files (--split)", file=err)
    if not a.quiet:
        libs = [t for t in conv.targets.values() if t.kind != "program"]
        progs = [t for t in conv.targets.values() if t.kind == "program"]
        print(f"gpj2cmake: {len(conv.gpj_files)} .gpj files -> {len(libs)} libraries, "
              f"{len(progs)} programs, "
              f"{sum(len(t.sources) for t in conv.targets.values())} sources -> {a.output}", file=err)
        if conv.unresolved:
            print(f"  unresolved macros (now CMake variables): {', '.join(conv.unresolved)}", file=err)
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
        if conv._unknown_quals:
            print("  unsupported {qualifiers} (lines kept): " +
                  ", ".join(f"{{{k}}} x{v}" for k, v in conv._unknown_quals.items()), file=err)
    return 0


if __name__ == "__main__":
    sys.exit(main())
