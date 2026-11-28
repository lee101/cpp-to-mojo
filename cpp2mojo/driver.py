"""cpp-to-mojo driver: collect classes / methods / templates / lambdas across translation
units, lay out vtables, and emit the Mojo package (c2mojo's layout plus `cpprt.mojo`)."""
from __future__ import annotations

import contextlib
import os
import re
import shutil
import traceback
from dataclasses import dataclass, field
from typing import Optional

from ._core import T, L, D, A, C2MOJO_RUNTIME_DIR
from c2mojo.ctypes import Unsupported, ident
from c2mojo.lower import (E, FieldInfo, FuncInfo, GlobalInfo, ItemRecord, RecordInfo, _inner, walk,
                          _GLOBAL_NAME_CACHE)

from . import cpptypes as CT
from .cpptypes import Ref, canon, mangle, strip_ref, CppTypeEnv
from .lower import CppLowerer, OPERATOR_NAMES, UNARY_OPERATOR_NAMES, _strip_temps
from .prepass import run_prepass

RUNTIME_DIR = os.path.join(os.path.dirname(__file__), "runtime")
CPP_EXTS = (".cpp", ".cc", ".cxx", ".c++", ".C")

CPPRT_NAMES = {"CppVector", "CppString", "CppStdArray", "CppPair", "CppUniquePtr", "CppOStream", "cpp_new",
               "cpp_delete", "cpp_new_array", "cpp_delete_array", "cpp_init_at", "cpp_destroy_at", "cpp_assign",
               "cpp_cout", "cpp_cerr", "cpp_endl", "cpp_min", "cpp_max", "cpp_swap", "cpp_abs", "cpp_sort",
               "cpp_exception", "deinit"}


@dataclass
class MethodInfo(FuncInfo):
    tu: str = ""
    qname: str = ""
    record: Optional[str] = None
    kind: str = "func"  # func | method | static | ctor | dtor | conv
    const: bool = False
    virtual: bool = False
    pure: bool = False
    implicit: bool = False
    vslot: Optional[str] = None
    vslot_owner: Optional[str] = None
    raises: bool = False
    ref_origin: Optional[str] = None


@dataclass
class CppRecordInfo(RecordInfo):
    is_cpp: bool = True
    qname: str = ""
    tu: str = ""
    bases: list = field(default_factory=list)
    methods: list = field(default_factory=list)
    ctor_by_type: dict = field(default_factory=dict)
    has_default_ctor: bool = True
    user_default_ctor: bool = False
    aggregate: bool = False
    copyable: bool = True
    polymorphic: bool = False
    vroot: Optional[str] = None
    vslots: list = field(default_factory=list)  # slots introduced here: (name, MethodInfo)
    all_slots: list = field(default_factory=list)  # (owner key, name)
    final: dict = field(default_factory=dict)  # (owner, name) -> MethodInfo or None (pure)
    virtual_dtor_owner: Optional[str] = None
    user_dtor: Optional[MethodInfo] = None
    needs_dtor: bool = False
    owns_heap: bool = False
    needs_heap: bool = False
    custom_assign: bool = False
    leaks_this: bool = False
    is_lambda: bool = False
    captures: list = field(default_factory=list)  # (field name, byref, outer decl id, captured CType)
    capture_of: dict = field(default_factory=dict)  # outer decl id -> (field name, byref)
    init_capture_exprs: dict = field(default_factory=dict)  # capture index -> init expression
    captures_this: bool = False
    lambda_unsupported: Optional[str] = None
    sortable: bool = False
    sort_elem: Optional[T.CType] = None

    def ctor_kind(self, ctor_t: str) -> str:
        ft = CT.parse(ctor_key(ctor_t))
        if isinstance(ft, T.Func) and len(ft.params) == 1 and isinstance(ft.params[0], Ref):
            p = ft.params[0].to
            if isinstance(p, T.Named) and canon(p.name) == canon(self.key):
                return "move" if ft.params[0].rvalue else "copy"
        return "user"

    def ctor_for_args(self, arg_types):
        if not arg_types:
            return "default" if self.has_default_ctor else None
        cands = []
        for t, c in self.ctor_by_type.items():
            ft = c.ctype if isinstance(c.ctype, T.Func) else None
            if ft is not None and len(ft.params) == len(arg_types) and self.ctor_kind(t) == "user":
                cands.append(c)
        return cands[0] if len(cands) == 1 else None


def module_name_for(path: str, root: str) -> str:
    rel = os.path.relpath(os.path.abspath(path), root)
    base = re.sub(r"\.(cpp|cc|cxx|c\+\+|C|c)$", "", rel)
    base = re.sub(r"\.(hpp|hh|hxx|h)$", "_h", base)
    base = re.sub(r"[^A-Za-z0-9_]", "_", base)
    if base[0].isdigit():
        base = "m_" + base
    if base in T.MOJO_RESERVED or base in ("crt", "cpprt", "std", "main"):
        base = base + "_mod"
    return base


@contextlib.contextmanager
def cpp_hooks():
    """Point c2mojo's module-level hooks at the C++ versions for the duration of a translation."""
    saved = (T.parse, D.FuncLowerer, D.module_name_for)
    T.parse = CT.parse
    D.FuncLowerer = CppLowerer
    D.module_name_for = module_name_for
    try:
        yield
    finally:
        T.parse, D.FuncLowerer, D.module_name_for = saved


def ctor_key(t: str) -> str:
    """Canonical constructor type: `void(const Vec&)noexcept` -> `void(const Vec&)`."""
    t = canon(t)
    i = t.rfind(")")
    return t[:i + 1] if i >= 0 else t


def _func_type_text(n) -> str:
    return ctor_key(n.get("type", {}).get("qualType", ""))


def _is_const_method(n) -> bool:
    return bool(re.search(r"\)\s*const\b", n.get("type", {}).get("qualType", "")))


def _param_key(n) -> str:
    """Parameter part of a function type: `int (const Vec &) const` -> `(const Vec&)`."""
    t = _func_type_text(n)
    i = t.find("(")
    if i < 0:
        return t
    depth = 0
    for j in range(i, len(t)):
        if t[j] == "(":
            depth += 1
        elif t[j] == ")":
            depth -= 1
            if depth == 0:
                return t[i:j + 1]
    return t[i:]


class CppTranslator(D.Translator):
    def __init__(self, files, root, pkg, include_dirs=(), defines=(), extra_args=(), std=None):
        super().__init__(files, root, pkg, include_dirs, defines, extra_args, lang="c++", std=std)
        self.prog.env = CppTypeEnv()
        self.prog.pps = {}
        self.prog.methods = {}
        self.prog.enum_const_names = {}
        self.prog.cur_ctx = {}
        self.types_imports = set()
        self.types_uses_globals = False
        self.lambda_nodes = []

    # ------------------------------------------------------------------ parsing
    def parse(self):
        for f in self.files:
            self.asts[f] = A.dump_ast(f, include_dirs=self.include_dirs + [os.path.dirname(f)], defines=self.defines,
                                      extra_args=self.extra_args, lang="c++", std=self.std or "c++17")
        self.prog.pps = run_prepass(self.asts)
        for f, ast in self.asts.items():
            self.collect(f, ast)
        self.finish_collection()

    def is_project(self, n) -> tuple:
        f, line, _ = A.loc_of(n)
        if f is None:
            f, line, _ = A.loc_of(n, "range")
        system = f is None or not self.prog.is_project_file(os.path.abspath(f))
        return (os.path.abspath(f) if f else "<builtin>"), line, system

    # ------------------------------------------------------------------ collection
    def collect(self, tu_file, ast):
        self.cur_tu = tu_file
        self.walk_decls(ast.get("inner", []), tu_file)

    def walk_decls(self, nodes, tu):
        for n in nodes:
            k = n.get("kind")
            if k in ("NamespaceDecl", "LinkageSpecDecl", "ExportDecl"):
                if (n.get("name") or "").startswith("__") or n.get("_qname", "").startswith("std"):
                    # std / implementation namespaces: only C-style function declarations matter
                    self.collect_system_decls(n)
                    continue
                self.walk_decls(_inner(n), tu)
            elif k == "ClassTemplateDecl":
                for c in _inner(n):
                    if c.get("kind") == "ClassTemplateSpecializationDecl":
                        self.collect_class(c, tu)
            elif k == "ClassTemplateSpecializationDecl":
                self.collect_class(n, tu)
            elif k in ("CXXRecordDecl", "RecordDecl"):
                self.collect_class(n, tu)
            elif k == "FunctionTemplateDecl":
                for c in _inner(n):
                    if c.get("kind") in ("FunctionDecl", "CXXMethodDecl", "CXXConstructorDecl") and any(
                            x.get("kind") == "TemplateArgument" for x in _inner(c)):
                        self.collect_func(c, tu)
            elif k in ("FunctionDecl",):
                self.collect_func(n, tu)
            elif k in ("CXXMethodDecl", "CXXConstructorDecl", "CXXDestructorDecl", "CXXConversionDecl"):
                self.collect_out_of_line(n, tu)
            elif k == "VarDecl":
                self.collect_global(n, tu)
            elif k in ("TypedefDecl", "TypeAliasDecl"):
                self.collect_cpp_typedef(n)
            elif k == "EnumDecl":
                self.collect_cpp_enum(n)

    def collect_system_decls(self, n):
        for c in _inner(n):
            if c.get("kind") in ("NamespaceDecl", "LinkageSpecDecl"):
                self.collect_system_decls(c)
            elif c.get("kind") in ("TypedefDecl", "TypeAliasDecl") and c.get("_qname", "").count("::") <= 1:
                # std::size_t, std::uint8_t, ... (std:: class members / templates are not needed)
                self.collect_cpp_typedef(c)

    def collect_cpp_typedef(self, n):
        q = n.get("_qname") or n.get("name")
        if not q:
            return
        under = CT.parse(n["type"]["qualType"])
        if isinstance(under, T.Named) and canon(under.name) in (canon(q), n.get("name")):
            # the pre-pass qualified the typedef's own spelling to itself: use the aliased type node
            for c in _inner(n):
                t = c.get("type", {})
                if t.get("qualType") and canon(t["qualType"]) not in (canon(q), n.get("name")):
                    under = CT.parse(t.get("desugaredQualType") or t["qualType"])
                    break
            else:
                return
        if isinstance(under, T.Named) and canon(under.name) == canon(q):
            return
        self.prog.env.typedefs.setdefault(canon(q), under)

    def collect_cpp_enum(self, n):
        prog = self.prog
        q = canon(n.get("_qname") or n.get("name") or "")
        f, line, system = self.is_project(n)
        if not q:
            q = T.anon_key_for(n.get("loc", {}).get("file"), n.get("loc", {}).get("line"), n.get("loc", {}).get("col"))
        if q in prog.enums:
            return
        consts = []
        val = -1
        scoped = bool(n.get("scopedEnumTag"))
        for c in _inner(n):
            if c.get("kind") != "EnumConstantDecl":
                continue
            v = None
            for x in walk(c):
                if x is c:
                    continue
                if "value" in x and x.get("kind") in ("ConstantExpr", "IntegerLiteral"):
                    v = int(x["value"])
                    break
            if v is None and _inner(c):
                v = self.const_eval(_inner(c)[0], consts)
            val = v if v is not None else val + 1
            consts.append((c["name"], val))
            cq = canon(c.get("_qname") or c["name"])
            prog.enum_const_names[cq] = ident(mangle(cq))
            prog.enum_consts[c["name"]] = (val, q)
        prog.enums[q] = consts
        prog.enum_order.append((q, f, line, system))
        fixed = n.get("fixedUnderlyingType")
        if fixed:
            prog.env.enum_underlying[q] = prog.env.mojo(CT.parse(fixed["qualType"]))
        elif any(v > 0x7FFFFFFF for _, v in consts):
            prog.env.enum_underlying[q] = "UInt32"
        else:
            prog.env.enum_underlying[q] = "Int32"
        prog.env.typedefs[q] = T.Enum(q)
        if not system and n.get("name"):
            prog.env.project_enums.add(q)

    def collect_class(self, n, tu, lambda_node=None):
        if not n.get("completeDefinition") or n.get("isImplicit") and lambda_node is None:
            return
        prog = self.prog
        f, line, system = self.is_project(n)
        if lambda_node is not None:
            lt = lambda_node["type"]["qualType"]
            key = CT.parse(lt).name if isinstance(CT.parse(lt), T.Named) else None
            if key is None:
                return
        else:
            key = canon(n.get("_qname") or "")
            if not key:
                return
        if ("struct", key) in prog.records:
            return
        if system:
            if key.startswith("std::") or key.startswith("__") or "::__" in key:
                return
        kind = "union" if n.get("tagUsed") == "union" else "struct"
        dd = n.get("definitionData", {})
        info = CppRecordInfo(kind, key, "", [], f, line, n, system, qname=key, tu=tu)
        info.is_lambda = lambda_node is not None
        info.aggregate = bool(dd.get("isAggregate"))
        dc = dd.get("defaultCtor", {})
        info.has_default_ctor = bool(dc.get("exists")) and not dc.get("deleted")
        if kind == "union" or not system and False:
            pass
        for b in n.get("bases") or []:
            bt = b.get("type", {})
            bq = canon(bt.get("desugaredQualType") or bt.get("qualType"))
            if b.get("isVirtual"):
                info.notes.append("virtual inheritance")
            info.bases.append(bq)
        mojo_name = self.unique_record_name("Lambda_" + key[5:] if lambda_node is not None and key.startswith("anon_") else key)
        info.mojo_name = mojo_name
        prog.env.record_names[(kind, key)] = mojo_name
        prog.env.typedefs[key] = T.Record(kind, key)
        prog.records[(kind, key)] = info
        prog.record_order.append((kind, key))
        self.record_by_id[n["id"]] = (kind, key)
        anon_i = 0
        for c in _inner(n):
            ck = c.get("kind")
            if ck == "FieldDecl":
                fname = c.get("name")
                if not fname:
                    fname = f"_anon{anon_i}"
                    anon_i += 1
                bw = None
                if c.get("isBitfield"):
                    bw = 0
                    for x in walk(c):
                        if x.get("kind") in ("ConstantExpr", "IntegerLiteral") and "value" in x:
                            bw = int(x["value"])
                            break
                ft = CT.parse(c["type"]["qualType"])
                fi = FieldInfo(fname, ident(fname), ft, bw, c["id"])
                fi.default_init = _inner(c)[0] if (c.get("hasInClassInitializer") and _inner(c)) else None
                if isinstance(ft, T.Array) and ft.size is None:
                    fi.flexible = True
                prog.field_names[c["id"]] = fi.mojo_name
                info.fields.append(fi)
            elif ck in ("CXXRecordDecl", "RecordDecl", "ClassTemplateSpecializationDecl") and not c.get("isImplicit"):
                self.collect_class(c, tu)
            elif ck == "ClassTemplateDecl":
                for s in _inner(c):
                    if s.get("kind") == "ClassTemplateSpecializationDecl":
                        self.collect_class(s, tu)
            elif ck in ("CXXMethodDecl", "CXXConstructorDecl", "CXXDestructorDecl", "CXXConversionDecl"):
                self.collect_method(c, info, tu)
            elif ck == "FunctionTemplateDecl":
                for s in _inner(c):
                    if s.get("kind") in ("CXXMethodDecl", "CXXConstructorDecl", "CXXConversionDecl") and any(
                            x.get("kind") == "TemplateArgument" for x in _inner(s)):
                        self.collect_method(s, info, tu)
            elif ck == "VarDecl":
                self.collect_global(c, tu, member_of=info)
            elif ck == "EnumDecl":
                self.collect_cpp_enum(c)
            elif ck in ("TypedefDecl", "TypeAliasDecl"):
                self.collect_cpp_typedef(c)
            elif ck == "FriendDecl":
                for s in _inner(c):
                    if s.get("kind") == "FunctionDecl":
                        self.collect_func(s, tu)
        if lambda_node is not None:
            self.setup_lambda(info, lambda_node)
        if not info.is_lambda:
            calls = [m for m in info.methods if m.name == "operator()" and not m.implicit]
            if len(calls) == 1:
                ft = prog.env.resolve(calls[0].ctype)
                if isinstance(ft, T.Func) and len(ft.params) == 2 and prog.env.is_bool(ft.ret):
                    a, b = strip_ref(ft.params[0]), strip_ref(ft.params[1])
                    if canon(str(a)) == canon(str(b)):
                        info.sortable = True
                        info.sort_elem = a
        return info

    def unique_record_name(self, key):
        base = ident(mangle(key))
        used = {r.mojo_name for r in self.prog.records.values()}
        name, i = base, 1
        while name in used or name in D.CRT_NAMES or name in CPPRT_NAMES:
            name = f"{base}_{i}"
            i += 1
        return name

    def has_body(self, n):
        return any(c.get("kind") == "CompoundStmt" for c in _inner(n)) or (
            n.get("kind") == "CXXConstructorDecl" and any(c.get("kind") == "CXXCtorInitializer" for c in _inner(n))
            and not n.get("isImplicit"))

    def collect_method(self, n, info, tu):
        prog = self.prog
        m = n.get("mangledName")
        k = n.get("kind")
        if m is None:
            return
        if n.get("explicitlyDeleted"):
            if k == "CXXConstructorDecl" and info.ctor_kind(_func_type_text(n)) == "copy":
                info.copyable = False
            if k == "CXXConstructorDecl" and not [p for p in _inner(n) if p.get("kind") == "ParmVarDecl"]:
                info.has_default_ctor = False
            return
        if m in prog.methods:
            mi = prog.methods[m]
            if not self.has_body(mi.node) and self.has_body(n):
                mi.node = n
                mi.tu = tu
            return
        f, line, system = self.is_project(n)
        kind = {"CXXConstructorDecl": "ctor", "CXXDestructorDecl": "dtor", "CXXConversionDecl": "conv"}.get(k, "method")
        if kind == "method" and n.get("storageClass") == "static":
            kind = "static"
        mi = MethodInfo(n.get("name", ""), "", n, f, line or 0, "_types", False, CT.parse(n["type"]["qualType"]),
                        tu=tu, qname=n.get("_qname", ""), record=info.key, kind=kind, const=_is_const_method(n),
                        virtual=bool(n.get("virtual")), pure=bool(n.get("pure")), implicit=bool(n.get("isImplicit")))
        prog.methods[m] = mi
        info.methods.append(mi)
        if kind == "ctor":
            info.ctor_by_type[_func_type_text(n)] = mi
            if not [p for p in _inner(n) if p.get("kind") == "ParmVarDecl"] and not mi.implicit:
                info.user_default_ctor = True
        if kind == "dtor" and not mi.implicit:
            info.user_dtor = mi

    def collect_out_of_line(self, n, tu):
        m = n.get("mangledName")
        if not m or not self.has_body(n):
            return
        mi = self.prog.methods.get(m)
        if mi is None:
            return
        if not self.has_body(mi.node):
            mi.node = n
            mi.tu = tu
            f, line, _ = self.is_project(n)
            mi.file, mi.line = f, line or 0

    def collect_func(self, n, tu):
        prog = self.prog
        if n.get("kind") != "FunctionDecl":
            return self.collect_out_of_line(n, tu)
        name = n["name"]
        f, line, system = self.is_project(n)
        q = canon(n.get("_qname") or name)
        if not self.has_body(n) or system:
            if not q.startswith("std::") and "::" not in q:
                if name not in prog.func_decls or any(p.get("name") for p in _inner(n) if p.get("kind") == "ParmVarDecl"):
                    prog.func_decls.setdefault(name, n)
            return
        m = n.get("mangledName") or name
        if m in prog.funcs:
            return
        module = self.module_for(f)
        mi = MethodInfo(name, "", n, f, line or 0, module, n.get("storageClass") == "static",
                        CT.parse(n["type"]["qualType"]), tu=tu, qname=q, kind="func", inline=bool(n.get("inline")))
        prog.funcs[m] = mi
        prog.modules.setdefault(module, []).append(mi)
        prog.func_decls.setdefault(name, n)

    def collect_static_locals(self):
        prog = self.prog
        for fi in list(prog.funcs.values()) + list(prog.methods.values()):
            q = fi.qname or fi.name
            for x in walk(fi.node):
                if x.get("kind") == "VarDecl" and x.get("storageClass") == "static" and ("static", x["id"]) not in prog.globals:
                    fld = self.unique_global_field(f"{mangle(q)}_{x.get('name')}")
                    g = GlobalInfo(x["name"], fld, x, CT.parse(x["type"]["qualType"]), fi.file, fi.module, True, func_static_of=q)
                    prog.globals[("static", x["id"])] = g
                    prog.global_by_id[x["id"]] = g

    def collect_global(self, n, tu, member_of=None):
        prog = self.prog
        f, line, system = self.is_project(n)
        if system and member_of is None:
            return
        q = canon(n.get("_qname") or n["name"])
        pdc = n.get("parentDeclContextId")
        is_member = member_of is not None or (pdc is not None and any(r.node.get("id") == pdc for r in prog.records.values() if isinstance(r, CppRecordInfo)))
        sc = n.get("storageClass")
        has_init = bool(n.get("init"))
        if sc == "extern" and not has_init:
            return
        key = ("member", q) if is_member else (("static", self.module_for(f), q) if sc == "static" else ("ext", q))
        if key in prog.globals:
            g = prog.globals[key]
            prog.global_by_id[n["id"]] = g
            if has_init and not g.node.get("init"):
                g.node = n
                g.ctype = CT.parse(n["type"]["qualType"])
            return
        fld = self.unique_global_field(mangle(q))
        g = GlobalInfo(q, fld, n, CT.parse(n["type"]["qualType"]), f, self.module_for(f), sc == "static")
        prog.globals[key] = g
        prog.global_by_id[n["id"]] = g

    # ------------------------------------------------------------------ lambdas
    def collect_lambdas(self):
        """Closure classes of every lambda in a translated body."""
        bodies = [mi.node for mi in list(self.prog.funcs.values()) + list(self.prog.methods.values())]
        seen = set()
        while bodies:
            b = bodies.pop()
            for x in walk(b):
                if x.get("kind") == "LambdaExpr" and x.get("id") not in seen:
                    seen.add(x.get("id"))
                    rec_node = _inner(x)[0]
                    tu = next((mi.tu for mi in list(self.prog.funcs.values()) + list(self.prog.methods.values()) if mi.node is b), self.cur_tu)
                    info = self.collect_class(rec_node, tu, lambda_node=x)
                    if info is not None:
                        bodies += [mi.node for mi in info.methods]

    def setup_lambda(self, info, lam):
        prog = self.prog
        rec_node = _inner(lam)[0]
        caps = _inner(lam)[1:-1]
        fields = [c for c in _inner(rec_node) if c.get("kind") == "FieldDecl"]
        info.fields = []
        info.aggregate = False
        info.has_default_ctor = False
        if len(fields) != len(caps):
            info.lambda_unsupported = "lambda with init-captures / packs"
        used = set()
        # names of init-captures, from the capture list text
        init_names = {}
        txt = self.src.snippet(lam, info.file) if info.file else ""
        if txt.startswith("["):
            depth, cur, items = 0, "", []
            for ch in txt[1:]:
                if ch in "([{<":
                    depth += 1
                elif ch in ")]}>":
                    if depth == 0:
                        items.append(cur)
                        break
                    depth -= 1
                if ch == "," and depth == 0:
                    items.append(cur)
                    cur = ""
                else:
                    cur += ch
            items = [i.strip() for i in items if i.strip() and i.strip() not in ("=", "&")]
            for i, it in enumerate(items):
                m = re.match(r"^&?\s*([A-Za-z_]\w*)\s*[=({]", it)
                if m:
                    init_names[i] = m.group(1)
        body_refs = {}
        declared = {x.get("id") for x in walk(_inner(lam)[-1]) if x.get("kind") == "VarDecl"}
        for m in _inner(rec_node):
            if m.get("kind") == "CXXMethodDecl":
                declared |= {p.get("id") for p in _inner(m) if p.get("kind") == "ParmVarDecl"}
        for x in walk(_inner(lam)[-1]):
            if x.get("kind") == "DeclRefExpr" and x.get("referencedDecl", {}).get("kind") == "VarDecl":
                rd = x.get("referencedDecl", {})
                if rd.get("id") not in declared:
                    body_refs.setdefault(rd.get("name"), rd.get("id"))
        for fdecl, ce in zip(fields, caps):
            ft = CT.parse(fdecl["type"]["qualType"])
            core = _strip_temps(ce)
            while core.get("kind") == "ImplicitCastExpr" and core.get("castKind") in ("LValueToRValue", "NoOp"):
                core = _inner(core)[0]
            if core.get("kind") == "CXXThisExpr":
                info.captures_this = True
                rt = CT.parse(core["type"]["qualType"])
                info.captures.append(("_this", False, None, rt))
                info.fields.append(FieldInfo("_this", "_this", rt, None, fdecl["id"]))
                continue
            if core.get("kind") != "DeclRefExpr" or init_names.get(len(info.captures)):
                # C++14 init-capture `[n = expr]`: the body refers to a hidden VarDecl `n`
                nm0 = init_names.get(len(info.captures))
                if not nm0:
                    info.lambda_unsupported = "lambda capture of an expression"
                    continue
                vid = body_refs.get(nm0)
                if vid is None:
                    info.lambda_unsupported = "lambda init-capture not found in the body"
                    continue
                nm = ident(nm0)
                used.add(nm)
                byref = isinstance(ft, Ref)
                ct = strip_ref(ft)
                info.captures.append((nm, byref, vid, ct))
                info.capture_of[vid] = (nm, byref)
                info.init_capture_exprs[len(info.captures) - 1] = ce
                info.fields.append(FieldInfo(nm, nm, T.Pointer(ct) if byref else ct, None, fdecl["id"]))
                continue
            rd = core.get("referencedDecl", {})
            nm = ident(rd.get("name") or "cap")
            while nm in used:
                nm += "_"
            used.add(nm)
            byref = isinstance(ft, Ref)
            ct = strip_ref(ft)
            if not byref and self.prog.env.is_array(ct):
                info.lambda_unsupported = "lambda capturing an array by value"
            info.captures.append((nm, byref, rd.get("id"), ct))
            info.capture_of[rd.get("id")] = (nm, byref)
            info.fields.append(FieldInfo(nm, nm, T.Pointer(ct) if byref else ct, None, fdecl["id"]))
        calls = [m for m in info.methods if m.name == "operator()"]
        for m in calls:
            m.mojo_name = "__call__"
        if len(calls) == 1:
            ft = prog.env.resolve(calls[0].ctype)
            if isinstance(ft, T.Func) and len(ft.params) == 2 and prog.env.is_bool(ft.ret):
                a, b = strip_ref(ft.params[0]), strip_ref(ft.params[1])
                if canon(prog.env.mojo(a)) == canon(prog.env.mojo(b)):
                    info.sortable = True
                    info.sort_elem = a

    # ------------------------------------------------------------------ program-wide analysis
    def finish_collection(self):
        self.collect_lambdas()
        self.collect_static_locals()
        super().finish_collection()
        prog = self.prog
        cpp_recs = [r for r in prog.records.values() if isinstance(r, CppRecordInfo)]
        # method names
        for r in cpp_recs:
            self.name_methods(r)
            for m in r.methods:
                if getattr(m, "alias_of", None) is not None:
                    m.mojo_name = m.alias_of.mojo_name
        self.name_functions()
        # topological order (bases first)
        order, seen = [], set()

        def visit(r):
            if r.key in seen:
                return
            seen.add(r.key)
            for b in r.bases:
                br = prog.records.get(("struct", b))
                if br is not None:
                    visit(br)
            order.append(r)

        for r in cpp_recs:
            visit(r)
        for r in order:
            self.layout_vtable(r)
        for r in order:
            self.dtor_needs(r)
        for r in order:
            r.stub_reason = "; ".join(self.record_problems(r)) or None
        # classes whose methods leak `this` (pass / store it) or are polymorphic live in heap memory
        for r in order:
            for m in r.methods:
                for x in walk(m.node):
                    if x.get("kind") == "CXXThisExpr":
                        r.leaks_this = r.leaks_this or self.this_escapes(m.node, x)
            r.needs_heap = r.polymorphic or r.leaks_this or any(
                prog.records.get(("struct", b)) is not None and prog.records[("struct", b)].needs_heap for b in r.bases)
        self.compute_raises()
        reserved = _GLOBAL_NAME_CACHE.setdefault(id(prog), set())
        reserved |= CPPRT_NAMES
        reserved |= {r.mojo_name for r in cpp_recs}
        reserved |= set(prog.enum_const_names.values())
        reserved |= {mi.mojo_name for mi in prog.funcs.values()}

    def this_escapes(self, body, this_node) -> bool:
        """`this` used other than as the base of `this->member` / `this->method()`."""
        parents = {}
        for x in walk(body):
            for c in _inner(x):
                if isinstance(c, dict):
                    parents[id(c)] = x
        p = parents.get(id(this_node))
        cur = this_node
        while p is not None and p.get("kind") == "ImplicitCastExpr" and p.get("castKind") in ("UncheckedDerivedToBase", "DerivedToBase", "NoOp"):
            cur, p = p, parents.get(id(p))
        if p is None:
            return False
        if p.get("kind") == "MemberExpr" and p.get("isArrow"):
            return False
        if p.get("kind") == "UnaryOperator" and p.get("opcode") == "*":
            return False  # `*this` is the object itself (Mojo `self`), not a pointer value
        return True

    def merge_const_pairs(self, r):
        """`T& f(args)` + `T f(args) const` (or `const T& f(args) const`): Mojo cannot overload
        on the mutability of self, so the non-const accessor is emitted once with `ref self`
        and calls of the const one use it too."""
        by_key = {}
        for m in r.methods:
            if m.kind != "method" or m.implicit:
                continue
            by_key.setdefault((m.name, _param_key(m.node)), []).append(m)
        for (name, pk), ms in by_key.items():
            if len(ms) != 2:
                continue
            c = [m for m in ms if m.const]
            nc = [m for m in ms if not m.const]
            if len(c) != 1 or len(nc) != 1:
                continue
            ft = self.prog.env.resolve(nc[0].ctype)
            if not (isinstance(ft, T.Func) and isinstance(ft.ret, Ref)):
                continue
            nc[0].ref_self = True
            c[0].alias_of = nc[0]

    def name_methods(self, r):
        self.merge_const_pairs(r)
        for m in r.methods:
            if getattr(m, "alias_of", None) is not None:
                m.skip_emit = True
        groups = {}
        for m in r.methods:
            if m.mojo_name:
                continue
            if m.kind == "ctor":
                m.mojo_name = "__init__"
                continue
            if m.kind == "dtor":
                m.mojo_name = "__deinit__"
                continue
            nparams = len([p for p in _inner(m.node) if p.get("kind") == "ParmVarDecl"])
            if m.name in OPERATOR_NAMES or m.name in UNARY_OPERATOR_NAMES:
                if nparams == 0 and m.name in UNARY_OPERATOR_NAMES:
                    m.mojo_name = UNARY_OPERATOR_NAMES[m.name]
                elif m.name in ("operator++", "operator--") and nparams == 1:
                    m.mojo_name = OPERATOR_NAMES[m.name].replace("op_", "op_post")
                else:
                    m.mojo_name = OPERATOR_NAMES.get(m.name) or UNARY_OPERATOR_NAMES[m.name]
                continue
            if m.kind == "conv":
                m.mojo_name = "op_to_" + mangle(m.name.replace("operator ", ""))
                if m.name == "operator bool":
                    m.mojo_name = "__bool__"
                continue
            base = ident(mangle(m.name))
            if base in ("copy", "_zero"):
                base += "_"
            groups.setdefault(base, []).append(m)
        for base in list(groups):
            groups[base] = [m for m in groups[base] if not getattr(m, "skip_emit", False)]
        field_names = {f.mojo_name for f in r.fields}
        for base, ms in groups.items():
            if not ms:
                continue
            nm = base + "_" if base in field_names else base
            if len(ms) == 1:
                ms[0].mojo_name = nm
            else:
                for m in ms:
                    m.mojo_name = nm + "_" + self.overload_suffix(m)
                self.dedupe([m for m in ms])

    def overload_suffix(self, m) -> str:
        targs = [x for x in _inner(m.node) if x.get("kind") == "TemplateArgument"]
        if targs:
            from .prepass import template_args_text
            s = mangle(template_args_text(m.node))
        else:
            ft = self.prog.env.resolve(m.ctype)
            ps = ft.params if isinstance(ft, T.Func) else []
            s = "_".join(mangle(self.type_tag(p)) for p in ps) or "v"
        if m.const and m.kind == "method":
            s += "_c"
        return s

    def type_tag(self, t) -> str:
        if isinstance(t, Ref):
            return ("c" if t.to.const else "") + self.type_tag(t.to) + "_r"
        if isinstance(t, T.Pointer):
            return self.type_tag(t.to) + "_p"
        if isinstance(t, T.Builtin):
            return t.name.replace(" ", "")
        if isinstance(t, T.Named):
            return t.name.split("::")[-1]
        return type(t).__name__

    def dedupe(self, ms):
        seen = {}
        for m in ms:
            if m.mojo_name in seen:
                seen[m.mojo_name] += 1
                m.mojo_name = f"{m.mojo_name}_{seen[m.mojo_name]}"
            else:
                seen[m.mojo_name] = 0

    def name_functions(self):
        prog = self.prog
        groups = {}
        for m, fi in prog.funcs.items():
            if fi.qname == "main":
                fi.mojo_name = "c_main"
                continue
            if fi.name.startswith("operator"):
                op = OPERATOR_NAMES.get(fi.name) or UNARY_OPERATOR_NAMES.get(fi.name) or "op_" + mangle(fi.name[8:])
                base = "op" + op.strip("_").replace("op_", "_") if op.startswith("__") else op
                scope = fi.qname.rsplit("::", 1)[0] if "::" in fi.qname else ""
                base = (mangle(scope) + "_" if scope else "") + base
            else:
                base = ident(mangle(fi.qname))
            if base in D.CRT_NAMES or base in CPPRT_NAMES or base in T.MOJO_RESERVED:
                base += "_"
            groups.setdefault(base, []).append(fi)
        rec_names = {r.mojo_name for r in prog.records.values()}
        for base, fs in groups.items():
            b = base + "_fn" if base in rec_names else base
            if len(fs) == 1:
                fs[0].mojo_name = b
            else:
                for fi in fs:
                    fi.mojo_name = b + "_" + self.overload_suffix(fi)
                self.dedupe(fs)

    def method_sig_key(self, m) -> str:
        return f"{m.name}{_param_key(m.node)}{' const' if m.const else ''}"

    def layout_vtable(self, r):
        prog = self.prog
        base = prog.records.get(("struct", r.bases[0])) if r.bases else None
        if len(r.bases) > 1:
            r.notes.append("multiple inheritance")
        has_virtual = any(m.virtual for m in r.methods)
        r.polymorphic = has_virtual or bool(base is not None and base.polymorphic)
        if not r.polymorphic:
            return
        if len(r.bases) > 1:
            return
        r.vroot = base.vroot if base is not None and base.polymorphic else r.key
        inherited = list(base.all_slots) if base is not None and base.polymorphic else []
        base_sigs = {}
        cur = base
        while cur is not None and cur.polymorphic:
            for m in cur.methods:
                if m.vslot:
                    base_sigs.setdefault(self.method_sig_key(m), (m.vslot_owner, m.vslot))
            cur = prog.records.get(("struct", cur.bases[0])) if cur.bases else None
        own = []
        for m in r.methods:
            if m.kind not in ("method", "conv"):
                continue
            sk = self.method_sig_key(m)
            if sk in base_sigs:
                m.virtual = True
                m.vslot_owner, m.vslot = base_sigs[sk]
            elif m.virtual:
                m.vslot_owner = r.key
                m.vslot = m.mojo_name
                own.append((m.mojo_name, m))
        r.vslots = own
        r.all_slots = inherited + [(r.key, nm) for nm, _ in own]
        # final overriders
        r.final = dict(base.final) if base is not None and base.polymorphic else {}
        for m in r.methods:
            if m.vslot:
                r.final[(m.vslot_owner, m.vslot)] = None if m.pure else m
        # virtual destructor
        if base is not None and base.virtual_dtor_owner:
            r.virtual_dtor_owner = base.virtual_dtor_owner
        elif any(m.kind == "dtor" and m.virtual for m in r.methods):
            r.virtual_dtor_owner = r.key

    def dtor_needs(self, r):
        prog = self.prog
        need = r.user_dtor is not None
        for b in r.bases:
            br = prog.records.get(("struct", b))
            need |= bool(br is not None and getattr(br, "needs_dtor", False))
        for f in r.fields:
            fr = self.rec_of(f.ctype)
            need |= bool(fr is not None and getattr(fr, "needs_dtor", False))
        r.needs_dtor = need
        heap = False
        for f in r.fields:
            fr = self.rec_of(f.ctype)
            heap |= bool(fr is not None and (getattr(fr, "owns_heap", False) or getattr(fr, "needs_dtor", False)))
            heap |= any(self.prog.env.is_std(f.ctype, k) for k in ("string", "vector", "unique_ptr"))
        for b in r.bases:
            br = prog.records.get(("struct", b))
            heap |= bool(br is not None and getattr(br, "owns_heap", False))
        r.owns_heap = heap
        user_copy = any(c.kind == "ctor" and not c.implicit and r.ctor_kind(t) == "copy" for t, c in r.ctor_by_type.items())
        r.custom_assign = (need or user_copy) and not r.is_lambda
        for f in r.fields:
            fr = self.rec_of(f.ctype)
            if fr is not None and not getattr(fr, "copyable", True):
                r.copyable = False
            if self.prog.env.is_std(f.ctype, "unique_ptr"):
                r.copyable = False
        for b in r.bases:
            br = prog.records.get(("struct", b))
            if br is not None and not br.copyable:
                r.copyable = False

    def rec_of(self, t):
        r = self.prog.env.resolve(strip_ref(t))
        if isinstance(r, T.Record):
            return self.prog.records.get((r.kind, r.name))
        if isinstance(r, T.Array):
            return self.rec_of(r.elem)
        return None

    def compute_raises(self):
        """Functions that may let a C++ exception escape become Mojo `raises` functions."""
        prog = self.prog
        allf = {}
        for k, fi in list(prog.funcs.items()) + list(prog.methods.items()):
            allf[k] = fi
        calls = {}
        direct = set()

        def handler_catches_all(tryn):
            return any(not (_inner(h) and _inner(h)[0].get("kind") == "VarDecl") for h in _inner(tryn)[1:])

        for k, fi in allf.items():
            out = set()
            pp = prog.pps.get(fi.tu)

            def scan(n, absorbed):
                kind = n.get("kind")
                if kind == "CXXTryStmt":
                    ab = absorbed or handler_catches_all(n)
                    scan(_inner(n)[0], ab)
                    for h in _inner(n)[1:]:
                        scan(h, absorbed)
                    return
                if kind == "CXXThrowExpr" and not absorbed:
                    direct.add(k)
                ref = None
                if kind == "DeclRefExpr" and n.get("referencedDecl", {}).get("kind") in ("FunctionDecl", "CXXMethodDecl"):
                    ref = n["referencedDecl"].get("id")
                elif kind == "MemberExpr":
                    ref = n.get("referencedMemberDecl")
                if ref is not None and not absorbed and pp is not None:
                    d = pp.index.get(ref)
                    if d is not None and d.get("mangledName"):
                        out.add(d["mangledName"])
                if kind in ("CXXConstructExpr", "CXXTemporaryObjectExpr") and not absorbed:
                    rec = self.rec_of(CT.parse(n["type"]["qualType"]))
                    if rec is not None and isinstance(rec, CppRecordInfo):
                        c = rec.ctor_by_type.get(canon(n.get("ctorType", {}).get("qualType", "")))
                        if c is not None:
                            out.add(c.node.get("mangledName"))
                for c in _inner(n):
                    if isinstance(c, dict) and c:
                        scan(c, absorbed)

            body = next((c for c in _inner(fi.node) if c.get("kind") == "CompoundStmt"), None)
            for c in _inner(fi.node):
                if c.get("kind") in ("CompoundStmt", "CXXCtorInitializer"):
                    scan(c, False)
            calls[k] = out
        raising = set(direct)
        changed = True
        while changed:
            changed = False
            for k, out in calls.items():
                if k in raising:
                    continue
                if out & raising:
                    raising.add(k)
                    changed = True
            # virtual: a slot raises if any overrider raises; callers of the slot then raise
            for r in prog.records.values():
                if not isinstance(r, CppRecordInfo):
                    continue
                for m in r.methods:
                    if m.vslot and m.node.get("mangledName") in raising:
                        for r2 in prog.records.values():
                            if isinstance(r2, CppRecordInfo):
                                for m2 in r2.methods:
                                    if m2.vslot == m.vslot and m2.vslot_owner == m.vslot_owner and m2.node.get("mangledName") not in raising:
                                        raising.add(m2.node.get("mangledName"))
                                        changed = True
        for k in raising:
            fi = allf.get(k)
            if fi is not None:
                fi.raises = fi.kind != "dtor"

    # ------------------------------------------------------------------ signatures
    def signature(self, fi, fl, params, mutated, slots):
        env = self.prog.env
        ft = env.resolve(fi.ctype)
        is_method = isinstance(fi, MethodInfo) and fi.record is not None
        ps, pre = [], []
        for i, p in enumerate(params):
            pname = p.get("name") or f"_p{i}"
            pt = CT.parse(p["type"]["qualType"])
            if is_method and fi.kind == "ctor" and self.cur_ctor_kind == "copy" and i == 0:
                nm = "copy"
                fl.used_names.add(nm)
            else:
                nm = fl.fresh(pname)
            fl.names[p["id"]] = nm
            fl.var_types[p["id"]] = pt
            if isinstance(pt, Ref):
                inner = pt.to
                mt = env.mojo(inner)
                if is_method and fi.kind == "ctor" and self.cur_ctor_kind == "copy" and i == 0:
                    ps.append(f"*, copy: {mt}")
                elif env.is_std(inner, "ostream"):
                    ps.append(f"{nm}: {mt}")
                elif pt.rvalue:
                    ps.append(f"var {nm}: {mt}")
                elif inner.const:
                    ps.append(f"{nm}: {mt}")
                else:
                    ps.append(f"mut {nm}: {mt}")
                continue
            mt = env.mojo(pt)
            if env.is_array(pt):
                mt = f"CPtr[{env.mojo(env.pointee(pt))}]"
            if p["id"] in slots:
                arg = fl.fresh(pname + "_arg")
                ps.append(f"{arg}: {mt}")
                pre.append(f"var {nm} = ss_alloc[{mt}](_ss, 1)")
                pre.append(f"cpp_init_at({nm}, {arg})")
            elif p["id"] in mutated:
                ps.append(f"var {nm}: {mt}")
            else:
                ps.append(f"{nm}: {mt}")
        if isinstance(ft, T.Func) and ft.variadic:
            raise Unsupported("variadic function definition")
        raises = " raises" if getattr(fi, "raises", False) else ""
        ret = ""
        rt = ft.ret if isinstance(ft, T.Func) else T.Builtin("void")
        if isinstance(rt, Ref) and env.is_std(rt.to, "ostream"):
            ret = f" -> {env.mojo(rt.to)}"
        elif isinstance(rt, Ref):
            origin = self.ref_origin(fi, fl)
            fi.ref_origin = origin
            ret = f" -> ref[{origin}] {env.mojo(rt.to)}"
        elif isinstance(ft, T.Func) and not env.is_void(rt):
            ret = f" -> {env.mojo(rt)}"
        if not is_method:
            return f"def {fi.mojo_name}({', '.join(ps)}){raises}{ret}:", pre
        if fi.kind == "static":
            return f"@staticmethod\ndef {fi.mojo_name}({', '.join(ps)}){raises}{ret}:", pre
        if fi.kind == "ctor":
            pre = self.ctor_prologue(fi, fl) + pre
            return f"def __init__({', '.join(['out self'] + ps)}){raises}:", pre
        if fi.kind == "dtor":
            return "def __deinit__(deinit self):", pre
        rec = self.prog.records[("struct", fi.record)]
        selfp = "self" if fi.const else "mut self"
        if getattr(fi, "ref_self", False):
            selfp = "ref self"
        if rec.is_lambda and fi.const:
            selfp = "self"
        return f"def {fi.mojo_name}({', '.join([selfp] + ps)}){raises}{ret}:", pre

    def ref_origin(self, fi, fl) -> str:
        body = next((c for c in _inner(fi.node) if c.get("kind") == "CompoundStmt"), None)
        if body is None:
            raise Unsupported("reference return without a body")
        roots = set()
        params = {p["id"]: p for p in _inner(fi.node) if p.get("kind") == "ParmVarDecl"}

        def root_of(e):
            e = _strip_temps(e)
            k = e.get("kind")
            if k == "ConditionalOperator":
                root_of(_inner(e)[1])
                root_of(_inner(e)[2])
                return
            if k == "ParenExpr" or (k == "ImplicitCastExpr" and e.get("castKind") in ("NoOp", "UncheckedDerivedToBase", "DerivedToBase")):
                return root_of(_inner(e)[0])
            if k == "UnaryOperator" and e.get("opcode") == "*":
                sub = _inner(e)[0]
                while sub.get("kind") == "ImplicitCastExpr" and sub.get("castKind") in ("NoOp", "UncheckedDerivedToBase", "DerivedToBase"):
                    sub = _inner(sub)[0]
                if sub.get("kind") == "CXXThisExpr":
                    roots.add("self")
                    return
                roots.add("MutUntrackedOrigin")
                return
            if k == "MemberExpr":
                base = _inner(e)[0]
                b = base
                while b.get("kind") == "ImplicitCastExpr" and b.get("castKind") in ("NoOp", "UncheckedDerivedToBase", "DerivedToBase", "LValueToRValue"):
                    b = _inner(b)[0]
                if e.get("isArrow") and b.get("kind") == "CXXThisExpr":
                    roots.add("self")  # refine below
                    return
                if not e.get("isArrow"):
                    return root_of(base)
                roots.add("MutUntrackedOrigin")
                return
            if k == "DeclRefExpr":
                rd = e.get("referencedDecl", {})
                if rd.get("id") in params and isinstance(CT.parse(rd.get("type", {}).get("qualType", "int")), Ref):
                    pt = CT.parse(rd.get("type", {}).get("qualType", "int")).to
                    if self.rec_of(pt) is None and not self.prog.env.is_std(pt):
                        roots.add("MutUntrackedOrigin")  # register-passable referents have no origin
                    else:
                        roots.add(fl.names.get(rd["id"]) or ident(rd.get("name")))
                    return
                if rd.get("kind") == "VarDecl" and rd.get("id") in self.prog.global_by_id:
                    roots.add("MutUntrackedOrigin")
                    return
                raise Unsupported("reference to a local returned")
            if k == "ArraySubscriptExpr":
                if self._this_field_array(e) is not None:
                    roots.add("self")
                    return
                roots.add("MutUntrackedOrigin")
                return
            if k in ("CXXOperatorCallExpr", "CXXMemberCallExpr"):
                obj = _inner(e)[1] if k == "CXXOperatorCallExpr" and len(_inner(e)) > 1 else (
                    _inner(_inner(e)[0])[0] if k == "CXXMemberCallExpr" and _inner(_inner(e)[0]) else None)
                if obj is not None:
                    o = _strip_temps(obj)
                    while o.get("kind") == "ImplicitCastExpr" and o.get("castKind") in ("NoOp",):
                        o = _inner(o)[0]
                    if o.get("kind") == "UnaryOperator" and o.get("opcode") == "*" and _strip_temps(_inner(o)[0]).get("kind") == "CXXThisExpr":
                        roots.add("self")
                        return
                roots.add("MutUntrackedOrigin")
                return
            if k == "CallExpr":
                roots.add("MutUntrackedOrigin")
                return
            raise Unsupported(f"reference return of `{k}`")

        for x in walk(body):
            if x.get("kind") == "ReturnStmt" and _inner(x):
                root_of(_inner(x)[0])
        if not roots:
            raise Unsupported("reference return without return statements")
        if roots == {"self"}:
            # self-rooted: `*this` (whole object) or fields reached directly from `this`
            fields = set()
            whole = False
            for x in walk(body):
                if x.get("kind") == "ReturnStmt" and _inner(x):
                    whole |= not self._self_fields(_inner(x)[0], fields)
            if whole and fields:
                raise Unsupported("reference return mixing `*this` and fields")
            if whole:
                return "self"
            return ", ".join(f"self.{f}" for f in sorted(fields))
        if len(roots) == 1:
            return next(iter(roots))
        if "MutUntrackedOrigin" not in roots and "self" not in roots:
            return ", ".join(sorted(roots))  # several reference parameters: a union origin
        raise Unsupported("reference return with mixed origins")

    def _this_field_array(self, e):
        """`this->arr[i]` with an inline array field of length > 1 -> the field's Mojo name."""
        b = _inner(e)[0]
        while b.get("kind") in ("ImplicitCastExpr", "ParenExpr") and b.get("castKind", "ArrayToPointerDecay") in ("ArrayToPointerDecay", "NoOp"):
            b = _inner(b)[0]
        if b.get("kind") != "MemberExpr" or not b.get("isArrow"):
            return None
        t = self.prog.env.resolve(CT.parse(b["type"]["qualType"]))
        if not isinstance(t, T.Array) or (t.size or 0) <= 1:
            return None
        o = _inner(b)[0]
        while o.get("kind") == "ImplicitCastExpr":
            o = _inner(o)[0]
        if o.get("kind") != "CXXThisExpr":
            return None
        return self.prog.field_names.get(b.get("referencedMemberDecl")) or ident(b.get("name"))

    def _self_fields(self, e, out) -> bool:
        """Collect first-level `this->field` names of a return expression; False for `*this`."""
        e = _strip_temps(e)
        k = e.get("kind")
        if k == "ConditionalOperator":
            a = self._self_fields(_inner(e)[1], out)
            b = self._self_fields(_inner(e)[2], out)
            return a and b
        if k == "ParenExpr" or (k == "ImplicitCastExpr" and e.get("castKind") in ("NoOp",)):
            return self._self_fields(_inner(e)[0], out)
        if k == "UnaryOperator":
            return False
        if k in ("CXXOperatorCallExpr", "CXXMemberCallExpr"):
            return False  # `return *this op= x;` -> the whole object
        if k == "ArraySubscriptExpr":
            f = self._this_field_array(e)
            if f is not None:
                out.add(f)
                return True
        if k == "MemberExpr":
            base = _inner(e)[0]
            b = base
            while b.get("kind") == "ImplicitCastExpr":
                b = _inner(b)[0]
            if e.get("isArrow") and b.get("kind") == "CXXThisExpr":
                if base.get("kind") == "ImplicitCastExpr" and base.get("castKind") in ("UncheckedDerivedToBase", "DerivedToBase"):
                    out.add("_base")
                else:
                    out.add(self.prog.field_names.get(e.get("referencedMemberDecl")) or ident(e.get("name")))
                return True
            return self._self_fields(base, out)
        return True

    def ctor_prologue(self, fi, fl) -> list:
        """Field / base initialisation of a constructor, lowered with the constructor's lowerer."""
        prog = self.prog
        rec = prog.records[("struct", fi.record)]
        inits, base_init, delegating = {}, None, None
        for c in _inner(fi.node):
            if c.get("kind") != "CXXCtorInitializer":
                continue
            if "anyInit" in c:
                inits[c["anyInit"].get("id")] = _inner(c)[0] if _inner(c) else None
                inits[c["anyInit"].get("name")] = inits[c["anyInit"].get("id")]
            elif "baseInit" in c:
                base_init = _inner(c)[0] if _inner(c) else None
            elif "delegatingInit" in c:
                delegating = _inner(c)[0] if _inner(c) else None
            else:
                raise Unsupported("constructor initialiser kind")
        saved, fl.lines = fl.lines, []
        saved_ind, fl.ind = fl.ind, 1
        try:
            if delegating is not None:
                e = fl.expr(delegating)
                fl.emit(f"self = {e.text}")
                return [l[4:] for l in fl.lines]
            self.emit_field_inits(rec, fl, inits, base_init, copy_from=None)
            return [l[4:] for l in fl.lines]
        finally:
            fl.lines, fl.ind = saved, saved_ind

    def emit_field_inits(self, rec, fl, inits, base_init, copy_from=None):
        prog = self.prog
        env = prog.env
        if rec.bases:
            if len(rec.bases) > 1:
                raise Unsupported("multiple inheritance")
            br = prog.records.get(("struct", rec.bases[0]))
            if br is None:
                raise Unsupported(f"base class `{rec.bases[0]}` not translated")
            if copy_from is not None:
                fl.emit(f"self._base = {br.mojo_name}(copy={copy_from}._base)")
            elif base_init is not None:
                fl.emit(f"self._base = {fl.expr(base_init).text}")
            else:
                fl.emit(f"self._base = {br.mojo_name}()" if br.has_default_ctor else f"self._base = {br.mojo_name}(_zero=None)")
        if rec.polymorphic and rec.vroot == rec.key:
            fl.emit("self._vptr = CPtr[NoneType]()")
        if not rec.fields and not rec.bases and not (rec.polymorphic and rec.vroot == rec.key):
            fl.emit("self._empty = 0")
        for f in rec.fields:
            if copy_from is not None:
                cp = ".copy()" if env.is_array(f.ctype) else ""
                fr = self.rec_of(f.ctype)
                if fr is not None and not env.is_array(f.ctype):
                    fl.emit(f"self.{f.mojo_name} = {fr.mojo_name}(copy={copy_from}.{f.mojo_name})")
                else:
                    fl.emit(f"self.{f.mojo_name} = {copy_from}.{f.mojo_name}{cp}")
                continue
            ft = f.ctype
            init = inits.get(f.decl_id) if f.decl_id in inits else inits.get(f.name)
            if isinstance(ft, Ref):
                if init is None:
                    raise Unsupported("reference data member without initialiser")
                fl.emit(f"self.{f.mojo_name} = addr_of({fl.expr(init).text})")
                continue
            if init is None and f.default_init is not None:
                init = f.default_init
            if init is not None:
                if init.get("kind") == "CXXDefaultInitExpr" and not _inner(init) and f.default_init is not None:
                    init = f.default_init
                v = fl.init_value(init, ft)
                v = fl.typed(fl.val(v), ft)
                if env.is_bool(ft) and not v.is_bool:
                    v = E(fl.cond(v), is_bool=True)
                text = v.text
                if env.is_array(ft) and init.get("kind") not in ("InitListExpr", "StringLiteral", "CXXConstructExpr"):
                    text += ".copy()"
                if env.is_array(ft) and init.get("kind") == "CXXConstructExpr":
                    text = f"{env.mojo(ft)}(fill={text})"
                fl.emit(f"self.{f.mojo_name} = {text}")
            else:
                fr = self.rec_of(ft)
                if fr is not None and not env.is_array(ft) and fr.has_default_ctor:
                    fl.emit(f"self.{f.mojo_name} = {fr.mojo_name}()")
                elif fr is not None and env.is_array(ft) and fr.has_default_ctor:
                    fl.emit(f"self.{f.mojo_name} = {env.mojo(ft)}(fill={fr.mojo_name}())")
                else:
                    fl.emit(f"self.{f.mojo_name} = {fl.zero_of(ft)}")
        self.emit_set_vptr(rec, fl)

    def emit_set_vptr(self, rec, fl):
        if not rec.polymorphic or len(rec.bases) > 1:
            return
        path = ""
        cur = rec
        while cur.key != cur.vroot:
            path += "._base"
            cur = self.prog.records[("struct", cur.bases[0])]
        fl.uses_globals = True
        fl.emit(f"self{path}._vptr = addr_of(_G[]._vt_{rec.mojo_name}).cast[NoneType]()")

    # ------------------------------------------------------------------ emission: functions / methods
    def emit_function(self, fi, module):
        prog = self.prog
        prog.cur_ctx = {"fi": fi, "tu": getattr(fi, "tu", None)}
        if isinstance(fi, MethodInfo) and fi.record is not None:
            rec = prog.records[("struct", fi.record)]
            prog.cur_ctx["record"] = rec
            prog.cur_ctx["is_ctor"] = fi.kind == "ctor"
            prog.cur_ctx["is_dtor"] = fi.kind == "dtor"
            if rec.is_lambda:
                prog.cur_ctx["lambda"] = rec
        self.cur_ctor_kind = None
        if isinstance(fi, MethodInfo) and fi.kind == "ctor":
            rec = prog.records[("struct", fi.record)]
            self.cur_ctor_kind = rec.ctor_kind(_func_type_text(fi.node))
        try:
            text, rec_item, fl = super().emit_function(fi, module)
        finally:
            prog.cur_ctx = {}
        if isinstance(fi, MethodInfo) and fi.record is not None:
            rec_item.kind = {"ctor": "constructor", "dtor": "destructor"}.get(fi.kind, "method")
            rec_item.name = fi.qname or fi.name
        else:
            rec_item.name = getattr(fi, "qname", None) or fi.name
        if os.environ.get("CPP2MOJO_DEBUG") and rec_item.status == "stubbed":
            print("stub:", rec_item.name, rec_item.reasons)
        return text, rec_item, fl

    def stub(self, fi, reason, module):
        if not (isinstance(fi, MethodInfo) and fi.record is not None and fi.kind in ("ctor", "dtor")):
            return self._stub_func(fi, reason, module)
        src = self.src.snippet(fi.node, fi.file)
        lines = [f"# TODO(cpp-to-mojo): stubbed `{fi.qname or fi.name}`: {reason}", "# --- original C++ ---"]
        lines += ["# " + l for l in src.splitlines()]
        fl = CppLowerer(self.prog, module, self.src)
        self.stub_lowerer = fl
        msg = f"{fi.qname or fi.name}: {reason}".replace("\\", "/").replace('"', "'")
        if fi.kind == "dtor":
            lines += ["def __deinit__(deinit self):", f'    todo("{msg}")']
            return "\n".join(lines)
        try:
            params = [c for c in _inner(fi.node) if c.get("kind") == "ParmVarDecl"]
            saved = self.ctor_prologue
            self.ctor_prologue = lambda fi_, fl_: []
            try:
                sig, _ = self.signature(fi, fl, params, set(), set())
            finally:
                self.ctor_prologue = saved
            lines.append(sig)
            lines.append("    self = Self(_zero=None)")
            lines.append(f'    todo("{msg}")')
        except Unsupported as u:
            lines.append(f"# (signature not translatable: {u.reason})")
            self.stub_lowerer = None
        return "\n".join(lines)

    def _stub_func(self, fi, reason, module):
        env = self.prog.env
        src = self.src.snippet(fi.node, fi.file)
        lines = [f"# TODO(cpp-to-mojo): stubbed `{getattr(fi, 'qname', '') or fi.name}`: {reason}", "# --- original C++ ---"]
        lines += ["# " + l for l in src.splitlines()]
        fl = CppLowerer(self.prog, module, self.src)
        self.stub_lowerer = fl
        try:
            params = [c for c in _inner(fi.node) if c.get("kind") == "ParmVarDecl"]
            ft = env.resolve(fi.ctype)
            rt = ft.ret if isinstance(ft, T.Func) else T.Builtin("void")
            saved_ref = self.ref_origin
            self.ref_origin = lambda fi_, fl_: "MutUntrackedOrigin"
            try:
                sig, _ = self.signature(fi, fl, params, set(), set())
            finally:
                self.ref_origin = saved_ref
            msg = f"{getattr(fi, 'qname', '') or fi.name}: {reason}".replace("\\", "/").replace('"', "'")
            lines.append(sig)
            if isinstance(rt, Ref):
                lines.append(f'    return todo_ptr[{env.mojo(rt.to)}]("{msg}")[]')
            elif not env.is_void(rt):
                lines.append(f'    return todo_val[{env.mojo(rt)}]("{msg}")')
            else:
                lines.append(f'    todo("{msg}")')
        except Unsupported as u:
            lines.append(f"# (signature not translatable: {u.reason})")
            self.stub_lowerer = None
        return "\n".join(lines)

    # ------------------------------------------------------------------ emission: types
    def emit_types(self):
        prog = self.prog
        env = prog.env
        out = self.header(types=False)
        out += ["", ""]
        for key, f, line, system in prog.enum_order:
            if system:
                continue
            consts = prog.enums[key]
            ut = env.enum_underlying.get(key, "Int32")
            out.append(f"# enum {key}  ({os.path.relpath(f, self.root)}:{line})")
            if key in env.project_enums:
                out.append(f"comptime {ident(mangle(key))} = {ut}")
            scope = key.rsplit("::", 1)[0] if "::" in key else ""
            for c, v in consts:
                nm = self._enum_const_name(key, scope, c)
                out.append(f"comptime {nm}: {ut} = {v}")
            out.append("")
        out.append("")
        body = []
        for key in prog.record_order:
            info = prog.records[key]
            if info.system and key not in prog.used_system_records and not isinstance(info, CppRecordInfo):
                continue
            if info.system and isinstance(info, CppRecordInfo) and key not in prog.used_system_records:
                continue
            if key[1] in env.opaque_records:
                continue
            text, rec = self.emit_record(info)
            body.append(text)
            body.append("")
            if not info.system:
                prog.items.append(rec)
        imports = []
        by_mod = {}
        for mod, name in sorted(self.types_imports):
            by_mod.setdefault(mod, set()).add(name)
        for mod, names in sorted(by_mod.items()):
            if mod == "_types":
                continue
            if mod.startswith("std."):
                imports.append(f"from {mod} import {', '.join(sorted(names))}")
            else:
                imports.append(f"from {self.pkg}.{mod} import {', '.join(sorted(names))}")
        if self.types_uses_globals:
            imports.append(f"from {self.pkg}._globals import cg")
        hdr_end = len(self.header(types=False))
        out = out[:hdr_end] + imports + out[hdr_end:]
        return "\n".join(out + body) + "\n"

    def _enum_const_name(self, key, scope, c):
        for q in (f"{key}::{c}", f"{scope}::{c}" if scope else c, c):
            if q in self.prog.enum_const_names:
                return self.prog.enum_const_names[q]
        return ident(c)

    def emit_record(self, info):
        if not isinstance(info, CppRecordInfo):
            return super().emit_record(info)
        env = self.prog.env
        rec = ItemRecord("class" if not info.is_lambda else "lambda", info.key, os.path.relpath(info.file, self.root),
                         info.line or 0, "translated")
        M = info.mojo_name
        lines = []
        if info.kind == "union":
            return super().emit_record(info)
        problems = self.record_problems(info)
        if problems:
            rec.status = "stubbed"
            rec.reasons = problems
            self.stub_methods(info, f"class stubbed: {'; '.join(problems)}")
            return (f"# TODO(cpp-to-mojo): class {info.key}: {'; '.join(problems)}\nstruct {M}(ImplicitlyCopyable, Movable):\n"
                    f"    var _opaque: UInt8\n    def __init__(out self):\n        self._opaque = 0\n"
                    f"    def __init__(out self, *, _zero: NoneType):\n        self._opaque = 0"), rec
        traits = "ImplicitlyCopyable, Movable" if info.copyable else "Movable"
        if info.has_default_ctor and not info.is_lambda:
            traits += ", Defaultable"
        lines.append(f"struct {M}({traits}):")
        doc = f"C++ {'lambda closure' if info.is_lambda else 'class'} `{info.key}`"
        if info.bases:
            doc += f" (base `{info.bases[0]}` embedded as `_base`)"
        lines.append(f'    """{doc}."""')
        fields = []
        if info.bases:
            br = self.prog.records.get(("struct", info.bases[0]))
            if br is None:
                rec.status = "stubbed"
                rec.reasons = [f"base class `{info.bases[0]}` not translated"]
                return f"# TODO(cpp-to-mojo): class {info.key}: base not translated\nstruct {M}(Movable):\n    var _opaque: UInt8\n    def __init__(out self, *, _zero: NoneType):\n        self._opaque = 0", rec
            fields.append(("_base", br.mojo_name, f"{br.mojo_name}(_zero=None)"))
        if info.polymorphic and info.vroot == info.key:
            fields.append(("_vptr", "CPtr[NoneType]", "CPtr[NoneType]()"))
        fl0 = CppLowerer(self.prog, "_types", self.src)
        for f in info.fields:
            try:
                if isinstance(f.ctype, Ref):
                    # reference data member: a (non-null in practice) pointer to the referent
                    pt = T.Pointer(f.ctype.to)
                    fields.append((f.mojo_name, env.mojo(pt), f"{env.mojo(pt)}()"))
                    continue
                fields.append((f.mojo_name, env.mojo(f.ctype), fl0.zero_of(f.ctype)))
            except Unsupported as u:
                rec.status = "stubbed"
                rec.reasons = [f"field `{f.name}`: {u.reason}"]
                return f"# TODO(cpp-to-mojo): class {info.key}: {u.reason}\nstruct {M}(Movable):\n    var _opaque: UInt8\n    def __init__(out self, *, _zero: NoneType):\n        self._opaque = 0", rec
        for nm, mt, _ in fields:
            lines.append(f"    var {nm}: {mt}")
        if not fields:
            lines.append("    var _empty: UInt8")
        # zero initialiser
        lines.append("")
        lines.append("    def __init__(out self, *, _zero: NoneType):")
        for nm, _, z in fields:
            lines.append(f"        self.{nm} = {z}")
        if not fields:
            lines.append("        self._empty = 0")
        if info.polymorphic and len(info.bases) <= 1:
            lines.append("        var _G = cg()")
            path = ""
            cur = info
            while cur.key != cur.vroot:
                path += "._base"
                cur = self.prog.records[("struct", cur.bases[0])]
            lines.append(f"        self{path}._vptr = addr_of(_G[]._vt_{M}).cast[NoneType]()")
            self.types_uses_globals = True
        method_texts = []
        user_copy = None
        user_default = None
        for mi in info.methods:
            if mi.implicit or not self.has_body(mi.node) or getattr(mi, "skip_emit", False):
                continue
            if mi.kind == "ctor" and info.ctor_kind(_func_type_text(mi.node)) == "move":
                continue  # Mojo moves are bitwise; a C++ move constructor is not needed
            if mi.kind == "ctor" and info.ctor_kind(_func_type_text(mi.node)) == "copy":
                if user_copy is not None:
                    continue
                user_copy = mi
            if mi.kind == "method" and mi.name == "operator=":
                pk = _param_key(mi.node)
                if "&&" in pk:
                    continue
            if mi.kind == "ctor" and not [p for p in _inner(mi.node) if p.get("kind") == "ParmVarDecl"]:
                user_default = mi
            text, item, fl = self.emit_function(mi, "_types")
            self.prog.items.append(item)
            if fl is not None:
                self.types_imports |= fl.imports
                self.types_uses_globals |= fl.uses_globals
            method_texts.append(text)
        # synthesised special members
        synth = []
        empty_init = "        self._empty = 0" if not fields else None
        if user_default is None and info.has_default_ctor and not info.is_lambda:
            synth.append(self.synth_init(info, "    def __init__(out self):", copy=False))
        if user_copy is None and info.copyable:
            synth.append(self.synth_init(info, "    def __init__(out self, *, copy: Self):", copy=True))
        if info.aggregate and info.fields and not info.bases and not info.is_lambda or info.is_lambda and info.fields:
            args = ", ".join(f"{f.mojo_name}: {env.mojo(T.Pointer(f.ctype.to) if isinstance(f.ctype, Ref) else f.ctype)}" for f in info.fields)
            body = [f"    def __init__(out self, {args}):"]
            for f in info.fields:
                cp = ".copy()" if env.is_array(f.ctype) else ""
                body.append(f"        self.{f.mojo_name} = {f.mojo_name}{cp}")
            synth.append("\n".join(body))
        elif info.is_lambda and not info.fields:
            synth.append("    def __init__(out self):\n        self._empty = 0")
        if info.custom_assign and not any(m.name == "operator=" and not m.implicit and "&&" not in _param_key(m.node) for m in info.methods):
            synth.append(self.synth_assign(info))
        for t in method_texts:
            synth.append("\n".join(("    " + l) if l else l for l in t.splitlines()))
        if info.polymorphic and len(info.bases) <= 1:
            synth += self.vtable_members(info)
        if info.sortable:
            synth.append(self.lambda_sort(info))
        for s in synth:
            lines.append("")
            lines.append(s)
        if info.polymorphic and len(info.bases) <= 1:
            lines.append("")
            lines.append(self.vtable_struct(info))
        return "\n".join(lines), rec

    def record_problems(self, info) -> list:
        problems = []
        if len(info.bases) > 1:
            problems.append("multiple inheritance")
        if "virtual inheritance" in info.notes:
            problems.append("virtual inheritance")
        if any(f.bitfield is not None for f in info.fields):
            problems.append("bit-fields")
        if info.lambda_unsupported:
            problems.append(info.lambda_unsupported)
        for b in info.bases:
            br = self.prog.records.get(("struct", b))
            if br is None:
                problems.append(f"base class `{b}` not translated")
            elif isinstance(br, CppRecordInfo) and self.record_problems(br):
                problems.append(f"base class `{b}` stubbed")
        return problems

    def stub_methods(self, info, reason):
        """Methods of a class that could not be emitted are counted as stubbed items."""
        for mi in info.methods:
            if mi.implicit or not self.has_body(mi.node) or getattr(mi, "skip_emit", False):
                continue
            self.prog.items.append(ItemRecord("method", mi.qname or mi.name, os.path.relpath(mi.file, self.root),
                                              mi.line or 0, "stubbed", [reason]))

    def synth_init(self, info, header, copy) -> str:
        self.prog.cur_ctx = {"record": info, "tu": info.tu}
        fl = CppLowerer(self.prog, "_types", self.src)
        self.prog.cur_ctx = {}
        fl.ind = 2
        try:
            self.emit_field_inits(info, fl, {}, None, copy_from="copy" if copy else None)
        except Unsupported as u:
            return f"    # TODO(cpp-to-mojo): implicit constructor: {u.reason}\n{header}\n        self = Self(_zero=None)"
        body = list(fl.lines)
        pre = []
        if fl.uses_globals:
            pre.append("        var _G = cg()")
            self.types_uses_globals = True
        self.types_imports |= fl.imports
        if not body and not info.fields and not info.bases:
            body = ["        self._empty = 0"]
        if not body:
            body = ["        pass"]
        return "\n".join([header] + pre + fl.hoisted + body)

    def synth_assign(self, info) -> str:
        env = self.prog.env
        lines = ["    def op_assign(mut self, other: Self) -> ref[self] Self:"]
        if info.bases:
            br = self.prog.records.get(("struct", info.bases[0]))
            if br is not None and br.custom_assign:
                lines.append("        _ = self._base.op_assign(other._base)")
            else:
                lines.append("        self._base = other._base")
        for f in info.fields:
            fr = self.rec_of(f.ctype)
            if fr is not None and fr.custom_assign and not env.is_array(f.ctype):
                lines.append(f"        _ = self.{f.mojo_name}.op_assign(other.{f.mojo_name})")
            else:
                cp = ".copy()" if env.is_array(f.ctype) else ""
                lines.append(f"        self.{f.mojo_name} = other.{f.mojo_name}{cp}")
        lines.append("        return self")
        return "\n".join(lines)

    # ------------------------------------------------------------------ vtables
    def slot_method(self, owner, name):
        r = self.prog.records[("struct", owner)]
        for nm, m in r.vslots:
            if nm == name:
                return m
        return None

    def slot_sig(self, owner, name):
        """Calling convention of a vtable slot.

        Mojo 1.2 miscompiles `mut` and borrowed-struct arguments passed through thin function
        pointers at -O3 (and temporaries' stores are dropped once their address escapes), so
        slot functions only take scalars and pointers: struct arguments are copied into the
        shadow stack by the dispatcher, non-const references are passed as pointers (the
        caller keeps such locals in shadow-stack memory, see CppLowerer.analyse).

        Returns a dict: disp_params / thunk_params / call_args (dispatcher -> slot) /
        impl_args (thunk -> method) / copies (dispatcher prologue) / ret / raises / ftype.
        """
        env = self.prog.env
        orec = self.prog.records[("struct", owner)]
        m = self.slot_method(owner, name)
        ft = env.resolve(m.ctype)
        d = {"disp_params": [f"this: CPtr[{orec.mojo_name}]"], "thunk_params": [f"this: CPtr[{orec.mojo_name}]"],
             "types": [f"CPtr[{orec.mojo_name}]"], "call_args": ["this"], "impl_args": [], "copies": []}
        for i, p in enumerate(ft.params):
            a = f"a{i}"
            if isinstance(p, Ref) and env.is_std(p.to, "ostream"):
                mt = env.mojo(p.to)
                d["disp_params"].append(f"{a}: {mt}")
                d["thunk_params"].append(f"{a}: {mt}")
                d["types"].append(mt)
                d["call_args"].append(a)
                d["impl_args"].append(a)
                continue
            if isinstance(p, Ref) and not p.rvalue and not p.to.const:
                mt = env.mojo(p.to)
                d["disp_params"].append(f"mut {a}: {mt}")
                d["thunk_params"].append(f"{a}: CPtr[{mt}]")
                d["types"].append(f"CPtr[{mt}]")
                d["call_args"].append(f"addr_of({a})")
                d["impl_args"].append(f"{a}[]")
                continue
            t = strip_ref(p)
            mt = env.mojo(t)
            if env.is_record(t) or env.is_std(t):
                d["disp_params"].append(f"{a}: {mt}")
                d["thunk_params"].append(f"{a}: CPtr[{mt}]")
                d["types"].append(f"CPtr[{mt}]")
                d["copies"].append((f"_p{i}", mt, a))
                d["call_args"].append(f"_p{i}")
                d["impl_args"].append(f"{a}[]")
                continue
            d["disp_params"].append(f"{a}: {mt}")
            d["thunk_params"].append(f"{a}: {mt}")
            d["types"].append(mt)
            d["call_args"].append(a)
            d["impl_args"].append(a)
        d["raises"] = " raises" if m.raises else ""
        rt = ft.ret
        if isinstance(rt, Ref):
            raise Unsupported("virtual method returning a reference")
        d["ret"] = "" if env.is_void(rt) else f" -> {env.mojo(rt)}"
        d["ftype"] = f"def({', '.join(d['types'])}) thin{d['raises']}{d['ret']}"
        return d

    def vtable_members(self, info) -> list:
        out = []
        M = info.mojo_name
        prog = self.prog
        # thunks: one per slot of this class's vtable
        for owner, name in info.all_slots:
            try:
                d = self.slot_sig(owner, name)
            except Unsupported as u:
                out.append(f"    # TODO(cpp-to-mojo): vtable slot {name}: {u.reason}")
                continue
            ret = d["ret"]
            impl = info.final.get((owner, name))
            lines = ["    @staticmethod", f"    def _vt_{mangle(owner)}_{name}({', '.join(d['thunk_params'])}){d['raises']}{ret}:"]
            if impl is None:
                lines.append(f'        abort("pure virtual method called: {name}")')
                if ret:
                    lines[-1] = f'        return todo_val[{ret[4:]}]("pure virtual method called: {name}")'
            else:
                irec = prog.records[("struct", impl.record)]
                call = f"this.cast[{irec.mojo_name}]()[].{impl.mojo_name}({', '.join(d['impl_args'])})"
                lines.append(f"        return {call}" if ret else f"        {call}")
            out.append("\n".join(lines))
        if info.virtual_dtor_owner:
            o = prog.records[("struct", info.virtual_dtor_owner)]
            out.append(f"    @staticmethod\n    def _vt_{mangle(o.key)}__delete(this: CPtr[{o.mojo_name}]):\n"
                       f"        cpp_delete(this.cast[{M}]())")
        # dispatchers for the slots this class introduces
        path = ""
        cur = info
        while cur.key != cur.vroot:
            path += "._base"
            cur = prog.records[("struct", cur.bases[0])]
        for name, m in info.vslots:
            try:
                d = self.slot_sig(info.key, name)
            except Unsupported:
                continue
            ret = d["ret"]
            body = []
            if d["copies"]:
                body += ["var _ss = shadow_stack()", "var _sp = _ss[].top"]
                for pn, mt, a in d["copies"]:
                    body.append(f"var {pn} = ss_alloc[{mt}](_ss, 1)")
                    body.append(f"cpp_init_at({pn}, {a})")
            call = f"this[]{path}._vptr.cast[{M}_vtable]()[].{name}.get()({', '.join(d['call_args'])})"
            if d["copies"]:
                if ret:
                    body.append(f"var _r = {call}")
                else:
                    body.append(call)
                for pn, mt, a in d["copies"]:
                    body.append(f"cpp_destroy_at({pn})")
                body.append("_ss[].top = _sp")
                if ret:
                    body.append("return _r")
            else:
                body.append(f"return {call}" if ret else call)
            out.append("    @staticmethod\n" + f"    def _v_{name}({', '.join(d['disp_params'])}){d['raises']}{ret}:\n"
                       + "\n".join("        " + l for l in body))
        if info.virtual_dtor_owner == info.key:
            out.append(f"    @staticmethod\n    def _v__delete(this: CPtr[Self]):\n"
                       f"        if this:\n"
                       f"            this[]{path}._vptr.cast[{M}_vtable]()[]._delete.get()(this)")
        return out

    def vtable_struct(self, info) -> str:
        M = info.mojo_name
        prog = self.prog
        base = prog.records.get(("struct", info.bases[0])) if info.bases else None
        lines = [f"struct {M}_vtable(ImplicitlyCopyable, Movable):",
                 f'    """Virtual table of `{info.key}`: the base class table first, then the slots it introduces."""']
        inits = []
        if base is not None and base.polymorphic:
            lines.append(f"    var _base: {base.mojo_name}_vtable")
            inits.append(f"        self._base = {base.mojo_name}_vtable()")
        for name, m in info.vslots:
            try:
                ftype = self.slot_sig(info.key, name)["ftype"]
            except Unsupported:
                continue
            lines.append(f"    var {name}: CFn[{ftype}]")
            inits.append(f"        self.{name} = CFn[{ftype}]()")
        if info.virtual_dtor_owner == info.key:
            lines.append(f"    var _delete: CFn[def(CPtr[{M}]) thin]")
            inits.append(f"        self._delete = CFn[def(CPtr[{M}]) thin]()")
        if not inits:
            lines.append("    var _empty: UInt8")
            inits.append("        self._empty = 0")
        lines.append("")
        lines.append("    def __init__(out self):")
        lines += inits
        return "\n".join(lines)

    def vtable_globals(self):
        """(fields, init lines) for every class's vtable instance in CGlobals."""
        prog = self.prog
        fields, init = [], []
        for key in prog.record_order:
            info = prog.records[key]
            if not isinstance(info, CppRecordInfo) or not info.polymorphic or len(info.bases) > 1:
                continue
            M = info.mojo_name
            fields.append((f"_vt_{M}", f"{M}_vtable", f"{M}_vtable()"))
            # path from this class's table to each owner's sub-table
            depth = {}
            cur, path = info, ""
            while cur is not None and cur.polymorphic:
                depth[cur.key] = path
                path += "._base"
                cur = prog.records.get(("struct", cur.bases[0])) if cur.bases else None
            for owner, name in info.all_slots:
                try:
                    ftype = self.slot_sig(owner, name)["ftype"]
                except Unsupported:
                    continue
                init.append(f"    _G[]._vt_{M}{depth[owner]}.{name} = CFn[{ftype}]({M}._vt_{mangle(owner)}_{name})")
            if info.virtual_dtor_owner:
                o = prog.records[("struct", info.virtual_dtor_owner)]
                init.append(f"    _G[]._vt_{M}{depth[o.key]}._delete = CFn[def(CPtr[{o.mojo_name}]) thin]({M}._vt_{mangle(o.key)}__delete)")
        return fields, init

    def lambda_sort(self, info) -> str:
        el = self.prog.env.mojo(info.sort_elem)
        return f"""    @staticmethod
    def _sort(first: CPtr[{el}], last: CPtr[{el}], var cmp: Self):
        \"\"\"std::sort with this lambda as the comparator (stable merge sort; equal elements keep their order).\"\"\"
        var n = last - first
        if n < 2:
            return
        if n <= 16:
            for i in range(1, n):
                var v = first[i]
                var j = i - 1
                while j >= 0 and cmp(v, first[j]):
                    first[j + 1] = first[j]
                    j -= 1
                first[j + 1] = v
            return
        var mid = n // 2
        Self._sort(first, first + mid, cmp)
        Self._sort(first + mid, last, cmp)
        var tmp = CppVector[{el}]()
        tmp.reserve(n)
        var i = 0
        var j = mid
        while i < mid and j < n:
            if cmp(first[j], first[i]):
                tmp.push_back(first[j])
                j += 1
            else:
                tmp.push_back(first[i])
                i += 1
        while i < mid:
            tmp.push_back(first[i])
            i += 1
        while j < n:
            tmp.push_back(first[j])
            j += 1
        for k in range(n):
            first[k] = tmp[k]"""

    # ------------------------------------------------------------------ emission: globals / package
    def emit_globals(self):
        prog = self.prog
        prog.cur_ctx = {"tu": self.files[0] if self.files else None}
        try:
            text = super().emit_globals()
        finally:
            prog.cur_ctx = {}
        fields, init = self.vtable_globals()
        if fields:
            fdecl = "".join(f"    var {n}: {t}\n" for n, t, _ in fields)
            text = text.replace("    var _inited: Bool\n", "    var _inited: Bool\n" + fdecl, 1)
            finit = "".join(f"        self.{n} = {z}\n" for n, _, z in fields)
            text = text.replace("        self._inited = False\n", "        self._inited = False\n" + finit, 1)
            marker = "def _init_globals(_G: Pointer[CGlobals, MutUntrackedOrigin]):\n"
            i = text.index(marker) + len(marker)
            text = text[:i] + "\n".join(init) + "\n" + text[i:]
            text = text.replace("\n".join(init) + "\n    pass\n", "\n".join(init) + "\n")
        return text

    def header(self, extra_imports=(), types=True):
        lines = super().header(extra_imports=(), types=types)
        lines[0] = "# Generated by cpp-to-mojo. Edit the C++ source or the translator, or record a patch."
        lines.insert(2, "from cpprt import *")
        return lines + list(extra_imports)

    def emit_module(self, module, funcs):
        prog = self.prog
        for fi in funcs:
            prog.cur_ctx = {"fi": fi, "tu": fi.tu}
        text = super().emit_module(module, funcs)
        return text

    def emit(self, out_dir):
        prog = self.prog
        pkg_dir = os.path.join(out_dir, self.pkg)
        os.makedirs(pkg_dir, exist_ok=True)
        shutil.copy(os.path.join(C2MOJO_RUNTIME_DIR, "crt.mojo"), os.path.join(out_dir, "crt.mojo"))
        shutil.copy(os.path.join(RUNTIME_DIR, "cpprt.mojo"), os.path.join(out_dir, "cpprt.mojo"))
        module_texts = {}
        for module, funcs in sorted(prog.modules.items()):
            module_texts[module] = self.emit_module(module, funcs)
        types_text = self.emit_types()
        globals_text = self.emit_globals()
        extern_text = self.emit_externs()
        files = {"__init__.mojo": "", "_types.mojo": types_text, "_globals.mojo": globals_text,
                 "_extern.mojo": extern_text}
        for m, txt in module_texts.items():
            files[m + ".mojo"] = txt
        for name, txt in files.items():
            with open(os.path.join(pkg_dir, name), "w") as fh:
                fh.write(txt)
        main = next((fi for fi in prog.funcs.values() if fi.qname == "main"), None)
        if main is not None:
            ft = prog.env.resolve(main.ctype)
            call = "c_main(argc(), make_argv())" if isinstance(ft, T.Func) and len(ft.params) >= 2 else "c_main()"
            rt = prog.env.resolve(ft.ret) if isinstance(ft, T.Func) else None
            body = f"c_exit({call})" if rt is not None and not prog.env.is_void(rt) else f"{call}\n    c_exit(0)"
            if main.raises:
                body = "try:\n        " + body.replace("\n    ", "\n        ") + "\n    except e:\n        cpp_terminate(e)"
            with open(os.path.join(out_dir, "main.mojo"), "w") as fh:
                fh.write(f"from crt import *\nfrom cpprt import *\nfrom {self.pkg}.{main.module} import c_main\n\n\ndef main():\n    {body}\n")
        self.write_report(out_dir)

    def write_report(self, out_dir):
        super().write_report(out_dir)
        p = os.path.join(out_dir, "coverage.md")
        with open(p) as fh:
            txt = fh.read()
        with open(p, "w") as fh:
            fh.write(txt.replace("# c-to-mojo coverage", "# cpp-to-mojo coverage"))


def translate(files, out_dir, root=None, pkg=None, **kw):
    files = list(files)
    root = root or os.path.commonpath([os.path.dirname(os.path.abspath(f)) for f in files])
    pkg = pkg or re.sub(r"[^A-Za-z0-9_]", "_", os.path.basename(root.rstrip("/"))) or "cppprog"
    if pkg[0].isdigit() or pkg in T.MOJO_RESERVED or pkg in ("crt", "cpprt", "main"):
        pkg = "cpp_" + pkg
    with cpp_hooks():
        tr = CppTranslator(files, root, pkg, **kw)
        _GLOBAL_NAME_CACHE.pop(id(tr.prog), None)
        tr.parse()
        os.makedirs(out_dir, exist_ok=True)
        tr.emit(out_dir)
    return tr
