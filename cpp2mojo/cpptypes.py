"""C++ types on top of c2mojo's C type model.

clang prints C++ types without `struct` keywords, with namespaces (`geo::Vec`), template
arguments (`Box<int>`, `std::vector<float>`), references (`const Vec &`, `T &&`) and
lambda closure types (`(lambda at f.cpp:3:9)`). The pre-pass replaces every `qualType`
with clang's desugared spelling, and this parser turns those strings into c2mojo
`CType`s:

  * a class / template specialisation name is a `Named` whose typedef entry (registered by
    the driver) resolves to a `Record` keyed by the canonical spelling;
  * `&` / `&&` become `Ref` (c2mojo's C parser would treat `&` as a pointer);
  * std library types are mapped to the `cpprt` shims by `CppTypeEnv.mojo`.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from ._core import T
from c2mojo.ctypes import Unsupported


@dataclass
class Ref(T.CType):
    to: T.CType
    rvalue: bool = False
    const: bool = False


_SPACE_PUNCT = re.compile(r"\s*([<>,*&()\[\]])\s*")


def canon(s: str) -> str:
    """Canonical spelling of a type / template-id: single spaces only between words."""
    s = re.sub(r"\s+", " ", s.strip())
    s = _SPACE_PUNCT.sub(r"\1", s)
    s = s.replace("(anonymous namespace)::", "")
    s = s.replace("std::__1::", "std::")
    return s


def mangle(key: str) -> str:
    """A Mojo identifier for a C++ name: `geo::Vec` -> `geo_Vec`, `Box<int *>` -> `Box_int_ptr`."""
    s = canon(key)
    m = re.match(r"^\(lambda at (.*?):(\d+):(\d+)\)$", s)
    if m:
        base = re.sub(r"[^A-Za-z0-9]", "_", m.group(1).rsplit("/", 1)[-1])
        return f"Lambda_{base}_{m.group(2)}_{m.group(3)}"
    s = s.replace("::", "_").replace("*", "_ptr").replace("&", "_ref")
    s = re.sub(r"[^A-Za-z0-9_]", "_", s)
    s = re.sub(r"_+", "_", s).strip("_")
    if not s:
        s = "anon"
    if s[0].isdigit():
        s = "T_" + s
    return s


_TOKEN = re.compile(
    r"\s*(?:(?P<anon>\((?:unnamed|anonymous|lambda)[^)]*\))|(?P<id>[A-Za-z_~][A-Za-z_0-9]*)|"
    r"(?P<num>\d+)|(?P<ell>\.\.\.)|(?P<p>::|&&|[*()\[\],&<>]))"
)

_QUALS = T._QUALS | {"noexcept", "__attribute__"}
_BUILTIN_EXTRA = {"wchar_t": "int", "char16_t": "unsigned short", "char32_t": "unsigned int", "char8_t": "unsigned char"}


def _tokenize_cpp(s: str):
    """Tokens like c2mojo's, with qualified names and template-ids folded into one `id`."""
    s = re.sub(r"__attribute__\(\(.*?\)\)", "", s)
    s = s.replace("(anonymous namespace)::", "")
    raw = []
    pos = 0
    while pos < len(s):
        m = _TOKEN.match(s, pos)
        if not m or m.end() == pos:
            if s[pos:].strip() == "":
                break
            raise ValueError(f"cannot tokenize type {s!r} at {pos}")
        pos = m.end()
        for k in ("anon", "id", "num", "ell", "p"):
            v = m.group(k)
            if v is not None:
                raw.append((k, v, m.start(k), m.end(k)))
                break
    toks = []
    i = 0
    while i < len(raw):
        k, v, b, e = raw[i]
        if k == "id" or (k == "p" and v == "::" and i + 1 < len(raw) and raw[i + 1][0] == "id"):
            # qualified name with template arguments: id (< ... >)? (:: id (< ... >)?)*
            start = b
            j = i
            if k == "p":
                j += 1
            end = raw[j][3]
            j += 1
            while True:
                if j < len(raw) and raw[j][1] == "<" and toks_allow_template(raw, i):
                    depth = 0
                    while j < len(raw):
                        if raw[j][1] == "<":
                            depth += 1
                        elif raw[j][1] == ">":
                            depth -= 1
                        j += 1
                        if depth == 0:
                            break
                    end = raw[j - 1][3]
                if j + 1 < len(raw) and raw[j][1] == "::" and raw[j + 1][0] == "id":
                    end = raw[j + 1][3]
                    j += 2
                    continue
                break
            text = canon(s[start:end]).lstrip(":")
            toks.append(("id", text))
            i = j
            continue
        toks.append((k, v))
        i += 1
    return toks


def toks_allow_template(raw, i):
    return raw[i][1] not in T._QUALS and raw[i][1] not in T._BASE_WORDS


class CppParser(T._Parser):
    def __init__(self, s: str):
        self.src = s
        self.toks = _tokenize_cpp(s)
        self.i = 0

    def parse_specifiers(self):
        # map C++-only builtin spellings to C ones, drop `typename`
        out = []
        for k, v in self.toks:
            if k == "id" and v in _BUILTIN_EXTRA:
                out.extend(("id", w) for w in _BUILTIN_EXTRA[v].split())
            elif k == "id" and v == "typename":
                continue
            else:
                out.append((k, v))
        self.toks = out
        t = super().parse_specifiers()
        if isinstance(t, T.Record) and t.name and "<" not in t.name and t.kind == "struct":
            # `struct geo::Vec` / `class Foo` spelled with a keyword: same key as the bare name
            return T.Named(t.name, t.const)
        if isinstance(t, T.Enum) and t.name != "anon":
            return T.Named(t.name, t.const)
        return t

    def _nested_declarator_follows(self) -> bool:
        k, v = self.peek(1)
        return v in ("*", "(", "[", "&", "&&")

    def parse_abstract(self, base):
        while self.peek()[1] in ("*", "&", "&&"):
            tok = self.take()[1]
            const = False
            while self.peek()[0] == "id" and self.peek()[1] in T._QUALS:
                if self.take()[1] == "const":
                    const = True
            if tok == "*":
                base = T.Pointer(base, const)
            else:
                base = Ref(base, tok == "&&")
        if self.peek()[1] == "(" and self._nested_declarator_follows():
            self.take()
            start = self.i
            depth = 1
            while depth:
                v = self.take()[1]
                if v is None:
                    raise ValueError(f"unbalanced parens in {self.src!r}")
                depth += v == "("
                depth -= v == ")"
            end = self.i
            base = self.parse_suffixes(base)
            after = self.i
            sub = CppParser.__new__(CppParser)
            sub.src, sub.toks, sub.i = self.src, self.toks[start:end - 1], 0
            t = sub.parse_abstract(base)
            self.i = after
            return t
        return self.parse_suffixes(base)

    def parse_suffixes(self, base):
        t = super().parse_suffixes(base)
        # method ref-qualifiers / trailing `&` after a function type (`void () &`)
        while self.peek()[1] in ("&", "&&"):
            self.take()
        return t


_cache: dict = {}


def _trailing_return(s: str) -> str:
    """`auto (int, int) const -> int` -> `int (int, int) const`."""
    if not s.startswith("auto") or "->" not in s:
        return s
    depth = 0
    for i, ch in enumerate(s):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "-" and depth == 0 and s[i:i + 2] == "->":
            ret = s[i + 2:].strip()
            return ret + " " + s[4:i].strip()
    return s


def parse(s: str) -> T.CType:
    t = _cache.get(s)
    if t is None:
        try:
            if "->" in s:
                s2 = _trailing_return(s)
                if s2 != s:
                    t = parse(s2)
                    _cache[s] = t
                    return t
            t = CppParser(s).parse_type()
        except Exception:
            t = T.Unknown(s)
        _cache[s] = t
    return t


def strip_ref(t: T.CType) -> T.CType:
    while isinstance(t, Ref):
        t = t.to
    return t


# ----------------------------------------------------------------------------- std library types

def split_template(name: str):
    """`std::vector<int, std::allocator<int>>` -> ('std::vector', ['int', 'std::allocator<int>'])."""
    name = canon(name)
    if "<" not in name or not name.endswith(">"):
        return name, []
    i = name.index("<")
    base, inner = name[:i], name[i + 1:-1]
    args, depth, cur = [], 0, ""
    for ch in inner:
        if ch in "<([":
            depth += 1
        elif ch in ">)]":
            depth -= 1
        if ch == "," and depth == 0:
            args.append(cur)
            cur = ""
        else:
            cur += ch
    if cur:
        args.append(cur)
    return base, [a.strip() for a in args]


STD_STRING_NAMES = {"std::string", "std::basic_string<char>",
                    "std::basic_string<char,std::char_traits<char>,std::allocator<char>>"}
STD_OSTREAM_NAMES = {"std::ostream", "std::basic_ostream<char>", "std::basic_ostream<char,std::char_traits<char>>",
                     "std::stringstream", "std::ostringstream"}


def std_kind(name: str):
    """Classify a std library type name: ('vector', [T]) etc, or None."""
    name = canon(name)
    if name in STD_STRING_NAMES:
        return "string", []
    if name in STD_OSTREAM_NAMES:
        return "ostream", []
    base, args = split_template(name)
    if base == "std::vector" and args:
        return "vector", args[:1]
    if base == "std::array" and len(args) == 2:
        return "array", args
    if base == "std::pair" and len(args) == 2:
        return "pair", args
    if base == "std::unique_ptr" and args:
        return "unique_ptr", args[:1]
    if base == "std::shared_ptr" and args:
        return "shared_ptr", args[:1]
    if base in ("std::__wrap_iter",) and args:
        return "iter", args[:1]
    if base == "std::initializer_list" and args:
        return "init_list", args[:1]
    if name.startswith("std::"):
        return "other", []
    return None


class CppTypeEnv(T.TypeEnv):
    """c2mojo's TypeEnv plus references, C++ class names and the std shims."""

    def resolve(self, t, depth=0):
        if isinstance(t, Ref):
            return t
        while isinstance(t, T.Named) and depth < 64:
            sk = std_kind(t.name)
            if sk is not None and sk[0] == "iter":
                return T.Pointer(parse(sk[1][0]).to if isinstance(parse(sk[1][0]), T.Pointer) else parse(sk[1][0]), t.const)
            u = self.typedefs.get(t.name) or self.typedefs.get(canon(t.name))
            if u is None:
                return t
            c = t.const
            t = u
            if c and not t.const:
                t = T._with_const(t)
            depth += 1
        return t

    def std_mojo(self, name: str) -> str:
        sk = std_kind(name)
        if sk is None:
            raise Unsupported(f"type `{name}`")
        kind, args = sk
        if kind == "string":
            return "CppString"
        if kind == "ostream":
            return "CppOStream"
        if kind == "vector":
            return f"CppVector[{self.mojo(parse(args[0]))}]"
        if kind == "array":
            return f"CppStdArray[{self.mojo(parse(args[0]))}, {args[1]}]"
        if kind == "pair":
            return f"CppPair[{self.mojo(parse(args[0]))}, {self.mojo(parse(args[1]))}]"
        if kind == "unique_ptr":
            return f"CppUniquePtr[{self.mojo(parse(args[0]))}]"
        if kind == "shared_ptr":
            return f"CppSharedPtr[{self.mojo(parse(args[0]))}]"
        raise Unsupported(f"std library type `{name}`")

    def mojo(self, t, *, alias_ok: bool = True) -> str:
        if isinstance(t, Ref):
            return self.mojo(t.to, alias_ok=alias_ok)
        if isinstance(t, T.Named):
            r = self.resolve(t)
            if r is t:
                if std_kind(t.name) is not None:
                    return self.std_mojo(t.name)
                if t.name in ("std::nullptr_t", "nullptr_t"):
                    return "CPtr[NoneType]"
                return super().mojo(t, alias_ok=alias_ok)
            if isinstance(r, T.Named) and canon(r.name) == canon(t.name):
                raise Unsupported(f"type `{t.name}` (typedef cycle)")
            return self.mojo(r, alias_ok=alias_ok)
        if isinstance(t, T.Unknown):
            raise Unsupported(f"type `{t.text}`")
        return super().mojo(t, alias_ok=alias_ok)

    def pointee_mojo(self, t) -> str:
        r = self.resolve(t)
        if isinstance(r, T.Named) and std_kind(r.name) is not None:
            return self.std_mojo(r.name)
        return super().pointee_mojo(t)

    def is_std(self, t, kind=None) -> bool:
        t = strip_ref(t)
        if isinstance(t, T.Named):
            r = self.resolve(t)
            if isinstance(r, T.Named):
                sk = std_kind(r.name)
                return sk is not None and (kind is None or sk[0] == kind)
        return False

    def std_args(self, t):
        t = strip_ref(t)
        return std_kind(t.name)[1] if isinstance(t, T.Named) else []
