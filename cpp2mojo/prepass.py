"""AST pre-pass: make clang's C++ JSON AST easier to lower.

  * every type spelling becomes a fully qualified one: `desugaredQualType` when clang gives
    it, otherwise identifiers are qualified by C++ scope lookup against the program's
    known class / enum / typedef names (`Vec` inside `namespace geo` -> `geo::Vec`);
  * every decl gets `_scope` (the enclosing namespace / class, `geo::Vec`) and `_qname`;
  * an id -> node index per translation unit (`referencedDecl` / `referencedMemberDecl`
    only carry ids; the decl node holds `mangledName`, the parameter list, ...).
"""
from __future__ import annotations

import re

from .cpptypes import canon

SCOPE_KINDS = {"NamespaceDecl", "CXXRecordDecl", "ClassTemplateSpecializationDecl"}
TYPE_DECLS = {"CXXRecordDecl", "ClassTemplateSpecializationDecl", "EnumDecl", "TypedefDecl", "TypeAliasDecl",
              "RecordDecl", "ClassTemplateDecl", "TypeAliasTemplateDecl"}

_IDCHAIN = re.compile(r"(?<![A-Za-z0-9_:])((?:::)?[A-Za-z_][A-Za-z_0-9]*(?:::[A-Za-z_][A-Za-z_0-9]*)*)")
_KEYWORDS = {"const", "volatile", "unsigned", "signed", "int", "char", "short", "long", "float", "double", "void",
             "bool", "struct", "class", "union", "enum", "restrict", "__restrict", "noexcept", "typename",
             "wchar_t", "char16_t", "char32_t", "char8_t", "_Bool", "__int128", "_Nonnull", "_Nullable",
             "lambda", "at", "unnamed", "anonymous", "namespace", "_Atomic", "auto", "decltype", "nullptr_t"}


def template_args_text(n) -> str:
    args = []
    for c in n.get("inner") or []:
        if c.get("kind") != "TemplateArgument":
            continue
        if "type" in c:
            t = c["type"]
            args.append(t.get("desugaredQualType") or t.get("qualType"))
        elif "value" in c:
            args.append(str(c["value"]))
        else:
            # integral args are printed in a child expression / `value`; fall back to a marker
            for x in c.get("inner") or []:
                if "value" in x:
                    args.append(str(x["value"]))
                    break
            else:
                args.append("?")
    return ",".join(canon(a) for a in args)


def decl_name(n) -> str:
    name = n.get("name") or ""
    if n.get("kind") == "ClassTemplateSpecializationDecl":
        name = f"{name}<{template_args_text(n)}>"
    return name


class PrePass:
    def __init__(self, ast: dict, tu_file: str):
        self.ast = ast
        self.tu_file = tu_file
        self.index: dict = {}  # id -> node
        self.parent_scope: dict = {}  # decl id -> qualified scope of a scope decl
        self.known: set = set()  # qualified type names (classes, enums, typedefs)
        self.using: dict = {}  # (scope, short name) -> qualified name from a using-declaration

    # pass 1: scopes, index, known names
    def collect(self):
        self._collect(self.ast, "")

    def _collect(self, n, scope):
        if not isinstance(n, dict):
            return
        nid = n.get("id")
        if nid:
            self.index[nid] = n
        k = n.get("kind")
        if k and (k.endswith("Decl") or k == "LambdaExpr"):
            n["_scope"] = scope
            nm = decl_name(n)
            if nm:
                n["_qname"] = canon(f"{scope}::{nm}" if scope else nm)
        inner_scope = scope
        if k in SCOPE_KINDS and not n.get("isImplicit"):
            nm = decl_name(n)
            if nm:
                inner_scope = f"{scope}::{nm}" if scope else nm
                if inner_scope == "std::__1":
                    inner_scope = "std"
            if nid:
                self.parent_scope[nid] = inner_scope
        if k in TYPE_DECLS and n.get("name") and not n.get("isImplicit"):
            self.known.add(canon(n["_qname"]))
        if k == "UsingDecl" and n.get("name") and "::" in n["name"]:
            # `using std::shared_ptr;` makes `shared_ptr` name `std::shared_ptr` in this scope
            short = n["name"].rsplit("::", 1)[-1]
            self.using[(scope, short)] = canon(n["name"])
        for c in n.get("inner") or []:
            self._collect(c, inner_scope)

    # pass 2: qualify type spellings
    def rewrite(self, known_all: set, using_all: dict):
        self.known_all = known_all
        self.using_all = using_all
        self._rewrite(self.ast, "")

    def _rewrite(self, n, scope):
        if not isinstance(n, dict):
            return
        k = n.get("kind")
        pdc = n.get("parentDeclContextId")
        if pdc and pdc in self.parent_scope:
            scope = self.parent_scope[pdc]
            n["_scope"] = scope
            if n.get("name"):
                n["_qname"] = f"{scope}::{n['name']}"
        if k in ("CXXConstructExpr", "CXXTemporaryObjectExpr") and isinstance(n.get("type"), dict):
            self.fix_type(n["type"], scope)
            rec_scope = n["type"]["qualType"].replace("const ", "")
            if "ctorType" in n:
                self.fix_type(n["ctorType"], rec_scope)
        for key, v in list(n.items()):
            if isinstance(v, dict) and "qualType" in v:
                self.fix_type(v, scope)
            elif key == "bases" and isinstance(v, list):
                for b in v:
                    if isinstance(b, dict) and isinstance(b.get("type"), dict):
                        self.fix_type(b["type"], scope)
        if k in SCOPE_KINDS and not n.get("isImplicit") and n.get("id") in self.parent_scope:
            scope = self.parent_scope[n["id"]]
        elif k in ("CXXMethodDecl", "CXXConstructorDecl", "CXXDestructorDecl", "CXXConversionDecl") and n.get("_scope"):
            scope = n["_scope"]
        for c in n.get("inner") or []:
            self._rewrite(c, scope)
        for c in n.get("array_filler") or []:
            self._rewrite(c, scope)

    def fix_type(self, t: dict, scope: str):
        if t.get("_fixed"):
            return
        d = t.get("desugaredQualType")
        q = d if d else t["qualType"]
        t["qualType"] = canon(self.qualify(q, scope))
        t["_fixed"] = True

    def qualify(self, s: str, scope: str) -> str:
        if "lambda at" in s or "unnamed" in s:
            return s

        def repl(m):
            name = m.group(1)
            if name in _KEYWORDS or name.startswith("std::") or name.startswith("::std::"):
                return name
            if name.startswith("::"):
                return name[2:]
            parts = scope.split("::") if scope else []
            for i in range(len(parts), -1, -1):
                cand = "::".join(parts[:i] + [name])
                if cand in self.known_all:
                    return cand
                u = self.using_all.get(("::".join(parts[:i]), name))
                if u is not None:
                    return u
            return name

        # only qualify outside template argument lists? No: args need it too.
        return _IDCHAIN.sub(repl, s)


def run_prepass(asts: dict):
    """Run both passes over all TUs; returns {tu_file: PrePass}."""
    pps = {f: PrePass(ast, f) for f, ast in asts.items()}
    known = set()
    using = {}
    for pp in pps.values():
        pp.collect()
        known |= pp.known
        using.update(pp.using)
    for pp in pps.values():
        pp.rewrite(known, using)
    return pps
