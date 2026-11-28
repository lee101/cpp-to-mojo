"""C++ (clang JSON AST) -> Mojo: the expression / statement lowerer.

`CppLowerer` extends c2mojo's `FuncLowerer` (C semantics, the honesty contract, the
shadow stack, goto regions, ...) with the C++ node kinds: member calls, `this`,
constructors, operators, references, new/delete, range-for, lambdas, exceptions and the
std library subset mapped onto the `cpprt` runtime.
"""
from __future__ import annotations

import re
from typing import Optional

from ._core import T, L
from c2mojo.ctypes import Unsupported, ident
from c2mojo.lower import (E, P_ATOM, P_POST, P_UNARY, P_MUL, P_ADD, P_CMP, P_NOT, P_TERN, P_AND, P_OR,
                          BINOP_PREC, _inner, strip_noops, walk, LoopCtx)

from .cpptypes import Ref, strip_ref, canon, std_kind, parse as cparse

# member operator -> (mojo method name, how to call): 'bin' = natural binary syntax
OPERATOR_NAMES = {
    "operator+": "__add__", "operator-": "__sub__", "operator*": "__mul__", "operator/": "__truediv__",
    "operator%": "__mod__", "operator==": "__eq__", "operator!=": "__ne__", "operator<": "__lt__",
    "operator<=": "__le__", "operator>": "__gt__", "operator>=": "__ge__", "operator[]": "__getitem__",
    "operator()": "__call__", "operator<<": "__lshift__", "operator>>": "__rshift__", "operator&": "__and__",
    "operator|": "__or__", "operator^": "__xor__", "operator~": "__invert__", "operator!": "op_not",
    "operator=": "op_assign", "operator+=": "op_iadd", "operator-=": "op_isub", "operator*=": "op_imul",
    "operator/=": "op_idiv", "operator%=": "op_imod", "operator<<=": "op_ishl", "operator>>=": "op_ishr",
    "operator&=": "op_iand", "operator|=": "op_ior", "operator^=": "op_ixor", "operator++": "op_inc",
    "operator--": "op_dec", "operator->": "op_arrow", "operator&&": "op_land", "operator||": "op_lor",
    "operator bool": "__bool__",
}
UNARY_OPERATOR_NAMES = {"operator-": "__neg__", "operator+": "__pos__", "operator*": "op_deref", "operator&": "op_addr"}
NATURAL_BINARY = {"__add__": "+", "__sub__": "-", "__mul__": "*", "__truediv__": "/", "__mod__": "%",
                  "__eq__": "==", "__ne__": "!=", "__lt__": "<", "__le__": "<=", "__gt__": ">", "__ge__": ">=",
                  "__lshift__": "<<", "__rshift__": ">>", "__and__": "&", "__or__": "|", "__xor__": "^"}

STD_MATH = {"llround", "llrint", "lrint", "sqrt", "sin", "cos", "tan", "asin", "acos", "atan", "atan2", "exp", "log", "log10", "log2", "pow",
            "floor", "ceil", "fabs", "fmod", "round", "trunc", "hypot", "cbrt", "exp2", "fmin", "fmax", "sinh",
            "cosh", "tanh", "copysign", "lround"}

EXC_HIERARCHY = {
    "std::exception": None, "std::logic_error": "std::exception", "std::runtime_error": "std::exception",
    "std::invalid_argument": "std::logic_error", "std::out_of_range": "std::logic_error",
    "std::length_error": "std::logic_error", "std::domain_error": "std::logic_error",
    "std::range_error": "std::runtime_error", "std::overflow_error": "std::runtime_error",
    "std::underflow_error": "std::runtime_error", "std::bad_alloc": "std::exception",
}


def _cast_inner(n):
    while n.get("kind") in ("ImplicitCastExpr", "ParenExpr", "MaterializeTemporaryExpr", "CXXBindTemporaryExpr",
                            "ExprWithCleanups", "ConstantExpr") and _inner(n) and (
            n.get("kind") != "ImplicitCastExpr" or n.get("castKind") in ("NoOp", "LValueToRValue")):
        n = _inner(n)[0]
    return n


def _strip_temps(n):
    while n.get("kind") in ("MaterializeTemporaryExpr", "CXXBindTemporaryExpr", "ExprWithCleanups", "ParenExpr",
                            "ConstantExpr") and _inner(n) or (
            n.get("kind") == "ImplicitCastExpr" and n.get("castKind") in ("NoOp", "ConstructorConversion",
                                                                          "UserDefinedConversion")
            and _inner(n)):
        n = _inner(n)[0]
    return n


class ScopeList(list):
    """`self.loops` replacement that records the C++ scope depth at each loop / switch."""

    def __init__(self, owner):
        super().__init__()
        self.owner = owner

    def append(self, ctx):
        ctx.scope_depth = len(self.owner.scopes)
        super().append(ctx)


class CppLowerer(L.FuncLowerer):
    def __init__(self, prog, module, src):
        super().__init__(prog, module, src)
        ctx = getattr(prog, "cur_ctx", None) or {}
        self.ctx = ctx
        self.fi = ctx.get("fi")
        self.tu = ctx.get("tu") or (self.fi.tu if self.fi is not None and getattr(self.fi, "tu", None) else None)
        self.pp = prog.pps.get(self.tu) if self.tu else None
        self.record = ctx.get("record")  # CppRecordInfo of the method being lowered
        self.lambda_rec = ctx.get("lambda")  # closure record when lowering a lambda body
        self.scopes = [[]]
        self.loops = ScopeList(self)
        self.exc_vars = {}  # catch-parameter decl id -> (kind, mojo names)
        self.err_stack = []  # names of the active `except` error variables (for `throw;`)
        self.ref_locals = set()
        if ctx.get("is_dtor") and self.record is not None:
            # C++ destroys members (in reverse) and then the base after the destructor body;
            # Mojo would destroy them at their last use, possibly before the body's side effects
            rec = self.record
            if rec.bases:
                br = prog.records.get(("struct", rec.bases[0]))
                if br is not None and getattr(br, "needs_dtor", False):
                    self.scopes[0].append(("self._base", "value"))
            for f in rec.fields:
                fr = self.rec_of(f.ctype)
                if fr is not None and getattr(fr, "needs_dtor", False) and not self.env.is_array(f.ctype):
                    self.scopes[0].append((f"self.{f.mojo_name}", "value"))

    # ------------------------------------------------------------------ helpers
    def node_of(self, did):
        if did is None:
            return None
        if self.pp is not None:
            n = self.pp.index.get(did)
            if n is not None:
                return n
        for pp in self.prog.pps.values():
            n = pp.index.get(did)
            if n is not None:
                return n
        return None

    def method_for(self, did):
        n = self.node_of(did)
        if n is None:
            return None, None
        m = n.get("mangledName")
        fi = self.prog.methods.get(m) or self.prog.funcs.get(m)
        if fi is not None and getattr(fi, "implicit", False) and getattr(fi, "kind", "") != "ctor":
            return None, n  # implicit members (operator=, ...) are Mojo built-ins
        return fi, n

    def rec_of(self, t):
        """CppRecordInfo for a (class) type, or None. Using a class that could not be
        translated makes the using function a stub too (honesty contract)."""
        r = self.env.resolve(strip_ref(t)) if t is not None else None
        if isinstance(r, T.Record):
            rec = self.prog.records.get((r.kind, r.name))
            if rec is not None and getattr(rec, "stub_reason", None) and rec is not self.record:
                raise Unsupported(f"uses stubbed class `{rec.key}` ({rec.stub_reason})")
            return rec
        return None

    def rec_mojo(self, rec):
        self.import_name("_types", rec.mojo_name)
        return rec.mojo_name

    def snippet(self, n):
        try:
            return self.src.snippet(n, self.tu or "")
        except Exception:
            return ""

    def mt(self, t):
        return self.env.mojo(t)

    def zero_of(self, t):
        t = strip_ref(t) if not isinstance(t, Ref) else t
        if isinstance(t, Ref):
            raise Unsupported("zero value of a reference")
        rec = self.rec_of(t)
        if rec is not None and getattr(rec, "is_cpp", False):
            return f"{self.mt(t)}(_zero=None)"
        r = self.env.resolve(t)
        if isinstance(r, T.Named) and self.env.is_std(r):
            return f"{self.mt(t)}()"
        return super().zero_of(t)

    # ------------------------------------------------------------------ analysis
    def analyse(self, body, params):
        super().analyse(body, params)
        local_ids = {p["id"] for p in params}
        for n in walk(body):
            if n.get("kind") == "VarDecl":
                local_ids.add(n["id"])
        for n in walk(body):
            k = n.get("kind")
            # objects of polymorphic classes (or classes whose methods leak `this`) live in
            # shadow-stack memory: they are reached through untracked pointers from
            # non-inlined code (vtable thunks), which Mojo 1.2 miscompiles for stack memory.
            if k == "VarDecl" and n.get("storageClass") not in ("static", "extern"):
                t = T.parse(n["type"]["qualType"])
                rec = self.rec_of(t) if not isinstance(t, Ref) else None
                if rec is not None and getattr(rec, "needs_heap", False):
                    self.addr_taken.add(n["id"])
                    self.slots[n["id"]] = "slot"
            if k == "LambdaExpr":
                caps = _inner(n)[1:-1]
                rec_node = _inner(n)[0]
                fields = [c for c in _inner(rec_node) if c.get("kind") == "FieldDecl"]
                for f, ce in zip(fields, caps):
                    ft = T.parse(f["type"]["qualType"])
                    d = _cast_inner(ce)
                    if isinstance(ft, Ref) and d.get("kind") == "DeclRefExpr":
                        did = d.get("referencedDecl", {}).get("id")
                        vt = T.parse(d.get("referencedDecl", {}).get("type", {}).get("qualType", "int"))
                        if did in local_ids and not isinstance(vt, Ref):
                            self.addr_taken.add(did)
                            self.slots[did] = "slot"
        # references are never shadow-stack slots: they already denote the referent
        for p in params:
            if isinstance(T.parse(p["type"]["qualType"]), Ref):
                self.slots.pop(p["id"], None)
                self.addr_taken.discard(p["id"])
        for n in walk(body):
            if n.get("kind") == "VarDecl" and isinstance(T.parse(n["type"]["qualType"]), Ref):
                self.slots.pop(n["id"], None)
                self.addr_taken.discard(n["id"])
        # locals passed to a virtual method's non-const reference parameter: the vtable slot
        # gets a pointer to them, so they must not live in Mojo stack memory
        for n in walk(body):
            if n.get("kind") in ("CXXMemberCallExpr", "CXXOperatorCallExpr"):
                inner = _inner(n)
                if n.get("kind") == "CXXMemberCallExpr":
                    me = strip_noops(inner[0]) if inner else {}
                    did = me.get("referencedMemberDecl")
                    args = inner[1:]
                else:
                    c = strip_noops(inner[0]) if inner else {}
                    if c.get("kind") == "ImplicitCastExpr":
                        c = strip_noops(_inner(c)[0])
                    did = c.get("referencedDecl", {}).get("id")
                    args = inner[2:]
                mi, _ = self.method_for(did)
                if mi is None or not getattr(mi, "vslot", None):
                    continue
                for pt, a in zip(self.func_params(mi), args):
                    if isinstance(pt, Ref) and not pt.rvalue and not pt.to.const:
                        b = self.base_decl(a)
                        if b in local_ids and b not in {p["id"] for p in params if isinstance(T.parse(p["type"]["qualType"]), Ref)}:
                            node = next((x for x in walk(body) if x.get("id") == b and x.get("kind") == "VarDecl"), None)
                            if node is not None and isinstance(T.parse(node["type"]["qualType"]), Ref):
                                continue
                            self.addr_taken.add(b)
                            self.slots[b] = "slot"
        # params mutated through C++ semantics (non-const method calls, binding to T&)
        pids = {p["id"]: p for p in params}
        for n in walk(body):
            k = n.get("kind")
            if k in ("CallExpr", "CXXMemberCallExpr", "CXXOperatorCallExpr", "CXXConstructExpr"):
                for a in _inner(n)[1 if k != "CXXConstructExpr" else 0:]:
                    a0 = a
                    while a0.get("kind") in ("ImplicitCastExpr",) and a0.get("castKind") in ("NoOp", "UncheckedDerivedToBase", "DerivedToBase"):
                        a0 = _inner(a0)[0]
                    if a0.get("valueCategory") == "lvalue":
                        b = self.base_decl(a0)
                        if b in pids:
                            self.mutated.add(b)
                if k in ("CXXMemberCallExpr",) and _inner(n):
                    me = _inner(n)[0]
                    if me.get("kind") == "MemberExpr" and not me.get("isArrow") and _inner(me):
                        b = self.base_decl(_inner(me)[0])
                        if b in pids:
                            self.mutated.add(b)
        for pid, p in pids.items():
            pt = T.parse(p["type"]["qualType"])
            if not isinstance(pt, Ref) and self.rec_of(pt) is not None:
                self.mutated.add(pid)

    def base_decl(self, n, through_index=False):
        n0 = n
        while n0.get("kind") == "ImplicitCastExpr" and n0.get("castKind") in ("UncheckedDerivedToBase", "DerivedToBase", "NoOp"):
            n0 = _inner(n0)[0]
        return super().base_decl(n0, through_index)

    # ------------------------------------------------------------------ scopes & destructors
    def stmt_list(self, items):
        self.scopes.append([])
        try:
            super().stmt_list(items)
            if not items or items[-1].get("kind") not in ("ReturnStmt", "BreakStmt", "ContinueStmt", "GotoStmt", "CXXThrowExpr"):
                self.emit_kills(self.scopes[-1])
                if len(self.scopes) == 2:
                    self.emit_kills(self.scopes[0])
        finally:
            self.scopes.pop()

    def emit_kills(self, scope):
        for name, kind in reversed(scope):
            if kind == "slot":
                self.emit(f"cpp_destroy_at({name})")
            else:
                self.emit(f"deinit({name}^)")

    def kills_from(self, depth, exclude=None):
        for sc in reversed(self.scopes[depth:]):
            self.emit_kills([x for x in sc if x[0] != exclude])

    def track_local(self, name, t, slot):
        """Locals destroyed explicitly at the end of their C++ scope: objects with destructors
        (C++ ordering is observable) and owners of heap memory that raw pointers may point
        into (`s.c_str()`, `v.data()`): Mojo would otherwise free them after their last use."""
        rec = self.rec_of(t)
        if rec is not None and (getattr(rec, "needs_dtor", False) or getattr(rec, "owns_heap", False)):
            self.scopes[-1].append((name, "slot" if slot else "value"))
        elif any(self.env.is_std(t, k) for k in ("string", "vector", "unique_ptr", "shared_ptr")):
            self.scopes[-1].append((name, "slot" if slot else "value"))

    def has_kills(self, depth=0):
        return any(sc for sc in self.scopes[depth:])

    def s_BreakStmt(self, n):
        self._kills_for_jump("break")
        super().s_BreakStmt(n)

    def s_ContinueStmt(self, n):
        self._kills_for_jump("continue")
        super().s_ContinueStmt(n)

    def _kills_for_jump(self, kind):
        for ctx in reversed(self.loops):
            if (kind == "break" and ctx.kind in ("loop", "switch")) or (kind == "continue" and ctx.kind == "loop"):
                self.kills_from(getattr(ctx, "scope_depth", len(self.scopes)))
                return

    def s_ReturnStmt(self, n):
        inner = _inner(n)
        if not self.has_kills():
            return self._return(n)
        if inner:
            e0 = _strip_temps(inner[0])
            if e0.get("kind") == "DeclRefExpr" and not isinstance(self.ret_type, Ref):
                did = e0.get("referencedDecl", {}).get("id")
                nm = self.names.get(did)
                if nm and any(x[0] == nm and x[1] == "value" for sc in self.scopes for x in sc):
                    self.kills_from(0, exclude=nm)
                    if self.has_frame():
                        self.emit("_ss[].top = _sp")
                    self.emit(f"return {nm}^")
                    return
            if isinstance(self.ret_type, Ref):
                raise Unsupported("returning a reference from a scope with destructors")
            e = self.ret_value(inner[0])
            r = self.tmp("ret")
            self.emit(f"var {r} = {e.text}")
            self.kills_from(0)
            if self.has_frame():
                self.emit("_ss[].top = _sp")
            self.emit(f"return {r}^")
            return
        self.kills_from(0)
        self._return(n)

    def ret_value(self, x):
        rt = self.ret_type
        e = self.expr(x)
        if isinstance(rt, Ref):
            return e
        e = self.typed(self.val(e), rt)
        if self.env.is_bool(rt) and not e.is_bool:
            e = E(self.cond(e), P_CMP, True)
        return e

    def return_ref(self, x):
        c = _strip_temps(x)
        while c.get("kind") == "ParenExpr":
            c = _inner(c)[0]
        if c.get("kind") == "ConditionalOperator":
            cnd, a, b = _inner(c)
            self.emit(f"if {self.cond(self.expr(cnd))}:")
            self.ind += 1
            self.return_ref(a)
            self.ind -= 1
            self.emit("else:")
            self.ind += 1
            self.return_ref(b)
            self.ind -= 1
            return
        e = self.expr(x)
        if self.fi is not None and getattr(self.fi, "ref_origin", None) == "MutUntrackedOrigin":
            self.emit(f"return addr_of({e.text})[]")
            return
        self.emit(f"return {e.text}")

    def _return(self, n):
        inner = _inner(n)
        rt = self.ret_type
        if inner and isinstance(rt, Ref) and not self.env.is_std(rt.to, "ostream"):
            if self.has_frame():
                raise Unsupported("returning a reference from a function with shadow-stack locals")
            self.return_ref(inner[0])
            return
        if inner and self.env.is_void(rt):
            # `return f();` in a void function
            self.expr_stmt(inner[0])
            if self.has_frame():
                self.emit("_ss[].top = _sp")
            self.emit("return")
            return
        return super().s_ReturnStmt(n)

    # ------------------------------------------------------------------ declarations
    def local_var(self, d):
        t = T.parse(d["type"]["qualType"])
        did = d["id"]
        sc = d.get("storageClass")
        init = _inner(d)[0] if (_inner(d) and d.get("init")) else None
        if isinstance(t, Ref) and self.env.is_std(t.to, "ostream"):
            t = t.to
        if isinstance(t, Ref):
            name = self.fresh(d.get("name") or "r")
            self.names[did] = name
            self.var_types[did] = t
            if init is None:
                raise Unsupported("reference without initialiser")
            core = _cast_inner(init)
            if core.get("valueCategory") == "lvalue" or init.get("valueCategory") == "lvalue":
                e = self.expr(init)
                self.emit(f"ref {name} = {e.text}")
                self.ref_locals.add(did)
            else:
                e = self.init_value(init, t.to)
                self.emit(f"var {name} = {e.text}")
            return
        rec = self.rec_of(t)
        is_obj = (rec is not None and getattr(rec, "is_cpp", False)) or self.env.is_std(t)
        if is_obj and sc not in ("static", "extern") and did not in self.predeclared:
            name = self.fresh(d.get("name") or "v")
            self.names[did] = name
            self.var_types[did] = t
            if init is not None:
                v = self.init_value(init, t)
            else:
                v = E(self.zero_of(t))
            if self.slots.get(did) == "slot":
                self.hoisted.append(f"var {name} = ss_alloc[{self.mt(t)}](_ss, 1)")
                self.emit(f"cpp_init_at({name}, {v.text})")
                self.track_local(name, t, True)
            else:
                self.emit(f"var {name}: {self.mt(t)} = {v.text}")
                self.track_local(name, t, False)
            return
        if self.env.is_array(t) and init is not None and init.get("kind") == "CXXConstructExpr":
            r = self.env.resolve(t)
            name = self.fresh(d.get("name") or "a")
            self.names[did] = name
            self.var_types[did] = t
            v = self.expr(init)
            if self.slots.get(did) == "array":
                el = self.mt(r.elem)
                self.hoisted.append(f"var {name} = ss_alloc[{el}](_ss, {r.size})")
                self.emit(f"for _i in range({r.size}):")
                self.emit(f"    cpp_init_at({name} + _i, {v.text})")
                return
            self.slots[did] = "local_array"
            self.emit(f"var {name} = {self.mt(t)}(fill={v.text})")
            return
        return super().local_var(d)

    def init_value(self, n, t):
        if isinstance(t, Ref):
            t = t.to
        k = n.get("kind")
        if k == "InitListExpr":
            rec = self.rec_of(t)
            if rec is not None and getattr(rec, "is_cpp", False) and not rec.aggregate:
                raise Unsupported("brace initialisation of a non-aggregate class")
        if k == "ExprWithCleanups":
            return self.init_value(_inner(n)[0], t)
        return super().init_value(n, t)

    def s_DeclStmt(self, n):
        for d in _inner(n):
            k = d.get("kind")
            if k == "VarDecl":
                self.local_var(d)
            elif k in ("RecordDecl", "TypedefDecl", "EnumDecl", "CXXRecordDecl", "TypeAliasDecl", "UsingDecl",
                       "UsingDirectiveDecl", "StaticAssertDecl", "UsingShadowDecl", "NamespaceAliasDecl"):
                pass
            else:
                raise Unsupported(f"local declaration `{k}`")

    def s_UsingDirectiveDecl(self, n):
        pass

    def expr(self, n):
        e = super().expr(n)
        # C++ comparisons / logical operators are `bool`, not C's `int`
        if e.is_bool and n.get("type", {}).get("qualType") == "bool":
            e.ctype = T.Builtin("_Bool")
        return e

    # ------------------------------------------------------------------ simple expressions
    def x_CXXBoolLiteralExpr(self, n):
        return E("True" if n.get("value") else "False", P_ATOM, True, False, T.Builtin("_Bool"))

    def x_CXXNullPtrLiteralExpr(self, n):
        return E("0", lit=True, ctype=T.Builtin("int"))

    def x_GNUNullExpr(self, n):
        return E("0", lit=True, ctype=T.Builtin("int"))

    def x_ExprWithCleanups(self, n):
        return self.expr(_inner(n)[0])

    def x_MaterializeTemporaryExpr(self, n):
        return self.expr(_inner(n)[0])

    def x_CXXBindTemporaryExpr(self, n):
        return self.expr(_inner(n)[0])

    def x_CXXDefaultArgExpr(self, n):
        if _inner(n):
            return self.expr(_inner(n)[0])
        raise Unsupported("default argument without expression")

    def x_CXXDefaultInitExpr(self, n):
        if _inner(n):
            return self.expr(_inner(n)[0])
        raise Unsupported("default member initialiser without expression")

    def x_SubstNonTypeTemplateParmExpr(self, n):
        return self.expr(_inner(n)[-1])

    def x_CXXScalarValueInitExpr(self, n):
        return E(self.zero_of(T.parse(n["type"]["qualType"])), P_POST, ctype=T.parse(n["type"]["qualType"]))

    def x_CXXStaticCastExpr(self, n):
        return self.cast(n)

    def x_CXXReinterpretCastExpr(self, n):
        return self.cast(n)

    def x_CXXConstCastExpr(self, n):
        return self.cast(n)

    def x_CXXFunctionalCastExpr(self, n):
        return self.cast(n)

    def x_CXXDynamicCastExpr(self, n):
        raise Unsupported("dynamic_cast")

    def x_CXXTypeidExpr(self, n):
        raise Unsupported("typeid")

    def x_CXXNoexceptExpr(self, n):
        return E("True" if n.get("value", True) else "False", P_ATOM, True, False, T.Builtin("_Bool"))

    def cast(self, n):
        kind = n.get("castKind")
        sub = _inner(n)[0]
        t = T.parse(n["type"]["qualType"])
        if kind in ("ConstructorConversion", "UserDefinedConversion"):
            return self.expr(sub)
        if kind in ("NoOp",) and n.get("kind") != "ImplicitCastExpr":
            return self.expr(sub)
        if kind in ("DerivedToBase", "UncheckedDerivedToBase"):
            st = T.parse(sub["type"]["qualType"])
            if self.env.is_pointer(t):
                if strip_noops(sub).get("kind") == "CXXThisExpr" and not self.lambda_rec:
                    return E(f"addr_of(self{self.base_path(self.env.pointee(st), self.env.pointee(t))})", P_POST, ctype=t)
                e = self.expr(sub)
                return E(f"{e.par(P_POST)}.cast[{self.env.pointee_mojo(self.env.pointee(t))}]()", P_POST, ctype=t)
            e = self.expr(sub)
            return E(f"{e.par(P_POST)}{self.base_path(st, t)}", P_POST, ctype=t)
        if kind in ("BaseToDerived",):
            if self.env.is_pointer(t):
                e = self.expr(sub)
                return E(f"{e.par(P_POST)}.cast[{self.env.pointee_mojo(self.env.pointee(t))}]()", P_POST, ctype=t)
            e = self.expr(sub)
            return E(f"addr_of({e.text}).cast[{self.mt(t)}]()[]", P_POST, ctype=t)
        if kind == "NullToPointer":
            return E(f"{self.mt(t)}()", P_POST, ctype=t)
        if kind == "IntegralToBoolean" and strip_noops(sub).get("kind") == "CXXNullPtrLiteralExpr":
            return E("False", P_ATOM, True, False, t)
        if kind == "Dynamic":
            raise Unsupported("dynamic_cast")
        if kind == "LValueToRValue" and self.env.is_record(t):
            return self.expr(sub)
        if kind == "PointerToBoolean":
            e = self.expr(sub)
            return E(f"Bool({e.text})", P_POST, True, False, t)
        if kind == "NoOp":
            return self.expr(sub)
        return super().cast(n)

    def base_path(self, derived_t, base_t) -> str:
        d = self.rec_of(derived_t)
        b = self.rec_of(base_t)
        if d is None or b is None:
            raise Unsupported("base-class conversion of an unknown class")
        path = ""
        cur = d
        guard = 0
        while cur is not None and cur.key != b.key and guard < 32:
            if not cur.bases:
                raise Unsupported("base-class conversion along an unknown path")
            if len(cur.bases) > 1:
                raise Unsupported("multiple inheritance")
            path += "._base"
            cur = self.prog.records.get(("struct", cur.bases[0]))
            guard += 1
        if cur is None:
            raise Unsupported("base-class conversion along an unknown path")
        return path

    # ------------------------------------------------------------------ names
    def x_DeclRefExpr(self, n):
        rd = n.get("referencedDecl", {})
        kind = rd.get("kind")
        did = rd.get("id")
        t = T.parse(n["type"]["qualType"])
        if self.lambda_rec is not None and did in self.lambda_rec.capture_of:
            fname, byref = self.lambda_rec.capture_of[did]
            return E(f"self.{fname}[]" if byref else f"self.{fname}", P_POST, ctype=t)
        if did in self.exc_vars:
            kindx, names = self.exc_vars[did]
            if kindx == "value":
                return E(names, P_ATOM, ctype=t)
            raise Unsupported("use of a std exception object other than `.what()`")
        if kind in ("VarDecl", "ParmVarDecl") and did not in self.names:
            g = self.prog.global_by_id.get(did)
            node = self.node_of(did)
            if g is None and node is not None:
                q = node.get("_qname")
                g = self.prog.globals.get(("ext", q)) or self.prog.globals.get(("member", q))
            if g is not None:
                if g.is_const_scalar:
                    self.import_name("_globals", g.field)
                    return E(g.field, P_ATOM, ctype=t)
                self.uses_globals = True
                return E(f"_G[].{g.field}", P_POST, ctype=t)
            q = (node or {}).get("_qname") or rd.get("name")
            if q in ("std::cout", "cout"):
                return E("cpp_cout()", P_POST, ctype=t)
            if q in ("std::cerr", "cerr", "std::clog"):
                return E("cpp_cerr()", P_POST, ctype=t)
            if q and q.startswith("std::"):
                raise Unsupported(f"std library object `{q}`")
        if kind == "EnumConstantDecl":
            node = self.node_of(did)
            nm = self.prog.enum_const_names.get((node or {}).get("_qname") or rd.get("name"))
            if nm is None:
                nm = ident(rd.get("name"))
            self.import_name("_types", nm)
            return E(nm, P_ATOM, ctype=T.Builtin("int"))
        if kind in ("FunctionDecl", "CXXMethodDecl"):
            fi, node = self.method_for(did)
            if fi is not None:
                return E(self.callable_ref(fi), P_ATOM, ctype=t)
            name = rd.get("name")
            q = (node or {}).get("_qname") or name
            if q in ("std::endl",):
                return E("cpp_endl", P_ATOM, ctype=t)
            if q and q.startswith("std::"):
                raise Unsupported(f"std library function `{q}` used as a value")
            return super().x_DeclRefExpr(n)
        return super().x_DeclRefExpr(n)

    def callable_ref(self, fi):
        if getattr(fi, "record", None):
            rec = self.prog.records[("struct", fi.record)]
            return f"{self.rec_mojo(rec)}.{fi.mojo_name}"
        self.import_name(fi.module, fi.mojo_name)
        return fi.mojo_name

    def fn_value(self, name, t):
        raise Unsupported("C++ function used as a function pointer")

    def cast_fn_value(self, d, t):
        rd = d.get("referencedDecl", {})
        fi, node = self.method_for(rd.get("id"))
        if fi is None or getattr(fi, "record", None):
            raise Unsupported("pointer to a non-project function")
        mname = self.callable_ref(fi)
        sig = self.env.fn_sig(t)
        slot = f"_fn_{mname}"
        self.prog.fn_values[slot] = (mname, fi.module, sig)
        self.uses_globals = True
        return E(f"_G[].{slot}", P_POST, ctype=t)

    def x_ImplicitCastExpr(self, n):
        if n.get("castKind") == "FunctionToPointerDecay":
            d = strip_noops(_inner(n)[0])
            if d.get("kind") == "DeclRefExpr" and d.get("referencedDecl", {}).get("kind") == "FunctionDecl":
                return self.cast_fn_value(d, T.parse(n["type"]["qualType"]))
        return self.cast(n)

    def address_of(self, sub, t):
        s = strip_noops(sub)
        if s.get("kind") == "DeclRefExpr":
            rd = s.get("referencedDecl", {})
            if rd.get("kind") == "FunctionDecl":
                return self.cast_fn_value(s, t)
            did = rd.get("id")
            if did in self.ref_locals or (did in self.names and isinstance(self.var_types.get(did), Ref)):
                return E(f"addr_of({self.names[did]})", P_POST, ctype=t)
        return super().address_of(sub, t)

    def x_ArraySubscriptExpr(self, n):
        """Inline arrays inside objects are indexed with the tracked `Array.unsafe_get` (c2mojo's
        `decay(arr)[i]` goes through an untracked pointer, and at -O3 Mojo 1.2 then drops the
        stores that built a temporary object: `opadd(opadd(a, b), c)` reads garbage). Arrays of
        length 1 keep c2mojo's decay: C code over-indexes those as flexible arrays."""
        base, idx = _inner(n)
        b = strip_noops(base)
        if b.get("kind") == "ImplicitCastExpr" and b.get("castKind") == "ArrayToPointerDecay":
            a = strip_noops(_inner(b)[0])
            at = self.env.resolve(T.parse(a["type"]["qualType"]))
            if a.get("kind") == "MemberExpr" and isinstance(at, T.Array) and (at.size or 0) > 1 and not self.is_fam(a):
                av = self.expr(a)
                ie = self.typed(self.val(self.expr(idx)), T.parse(idx["type"]["qualType"]))
                return E(f"{av.par(P_POST)}.unsafe_get({ie.text})", P_POST, ctype=T.parse(n["type"]["qualType"]))
        return super().x_ArraySubscriptExpr(n)

    # ------------------------------------------------------------------ this / members
    def this_lvalue(self) -> str:
        if self.lambda_rec is not None:
            if not self.lambda_rec.captures_this:
                raise Unsupported("`this` in a lambda without a this-capture")
            return "self._this[]"
        if self.record is None:
            raise Unsupported("`this` outside a method")
        return "self"

    def x_CXXThisExpr(self, n):
        t = T.parse(n["type"]["qualType"])
        if self.lambda_rec is not None:
            return E("self._this", P_POST, ctype=t)
        if self.record is None:
            raise Unsupported("`this` outside a method")
        if self.ctx.get("is_ctor"):
            raise Unsupported("`this` used as a value in a constructor")
        return E("addr_of(self)", P_POST, ctype=t)

    def deref_lvalue(self, ptr_node) -> str:
        p = strip_noops(ptr_node)
        if p.get("kind") == "ImplicitCastExpr" and p.get("castKind") == "LValueToRValue":
            pass
        if p.get("kind") == "CXXThisExpr":
            return self.this_lvalue()
        if p.get("kind") == "ImplicitCastExpr" and p.get("castKind") in ("DerivedToBase", "UncheckedDerivedToBase"):
            sub = _inner(p)[0]
            st = T.parse(sub["type"]["qualType"])
            t = T.parse(p["type"]["qualType"])
            return self.deref_lvalue(sub) + self.base_path(self.env.pointee(st), self.env.pointee(t))
        e = self.expr(p)
        return f"{e.par(P_POST)}[]"

    def x_UnaryOperator(self, n):
        if n.get("opcode") == "*":
            sub = _inner(n)[0]
            if self.env.is_func_pointer(T.parse(sub["type"]["qualType"])):
                return super().x_UnaryOperator(n)
            return E(self.deref_lvalue(sub), P_POST, ctype=T.parse(n["type"]["qualType"]))
        if n.get("opcode") == "&":
            sub = _inner(n)[0]
            s = strip_noops(sub)
            if s.get("kind") == "UnaryOperator" and s.get("opcode") == "*" and strip_noops(_inner(s)[0]).get("kind") == "CXXThisExpr":
                return self.x_CXXThisExpr(strip_noops(_inner(s)[0]))
        return super().x_UnaryOperator(n)

    def x_MemberExpr(self, n):
        base = _inner(n)[0]
        t = T.parse(n["type"]["qualType"])
        mnode = self.node_of(n.get("referencedMemberDecl"))
        if mnode is not None and mnode.get("kind") == "VarDecl":
            # static data member accessed through an object
            g = self.prog.globals.get(("member", mnode.get("_qname")))
            if g is None:
                raise Unsupported("static data member without definition")
            if g.is_const_scalar:
                self.import_name("_globals", g.field)
                return E(g.field, P_ATOM, ctype=t)
            self.uses_globals = True
            return E(f"_G[].{g.field}", P_POST, ctype=t)
        if mnode is not None and mnode.get("kind") in ("CXXMethodDecl",):
            raise Unsupported("bound member function used as a value")
        bt = T.parse(base["type"]["qualType"])
        rec_t = self.env.pointee(bt) if n.get("isArrow") else bt
        if self.env.is_std(rec_t, "pair"):
            obj = self.deref_lvalue(base) if n.get("isArrow") else self.expr(base).par(P_POST)
            return E(f"{obj}.{n.get('name')}", P_POST, ctype=t)
        if self.env.is_std(rec_t):
            raise Unsupported(f"member `{n.get('name')}` of a std library type")
        info, fld = self.member_field(n)
        fname = fld.mojo_name if fld is not None else (self.prog.field_names.get(n.get("referencedMemberDecl")) or ident(n.get("name") or ""))
        if not fname:
            raise Unsupported("anonymous member access")
        if fld is not None and fld.bitfield is not None:
            raise Unsupported("bit-field access")
        acc = f"{fname}()" if (info is not None and (info.kind == "union" or fld is not None and fld.flexible)) else fname
        if fld is not None and isinstance(fld.ctype, Ref):
            acc += "[]"  # reference data member: stored as a pointer
        if n.get("isArrow"):
            return E(f"{self.deref_lvalue(base)}.{acc}", P_POST, ctype=t)
        be = self.expr(base)
        return E(f"{be.par(P_POST)}.{acc}", P_POST, ctype=t)

    # ------------------------------------------------------------------ calls
    def arg_list(self, params, args) -> list:
        out = []
        for i, a in enumerate(args):
            pt = params[i] if i < len(params) else None
            out.append(self.arg_text(a, pt))
        return out

    def arg_text(self, a, pt) -> str:
        if pt is not None and isinstance(pt, Ref) and not pt.rvalue and not pt.to.const and not self.env.is_std(pt.to, "ostream"):
            e = self.expr(a)
            return e.text
        e = self.expr(a)
        tt = strip_ref(pt) if pt is not None else None
        if tt is not None and self.env.is_std(tt, "shared_ptr"):
            at = strip_ref(T.parse(a["type"]["qualType"]))
            if self.env.is_std(at, "shared_ptr") and canon(at.name) != canon(tt.name):
                return f"{e.par(P_POST)}.upcast[{self.mt(cparse(self.env.std_args(tt)[0]))}]()"
        if tt is not None and (self.env.is_integer(tt) or self.env.is_float(tt) or self.env.is_bool(tt)):
            e = self.typed(self.val(e), tt)
            if self.env.is_bool(tt) and not e.is_bool:
                return self.cond(e)
            return e.text
        return self.val(e).text

    def func_params(self, fi):
        ft = self.env.resolve(fi.ctype)
        return ft.params if isinstance(ft, T.Func) else []

    def x_CallExpr(self, n):
        callee, *args = _inner(n)
        c = strip_noops(callee)
        rt = T.parse(n["type"]["qualType"])
        d = None
        if c.get("kind") == "ImplicitCastExpr" and c.get("castKind") in ("FunctionToPointerDecay", "BuiltinFnToFnPtr"):
            d = strip_noops(_inner(c)[0])
        elif c.get("kind") == "DeclRefExpr":
            d = c
        if d is not None and d.get("kind") == "DeclRefExpr" and d.get("referencedDecl", {}).get("kind") in ("FunctionDecl", "CXXMethodDecl"):
            rd = d["referencedDecl"]
            fi, node = self.method_for(rd.get("id"))
            if fi is not None:
                return self.direct_call(fi, args, rt)
            q = (node or {}).get("_qname") or rd.get("name")
            if q.startswith("std::") or (node or {}).get("_scope", "").startswith("std"):
                return self.std_call(q, args, rt, n)
            name = rd.get("name")
            b = self.builtin_call(name, args, rt)
            if b is not None:
                return b
            if name in STD_MATH and len(args) >= 1:
                return self.math_call(name, args, rt)
            return self.extern_call(name, args, rt)
        if c.get("kind") == "MemberExpr" or (c.get("kind") == "ParenExpr"):
            raise Unsupported("call through a member expression")
        if c.get("kind") in ("UnresolvedLookupExpr", "CXXDependentScopeMemberExpr", "UnresolvedMemberExpr"):
            raise Unsupported("call in an uninstantiated template")
        fe = self.expr(callee)
        argt = [self.val(self.expr(a)).text for a in args]
        return E(f"{fe.par(P_POST)}.get()({', '.join(argt)})", P_POST, ctype=rt)

    def direct_call(self, fi, args, rt) -> E:
        params = self.func_params(fi)
        ft = self.env.resolve(fi.ctype)
        if isinstance(ft, T.Func) and ft.variadic:
            raise Unsupported(f"call to variadic project function `{fi.name}`")
        argt = self.arg_list(params, args)
        return E(f"{self.callable_ref(fi)}({', '.join(argt)})", P_POST, ctype=rt)

    def math_call(self, name, args, rt):
        if self.env.is_float(rt) and self.mt(rt) == "Float32" and name not in ("lround", "llround", "lrint", "llrint"):
            cname = name + "f"
        else:
            cname = name
        argt = []
        for a in args:
            e = self.typed(self.val(self.expr(a)), rt if self.env.is_float(rt) else T.Builtin("double"))
            want = "Float32" if cname.endswith("f") and cname != "erf" else "Float64"
            at = self.mt(T.parse(a["type"]["qualType"]))
            argt.append(e.text if at == want else f"{want}({e.text})")
        ret = "Float32" if cname.endswith("f") else "Float64"
        if name in ("lround", "llround", "lrint", "llrint"):
            ret = "Int64"
        call = f'external_call["{cname}", {ret}]({", ".join(argt)})'
        self.imports.add(("std.ffi", "external_call"))
        if self.mt(rt) != ret:
            call = f"{self.mt(rt)}({call})"
        return E(call, P_POST, ctype=rt)

    def x_CXXMemberCallExpr(self, n):
        callee, *args = _inner(n)
        callee = strip_noops(callee)
        rt = T.parse(n["type"]["qualType"])
        if callee.get("kind") != "MemberExpr":
            raise Unsupported(f"member call through `{callee.get('kind')}`")
        base = _inner(callee)[0]
        bt = T.parse(base["type"]["qualType"])
        arrow = callee.get("isArrow")
        obj_t = self.env.pointee(bt) if arrow else bt
        mname = callee.get("name")
        mi, mnode = self.method_for(callee.get("referencedMemberDecl"))
        bd = strip_noops(base)
        while bd.get("kind") == "ImplicitCastExpr" and bd.get("castKind") in ("UncheckedDerivedToBase", "DerivedToBase", "NoOp"):
            bd = strip_noops(_inner(bd)[0])
        if bd.get("kind") == "DeclRefExpr" and bd.get("referencedDecl", {}).get("id") in self.exc_vars:
            kindx, nm = self.exc_vars[bd["referencedDecl"]["id"]]
            if kindx == "std" and mname == "what":
                return E(nm, P_ATOM, ctype=rt)
            raise Unsupported(f"exception method `{mname}`")
        if self.env.is_std(obj_t):
            obj = self.deref_lvalue(base) if arrow else self.expr(base).par(P_POST)
            return self.std_method(obj_t, mname, obj, args, rt, n)
        if mnode is not None and mnode.get("kind") == "CXXConversionDecl":
            rec = self.rec_of(obj_t)
            if rec is not None and rec.is_lambda:
                raise Unsupported("lambda converted to a function pointer")
        if mi is None:
            rec = self.rec_of(obj_t)
            if rec is not None and rec.is_lambda and mname == "operator()":
                obj = self.deref_lvalue(base) if arrow else self.expr(base).par(P_POST)
                return E(f"{obj}({', '.join(self.val(self.expr(a)).text for a in args)})", P_POST, ctype=rt)
            raise Unsupported(f"call to untranslated method `{mname}`")
        return self.method_call(mi, base, arrow, args, rt, callee)

    def method_call(self, mi, base, arrow, args, rt, callee=None) -> E:
        params = self.func_params(mi)
        argt = self.arg_list(params, args)
        rec = self.prog.records[("struct", mi.record)]
        if mi.kind == "static":
            return E(f"{self.rec_mojo(rec)}.{mi.mojo_name}({', '.join(argt)})", P_POST, ctype=rt)
        qualified = callee is not None and "::" in self.snippet(callee)
        if mi.virtual and not qualified:
            ptr = self.object_pointer(base, arrow)
            if ptr is not None:
                intro = self.prog.records[("struct", mi.vslot_owner)]
                bt = T.parse(base["type"]["qualType"])
                st = self.env.pointee(bt) if arrow else bt
                srec = self.rec_of(st)
                p = ptr if srec is None or srec.key == intro.key else f"{ptr}.cast[{self.rec_mojo(intro)}]()"
                return E(f"{self.rec_mojo(intro)}._v_{mi.vslot}({', '.join([p] + argt)})", P_POST, ctype=rt)
        obj = self.deref_lvalue(base) if arrow else self.expr(base).par(P_POST)
        return E(f"{obj}.{mi.mojo_name}({', '.join(argt)})", P_POST, ctype=rt)

    def object_pointer(self, base, arrow) -> Optional[str]:
        """A CPtr to the object for a virtual call, or None when the dynamic type is the static type."""
        b = strip_noops(base)
        if arrow:
            if b.get("kind") == "CXXThisExpr":
                if self.lambda_rec is not None:
                    return "self._this"
                return "addr_of(self)"
            if b.get("kind") == "ImplicitCastExpr" and b.get("castKind") in ("UncheckedDerivedToBase", "DerivedToBase"):
                inner = strip_noops(_inner(b)[0])
                if inner.get("kind") == "CXXThisExpr" and self.lambda_rec is None:
                    return f"addr_of(self).cast[{self.env.pointee_mojo(self.env.pointee(T.parse(b['type']['qualType'])))}]()"
            return self.expr(base).par(P_POST)
        while b.get("kind") == "ImplicitCastExpr" and b.get("castKind") in ("UncheckedDerivedToBase", "DerivedToBase", "NoOp"):
            b = strip_noops(_inner(b)[0])
        if b.get("kind") == "DeclRefExpr":
            rd = b.get("referencedDecl", {})
            vt = T.parse(rd.get("type", {}).get("qualType", "int"))
            if rd.get("kind") == "VarDecl" and not isinstance(vt, Ref):
                return None  # an object, not a reference: static dispatch is exact
        if b.get("kind") in ("CXXTemporaryObjectExpr", "CXXConstructExpr", "MaterializeTemporaryExpr"):
            return None
        e = self.expr(base)
        return f"addr_of({e.text})"

    def x_CXXOperatorCallExpr(self, n):
        callee, *args = _inner(n)
        c = strip_noops(callee)
        if c.get("kind") == "ImplicitCastExpr" and c.get("castKind") == "FunctionToPointerDecay":
            c = strip_noops(_inner(c)[0])
        rt = T.parse(n["type"]["qualType"])
        if c.get("kind") != "DeclRefExpr":
            raise Unsupported("operator call through an expression")
        rd = c.get("referencedDecl", {})
        name = rd.get("name", "")
        fi, node = self.method_for(rd.get("id"))
        member = rd.get("kind") == "CXXMethodDecl"
        a0t = T.parse(args[0]["type"]["qualType"]) if args else None
        # std::ostream << x
        if name == "operator<<" and a0t is not None and self.env.is_std(a0t, "ostream") and fi is None:
            return self.stream_put(args[0], args[1], rt)
        if fi is None:
            if member and a0t is not None:
                rec = self.rec_of(a0t)
                if rec is not None and rec.is_lambda and name == "operator()":
                    obj = self.expr(args[0]).par(P_POST)
                    return E(f"{obj}({', '.join(self.val(self.expr(a)).text for a in args[1:])})", P_POST, ctype=rt)
            if any(self.env.is_std(T.parse(a["type"]["qualType"])) for a in args):
                return self.std_operator(name, args, rt, member, n)
            if member and a0t is not None and self.env.is_record(a0t) and name == "operator=":
                return self.assign_value(args[0], args[1], rt)
            raise Unsupported(f"call to untranslated operator `{name}`")
        if not member:
            return self.direct_call(fi, args, rt)
        obj = args[0]
        rest = args[1:]
        params = self.func_params(fi)
        argt = self.arg_list(params, rest)
        if fi.mojo_name in NATURAL_BINARY and len(rest) == 1:
            lhs = self.expr(obj)
            return E(f"{lhs.par(P_POST)}.{fi.mojo_name}({argt[0]})", P_POST, ctype=rt)
        if fi.mojo_name == "__getitem__":
            lhs = self.expr(obj)
            return E(f"{lhs.par(P_POST)}[{', '.join(argt)}]", P_POST, ctype=rt)
        if fi.mojo_name == "__call__":
            lhs = self.expr(obj)
            return E(f"{lhs.par(P_POST)}({', '.join(argt)})", P_POST, ctype=rt)
        if fi.virtual:
            return self.method_call(fi, obj, False, rest, rt)
        lhs = self.expr(obj)
        return E(f"{lhs.par(P_POST)}.{fi.mojo_name}({', '.join(argt)})", P_POST, ctype=rt)

    def assign_value(self, a, b, rt):
        rec = self.rec_of(T.parse(a["type"]["qualType"]))
        lv = self.expr(a)
        rv = self.expr(b)
        if rec is not None and getattr(rec, "custom_assign", False):
            return E(f"{lv.par(P_POST)}.op_assign({rv.text})", P_POST, ctype=rt)
        return E(f"cpp_assign({lv.text}, {rv.text})", P_POST, ctype=rt)

    # ------------------------------------------------------------------ construction
    def x_CXXConstructExpr(self, n):
        t = T.parse(n["type"]["qualType"])
        args = [a for a in _inner(n) if a.get("kind") != "CXXDefaultArgExpr" or True]
        if self.env.is_array(t):
            r = self.env.resolve(t)
            el = self.construct_default(r.elem)
            return E(el, P_POST, ctype=r.elem)
        if self.env.is_std(t):
            return self.std_construct(t, args, n)
        rec = self.rec_of(t)
        if rec is None or not getattr(rec, "is_cpp", False):
            if rec is not None and not args:
                return E(f"{self.mt(t)}()", P_POST, ctype=t)
            if rec is not None and len(args) == 1:
                return self.expr(args[0])
            raise Unsupported(f"construction of `{t}`")
        M = self.rec_mojo(rec)
        from .driver import ctor_key
        ctor_t = ctor_key(n.get("ctorType", {}).get("qualType", ""))
        ctor = rec.ctor_by_type.get(ctor_t)
        if not args:
            if n.get("zeroing") and (ctor is None or ctor.implicit):
                return E(f"{M}(_zero=None)", P_POST, ctype=t)
            return E(f"{M}()", P_POST, ctype=t)
        kind = rec.ctor_kind(ctor_t)
        if kind in ("copy", "move"):
            a = args[0]
            core = _strip_temps(a)
            if kind == "move" or a.get("valueCategory") in ("prvalue", "xvalue"):
                # moved-from temporaries: the value itself; std::move(x): a copy (C++ code may reuse x)
                if self.is_std_move(core):
                    inner = _inner(core)[1] if len(_inner(core)) > 1 else core
                    return E(f"{M}(copy={self.expr(inner).text})", P_POST, ctype=t)
                if a.get("valueCategory") == "prvalue" or core.get("kind") in ("CXXTemporaryObjectExpr", "CXXConstructExpr", "CallExpr", "CXXMemberCallExpr", "CXXOperatorCallExpr", "CXXFunctionalCastExpr"):
                    return self.expr(a)
            e = self.expr(a)
            return E(f"{M}(copy={e.text})", P_POST, ctype=t)
        if ctor is None:
            raise Unsupported(f"constructor `{ctor_t}` of `{rec.key}` not found")
        params = self.func_params(ctor)
        argt = self.arg_list(params, args)
        return E(f"{M}({', '.join(argt)})", P_POST, ctype=t)

    def is_std_tie(self, n) -> bool:
        c = _strip_temps(n)
        if c.get("kind") != "CallExpr":
            return False
        f = strip_noops(_inner(c)[0])
        if f.get("kind") == "ImplicitCastExpr":
            f = strip_noops(_inner(f)[0])
        node = self.node_of(f.get("referencedDecl", {}).get("id")) if f.get("kind") == "DeclRefExpr" else None
        return (node or {}).get("_qname", "").startswith("std::tie")

    def is_std_move(self, n) -> bool:
        if n.get("kind") != "CallExpr":
            return False
        c = strip_noops(_inner(n)[0])
        if c.get("kind") == "ImplicitCastExpr":
            c = strip_noops(_inner(c)[0])
        if c.get("kind") == "DeclRefExpr":
            node = self.node_of(c.get("referencedDecl", {}).get("id"))
            q = (node or {}).get("_qname") or ""
            return q in ("std::move", "std::forward")
        return False

    def x_CXXTemporaryObjectExpr(self, n):
        return self.x_CXXConstructExpr(n)

    def construct_default(self, t) -> str:
        rec = self.rec_of(t)
        if rec is not None and getattr(rec, "is_cpp", False):
            return f"{self.rec_mojo(rec)}()" if rec.has_default_ctor else f"{self.rec_mojo(rec)}(_zero=None)"
        return self.zero_of(t)

    def x_InitListExpr(self, n, t=None):
        t = t or T.parse(n["type"]["qualType"])
        rec = self.rec_of(t)
        if rec is not None and getattr(rec, "is_cpp", False):
            if not rec.aggregate:
                raise Unsupported("brace initialisation of a non-aggregate class")
            if rec.bases:
                raise Unsupported("aggregate initialisation of a derived class")
            items = L.init_items(n)
            vals = []
            for i, f in enumerate(rec.fields):
                if i < len(items) and isinstance(f.ctype, Ref):
                    vals.append(f"addr_of({self.expr(items[i]).text})")
                elif i < len(items):
                    vals.append(self.init_value(items[i], f.ctype).text)
                elif f.default_init is not None:
                    vals.append(self.init_value(f.default_init, f.ctype).text)
                else:
                    vals.append(self.construct_default(f.ctype) if self.rec_of(f.ctype) else self.zero_of(f.ctype))
            if not rec.fields:
                return E(f"{self.rec_mojo(rec)}()", P_POST, ctype=t)
            return E(f"{self.rec_mojo(rec)}({', '.join(vals)})", P_POST, ctype=t)
        if self.env.is_std(t, "array"):
            items = L.init_items(n)
            if len(items) == 1 and items[0].get("kind") == "InitListExpr":
                items = L.init_items(items[0])
            targs = self.env.std_args(t)
            el = cparse(targs[0])
            size = int(targs[1])
            vals = [self.typed(self.val(self.init_value(it, el)), el).text for it in items]
            vals += [self.zero_of(el)] * (size - len(vals))
            return E(f"{self.mt(t)}.of([{', '.join(vals)}])", P_POST, ctype=t)
        if self.env.is_std(t, "pair"):
            items = L.init_items(n)
            targs = self.env.std_args(t)
            if len(items) == 2:
                a = self.typed(self.val(self.init_value(items[0], cparse(targs[0]))), cparse(targs[0]))
                b = self.typed(self.val(self.init_value(items[1], cparse(targs[1]))), cparse(targs[1]))
                return E(f"{self.mt(t)}({a.text}, {b.text})", P_POST, ctype=t)
        if self.env.is_std(t):
            raise Unsupported("brace initialisation of a std library type")
        return super().x_InitListExpr(n, t)

    # ------------------------------------------------------------------ new / delete
    def x_CXXNewExpr(self, n):
        t = T.parse(n["type"]["qualType"])
        el = self.env.pointee(t)
        elm = self.env.pointee_mojo(el)
        inner = _inner(n)
        if n.get("isPlacement") or n.get("placement"):
            raise Unsupported("placement new")
        if n.get("isArray"):
            size = inner[0]
            se = self.typed(self.val(self.expr(size)), T.Builtin("long"))
            init = inner[1] if len(inner) > 1 else None
            if init is not None and init.get("kind") == "InitListExpr" and L.init_items(init):
                items = L.init_items(init)
                if init.get("array_filler") or any(it.get("kind") == "ImplicitValueInitExpr" for it in items):
                    raise Unsupported("new[] with a partial initialiser list")
                vals = [self.typed(self.val(self.init_value(it, el)), el).text for it in items]
                return E(f"cpp_new_array_list[{elm}](Int({se.text}), [{', '.join(vals)}])", P_POST, ctype=t)
            rec = self.rec_of(el)
            if rec is not None and getattr(rec, "is_cpp", False) and not rec.has_default_ctor:
                raise Unsupported("new[] of a class without a default constructor")
            return E(f"cpp_new_array_default[{elm}](Int({se.text}))", P_POST, ctype=t)
        if inner:
            v = self.init_value(inner[0], el)
            v = self.typed(self.val(v), el)
        else:
            v = E(self.construct_default(el))
        return E(f"cpp_new[{elm}]({v.text})", P_POST, ctype=t)

    def x_CXXDeleteExpr(self, n):
        sub = _inner(n)[0]
        st = T.parse(sub["type"]["qualType"])
        e = self.expr(sub)
        if n.get("isArray"):
            return E(f"cpp_delete_array({e.text})", P_POST, ctype=T.Builtin("void"))
        rec = self.rec_of(self.env.pointee(st)) if self.env.is_pointer(st) else None
        if rec is not None and getattr(rec, "virtual_dtor_owner", None):
            owner = self.prog.records[("struct", rec.virtual_dtor_owner)]
            p = e.text if owner.key == rec.key else f"{e.par(P_POST)}.cast[{self.rec_mojo(owner)}]()"
            return E(f"{self.rec_mojo(owner)}._v__delete({p})", P_POST, ctype=T.Builtin("void"))
        return E(f"cpp_delete({e.text})", P_POST, ctype=T.Builtin("void"))

    # ------------------------------------------------------------------ statements
    def expr_stmt(self, n):
        k = n.get("kind")
        if k == "ExprWithCleanups":
            return self.expr_stmt(_inner(n)[0])
        if k == "CXXThrowExpr":
            return self.throw_stmt(n)
        if k == "CXXOperatorCallExpr":
            callee = strip_noops(_inner(n)[0])
            if callee.get("kind") == "ImplicitCastExpr" and callee.get("castKind") == "FunctionToPointerDecay":
                callee = strip_noops(_inner(callee)[0])
            rd = callee.get("referencedDecl", {}) if callee.get("kind") == "DeclRefExpr" else {}
            args = _inner(n)[1:]
            if rd.get("name") == "operator=" and len(args) == 2 and self.is_std_tie(args[0]):
                tie = _strip_temps(args[0])
                targets = [self.expr(a).text for a in _inner(tie)[1:]]
                tmp = self.tmp("tie")
                self.emit(f"var {tmp} = {self.expr(args[1]).text}")
                if len(targets) != 2:
                    raise Unsupported("std::tie of more than two values")
                self.emit(f"{targets[0]} = {tmp}.first")
                self.emit(f"{targets[1]} = {tmp}.second")
                return
            if rd.get("name") == "operator=" and len(args) == 2:
                fi, _ = self.method_for(rd.get("id"))
                a0t = T.parse(args[0]["type"]["qualType"])
                rec = self.rec_of(a0t)
                if fi is None and rec is not None and not self.env.is_std(a0t) and not getattr(rec, "custom_assign", False):
                    lv = self.expr(args[0])
                    rv = self.expr(args[1])
                    self.emit(f"{lv.text} = {rv.text}")
                    return
        if k in ("CXXMemberCallExpr", "CXXOperatorCallExpr", "CXXDeleteExpr", "CallExpr") and self.env.is_void(T.parse(n["type"]["qualType"])):
            e = self.expr(n)
            self.emit(e.text)
            return
        if k in ("CXXMemberCallExpr", "CXXOperatorCallExpr"):
            e = self.expr(n)
            self.emit(f"_ = {e.text}")
            return
        return super().expr_stmt(n)

    def s_CXXForRangeStmt(self, n):
        inner = _inner(n)
        # [init?, range DeclStmt, begin DeclStmt, end DeclStmt, cond, inc, loopvar DeclStmt, body]
        init, rng, beg, end, cond, inc, loopvar, body = (inner + [{}] * 8)[:8]
        if init:
            self.stmt(init)
        rvar = _inner(rng)[0]
        rinit = _inner(rvar)[0] if _inner(rvar) else None
        rt = T.parse(rvar["type"]["qualType"])
        # fast path: a C array or a std::vector / std::array / std::string range -> index loop
        rinit_core = _strip_temps(rinit) if rinit is not None else None
        rtt = strip_ref(rt)
        lv = _inner(loopvar)[0]
        lvt = T.parse(lv["type"]["qualType"])
        indexable = self.env.is_array(rtt) or self.env.is_std(rtt, "vector") or self.env.is_std(rtt, "array") or self.env.is_std(rtt, "string")
        if indexable and rinit_core is not None and rinit_core.get("valueCategory") == "lvalue" and self.env.resolve(rtt) is not None:
            re_ = self.expr(rinit)
            rname = self.tmp("rng")
            self.emit(f"ref {rname} = {re_.text}")
            if self.env.is_array(rtt):
                r = self.env.resolve(rtt)
                n_text = str(r.size)
                if r.size is None:
                    raise Unsupported("range-for over an array of unknown size")
                if strip_noops(rinit_core).get("kind") == "DeclRefExpr" and self.slots.get(strip_noops(rinit_core).get("referencedDecl", {}).get("id")) == "array":
                    elem = f"{rname}[{{i}}]"
                elif strip_noops(rinit_core).get("kind") == "DeclRefExpr" and self.slots.get(strip_noops(rinit_core).get("referencedDecl", {}).get("id")) == "local_array":
                    elem = f"{rname}.unsafe_get({{i}})"
                else:
                    elem = f"decay({rname})[{{i}}]"
            else:
                n_text = f"Int({rname}.size())"
                elem = f"{rname}[{{i}}]"
            iv = self.tmp("i")
            self.emit(f"for {iv} in range({n_text}):")
            ctx = LoopCtx("loop")
            self.loops.append(ctx)
            self.ind += 1
            self.scopes.append([])
            name = self.fresh(lv.get("name") or "x")
            self.names[lv["id"]] = name
            self.var_types[lv["id"]] = lvt
            ev = elem.format(i=iv)
            if isinstance(lvt, Ref):
                self.emit(f"ref {name} = {ev}")
                self.ref_locals.add(lv["id"])
            else:
                lvinit = _inner(lv)[0] if _inner(lv) else None
                if lvinit is not None and self.rec_of(lvt) is not None and _strip_temps(lvinit).get("kind") == "CXXConstructExpr" and _inner(_strip_temps(lvinit)):
                    rec = self.rec_of(lvt)
                    self.emit(f"var {name}: {self.mt(lvt)} = {self.rec_mojo(rec)}(copy={ev})")
                else:
                    conv = ev
                    et = T.parse(lvinit["type"]["qualType"]) if lvinit is not None else lvt
                    if lvinit is not None and lvinit.get("kind") == "ImplicitCastExpr" and lvinit.get("castKind") not in ("LValueToRValue", "NoOp"):
                        conv = f"{self.mt(lvt)}({ev})"
                    self.emit(f"var {name}: {self.mt(lvt)} = {conv}")
                self.track_local(name, lvt, False)
            start = len(self.lines)
            self.block(body)
            if len(self.lines) == start:
                self.emit("pass")
            self.scopes.pop()
            self.ind -= 1
            self.loops.pop()
            self.emit_post(ctx)
            return
        # general path: the begin/end/++ statements clang already spelled out
        self.stmt(rng)
        self.stmt(beg)
        self.stmt(end)
        saved, self.lines = self.lines, []
        saved_ind, self.ind = self.ind, 0
        self.expr_stmt(inc)
        inc_lines, self.lines, self.ind = self.lines, saved, saved_ind
        self.emit(f"while {self.cond(self.expr(cond))}:")
        ctx = LoopCtx("loop", inc_lines)
        self.loops.append(ctx)
        self.ind += 1
        self.scopes.append([])
        self.stmt(loopvar)
        start = len(self.lines)
        self.block(body)
        self.emit_kills(self.scopes[-1])
        self.scopes.pop()
        for l in inc_lines:
            self.emit(l)
        self.ind -= 1
        self.loops.pop()
        self.emit_post(ctx)

    def s_WhileStmt(self, n):
        cond, body = _inner(n)[-2], _inner(n)[-1]
        c = strip_noops(cond)
        if c.get("kind") == "BinaryOperator" and c.get("opcode") == ",":
            # `while (a = f(), cond(a))`: evaluate the side effects at the top of every iteration
            parts = []
            x = c
            while x.get("kind") == "BinaryOperator" and x.get("opcode") == ",":
                parts.insert(0, _inner(x)[1])
                x = strip_noops(_inner(x)[0])
            parts.insert(0, x)
            self.emit("while True:")
            ctx = LoopCtx("loop")
            self.loops.append(ctx)
            self.ind += 1
            for p in parts[:-1]:
                self.expr_stmt(p)
            self.emit(f"if not ({self.cond(self.expr(parts[-1]))}):")
            self.emit("    break")
            start = len(self.lines)
            self.block(body)
            self.ind -= 1
            self.loops.pop()
            self.emit_post(ctx)
            return
        return super().s_WhileStmt(n)

    # ------------------------------------------------------------------ lambdas
    def x_LambdaExpr(self, n):
        t = T.parse(n["type"]["qualType"])
        rec = self.rec_of(t)
        if rec is None or not rec.is_lambda:
            raise Unsupported("lambda (closure type not collected)")
        if rec.lambda_unsupported:
            raise Unsupported(rec.lambda_unsupported)
        caps = _inner(n)[1:-1]
        vals = []
        for ci, ((fname, byref, did, cty), ce) in enumerate(zip(rec.captures, caps)):
            if ci in rec.init_capture_exprs:
                if byref:
                    raise Unsupported("by-reference init-capture")
                vals.append(self.typed(self.val(self.init_value(ce, cty)), cty).text)
                continue
            if fname == "_this":
                if self.lambda_rec is not None:
                    vals.append("self._this")
                else:
                    vals.append("addr_of(self)")
                continue
            if byref:
                d = _cast_inner(ce)
                if self.lambda_rec is not None and did in self.lambda_rec.capture_of:
                    f2, br2 = self.lambda_rec.capture_of[did]
                    vals.append(f"self.{f2}" if br2 else f"addr_of(self.{f2})")
                elif did in self.names and self.slots.get(did) == "slot":
                    vals.append(self.names[did])
                else:
                    e = self.expr(d)
                    vals.append(f"addr_of({e.text})")
            else:
                vals.append(self.init_value(ce, cty).text)
        return E(f"{self.rec_mojo(rec)}({', '.join(vals)})", P_POST, ctype=t)

    # ------------------------------------------------------------------ exceptions
    def throw_stmt(self, n):
        inner = _inner(n)
        if not inner:
            if not self.err_stack:
                raise Unsupported("`throw;` outside a catch handler")
            self.emit(f"raise {self.err_stack[-1]}^")
            return
        x = _strip_temps(inner[0])
        xt = T.parse(inner[0]["type"]["qualType"])
        q = canon(strip_ref(xt).name) if isinstance(strip_ref(xt), T.Named) else None
        if q in EXC_HIERARCHY:
            args = _inner(x) if x.get("kind") in ("CXXConstructExpr", "CXXTemporaryObjectExpr") else []
            if x.get("kind") == "CXXFunctionalCastExpr":
                x2 = _strip_temps(_inner(x)[0])
                args = _inner(x2)
            if len(args) != 1:
                raise Unsupported(f"throw of `{q}` with {len(args)} constructor arguments")
            at = T.parse(args[0]["type"]["qualType"])
            e = self.expr(args[0])
            msg = f"{e.par(P_POST)}.c_str()" if self.env.is_std(at, "string") else e.text
            self.emit(f'raise cpp_exception("{q}", {msg})')
            return
        if self.env.is_integer(xt) or self.env.is_float(xt) or self.env.is_bool(xt):
            e = self.typed(self.val(self.expr(inner[0])), xt)
            self.emit(f'raise cpp_exception_value("{canon(str(self.mt(xt)))}", Float64({e.text}))')
            return
        if self.env.is_pointer(xt) and self.mt(self.env.pointee(xt)) == "Int8":
            e = self.expr(inner[0])
            self.emit(f'raise cpp_exception("const char*", {e.text})')
            return
        rec = self.rec_of(xt)
        if rec is not None and getattr(rec, "is_cpp", False):
            e = self.expr(inner[0])
            self.emit(f'raise cpp_exception_object("{rec.key}", cpp_new[{self.rec_mojo(rec)}]({e.text}).addr())')
            return
        raise Unsupported(f"throw of type `{xt}`")

    def x_CXXThrowExpr(self, n):
        raise Unsupported("throw used as an expression")

    def s_CXXTryStmt(self, n):
        inner = _inner(n)
        body, handlers = inner[0], inner[1:]
        err = self.tmp("err")
        self.emit("try:")
        self.ind += 1
        self.block(body)
        self.ind -= 1
        self.emit(f"except {err}:")
        self.ind += 1
        self.err_stack.append(err)
        tag = self.tmp("tag")
        self.emit(f"var {tag} = cpp_exception_tag({err})")
        first = True
        catch_all = False
        for h in handlers:
            hi = _inner(h)
            decl = hi[0] if hi and hi[0].get("kind") == "VarDecl" else None
            hbody = hi[-1]
            if decl is None:
                cond = "True"
                catch_all = True
            else:
                dt = strip_ref(T.parse(decl["type"]["qualType"]))
                cond = self.catch_cond(tag, dt)
            self.emit(f"{'if' if first else 'elif'} {cond}:")
            first = False
            self.ind += 1
            if decl is not None:
                self.bind_catch(decl, err)
            self.block(hbody)
            self.ind -= 1
            if catch_all:
                break
        if not catch_all:
            self.emit("else:")
            self.emit(f"    raise {err}^")
        self.err_stack.pop()
        self.ind -= 1

    def catch_cond(self, tag, dt) -> str:
        q = canon(dt.name) if isinstance(dt, T.Named) else None
        if q in EXC_HIERARCHY:
            tags = [k for k in EXC_HIERARCHY if self._exc_derives(k, q)]
            return " or ".join(f'{tag} == "{k}"' for k in tags)
        if self.env.is_integer(dt) or self.env.is_float(dt) or self.env.is_bool(dt):
            return f'{tag} == "{self.mt(dt)}"'
        if self.env.is_pointer(dt) and self.mt(self.env.pointee(dt)) == "Int8":
            return f'{tag} == "const char*"'
        rec = self.rec_of(dt)
        if rec is not None and getattr(rec, "is_cpp", False):
            keys = [r.key for r in self.prog.records.values() if getattr(r, "is_cpp", False) and self._rec_derives(r, rec.key)]
            return " or ".join(f'{tag} == "{k}"' for k in keys)
        raise Unsupported(f"catch of type `{dt}`")

    def _exc_derives(self, k, base):
        while k is not None:
            if k == base:
                return True
            k = EXC_HIERARCHY.get(k)
        return False

    def _rec_derives(self, r, base_key):
        guard = 0
        while r is not None and guard < 32:
            if r.key == base_key:
                return True
            r = self.prog.records.get(("struct", r.bases[0])) if r.bases else None
            guard += 1
        return False

    def bind_catch(self, decl, err):
        dt0 = T.parse(decl["type"]["qualType"])
        dt = strip_ref(dt0)
        q = canon(dt.name) if isinstance(dt, T.Named) else None
        name = self.fresh(decl.get("name") or "e")
        if q in EXC_HIERARCHY:
            self.emit(f"var {name} = cpp_exception_cstr({err})")
            self.exc_vars[decl["id"]] = ("std", name)
            return
        if self.env.is_integer(dt) or self.env.is_float(dt) or self.env.is_bool(dt):
            self.emit(f"var {name}: {self.mt(dt)} = {self.mt(dt)}(cpp_exception_number({err}))")
            self.names[decl["id"]] = name
            self.var_types[decl["id"]] = dt
            return
        if self.env.is_pointer(dt):
            self.emit(f"var {name} = cpp_exception_cstr({err})")
            self.names[decl["id"]] = name
            self.var_types[decl["id"]] = dt
            return
        rec = self.rec_of(dt)
        if rec is not None:
            self.emit(f"ref {name} = CPtr[{self.rec_mojo(rec)}](addr=cpp_exception_address({err}))[]")
            self.names[decl["id"]] = name
            self.ref_locals.add(decl["id"])
            self.var_types[decl["id"]] = dt0
            return
        raise Unsupported(f"catch parameter of type `{dt}`")

    # ------------------------------------------------------------------ std library
    def std_convert(self, e: E, node, target_t) -> E:
        """Convert a non-std value to a std type (e.g. `const char *` -> std::string)."""
        if self.env.is_std(target_t, "string"):
            return E(f"CppString({e.text})", P_POST, ctype=target_t)
        return e

    def stream_put(self, os_node, x, rt) -> E:
        os = self.expr(os_node)
        xt = T.parse(x["type"]["qualType"])
        xs = strip_ref(xt)
        # manipulators: std::endl, std::fixed, ...
        xc = strip_noops(x)
        if xc.get("kind") == "ImplicitCastExpr" and xc.get("castKind") == "FunctionToPointerDecay":
            d = strip_noops(_inner(xc)[0])
            node = self.node_of(d.get("referencedDecl", {}).get("id"))
            q = (node or {}).get("_qname") or d.get("referencedDecl", {}).get("name")
            m = {"std::endl": "cpp_endl", "std::fixed": "cpp_fixed", "std::scientific": "cpp_scientific",
                 "std::defaultfloat": "cpp_defaultfloat", "std::flush": "cpp_flush", "std::boolalpha": "cpp_boolalpha",
                 "std::noboolalpha": "cpp_noboolalpha", "std::left": "cpp_left", "std::right": "cpp_right",
                 "std::hex": "cpp_hex", "std::dec": "cpp_dec"}.get(q)
            if m is None:
                raise Unsupported(f"stream manipulator `{q}`")
            return E(f"{m}({os.text})", P_POST, ctype=rt)
        if isinstance(xs, T.Named) and canon(xs.name).startswith("std::__iom_t"):
            # setprecision / setw: `std::__iom_t5` etc carry the argument in a call
            xcall = _strip_temps(x)
            if xcall.get("kind") == "CallExpr":
                c = strip_noops(_inner(xcall)[0])
                if c.get("kind") == "ImplicitCastExpr":
                    c = strip_noops(_inner(c)[0])
                node = self.node_of(c.get("referencedDecl", {}).get("id"))
                q = (node or {}).get("_qname")
                arg = self.typed(self.val(self.expr(_inner(xcall)[1])), T.Builtin("int"))
                m = {"std::setprecision": "cpp_setprecision", "std::setw": "cpp_setw", "std::setfill": "cpp_setfill"}.get(q)
                if m:
                    return E(f"{m}({os.text}, {arg.text})", P_POST, ctype=rt)
            raise Unsupported("stream manipulator with arguments")
        e = self.expr(x)
        r = self.env.resolve(xs)
        if self.env.is_std(xs, "string"):
            return E(f"cpp_put_str({os.text}, {e.text})", P_POST, ctype=rt)
        if isinstance(r, T.Builtin):
            if r.name in ("char", "signed char", "unsigned char"):
                return E(f"cpp_put_char({os.text}, Int8({self.typed(self.val(e), xs).text}))", P_POST, ctype=rt)
            if r.name == "_Bool":
                return E(f"cpp_put_bool({os.text}, {self.cond(e) if not e.is_bool else e.text})", P_POST, ctype=rt)
            if r.name in T.FLOATS:
                if r.name == "float":
                    return E(f"cpp_put_float({os.text}, Float64({self.typed(self.val(e), xs).text}))", P_POST, ctype=rt)
                return E(f"cpp_put_double({os.text}, Float64({self.typed(self.val(e), xs).text}))", P_POST, ctype=rt)
            if self.env.is_integer(r):
                fn = "cpp_put_int" if self.env.is_signed(r) else "cpp_put_uint"
                cast = "Int64" if self.env.is_signed(r) else "UInt64"
                return E(f"{fn}({os.text}, {cast}({self.typed(self.val(e), xs).text}))", P_POST, ctype=rt)
        if isinstance(r, T.Enum):
            return E(f"cpp_put_int({os.text}, Int64({e.text}))", P_POST, ctype=rt)
        if isinstance(r, T.Pointer):
            pt = self.env.resolve(r.to)
            if isinstance(pt, T.Builtin) and pt.name in ("char", "signed char", "unsigned char"):
                return E(f"cpp_put_cstr({os.text}, {e.par(P_POST)}.cast[Int8]())", P_POST, ctype=rt)
            return E(f"cpp_put_ptr({os.text}, {e.par(P_POST)}.addr())", P_POST, ctype=rt)
        raise Unsupported(f"stream output of `{xt}`")

    def std_construct(self, t, args, n) -> E:
        sk = std_kind(strip_ref(t).name)
        kind, targs = sk
        M = self.mt(t)
        ctor_t = canon(n.get("ctorType", {}).get("qualType", ""))
        args = [a for a in args if a.get("kind") != "CXXDefaultArgExpr"]
        if not args:
            return E(f"{M}()", P_POST, ctype=t)
        a0 = args[0]
        a0t = T.parse(a0["type"]["qualType"])
        if kind == "shared_ptr" and len(args) == 1 and self.env.is_std(a0t, "shared_ptr") and canon(strip_ref(a0t).name) != canon(strip_ref(t).name):
            # shared_ptr<Derived> -> shared_ptr<Base>
            core = _strip_temps(a0)
            src = _inner(core)[1] if self.is_std_move(core) else a0
            return E(f"{self.expr(src).par(P_POST)}.upcast[{self.mt(cparse(targs[0]))}]()", P_POST, ctype=t)
        if len(args) == 1 and self.env.is_std(a0t) and canon(strip_ref(a0t).name) == canon(strip_ref(t).name):
            core = _strip_temps(a0)
            if self.is_std_move(core):
                inner = _inner(core)[1]
                if kind == "unique_ptr":
                    return E(f"{self.expr(inner).par(P_POST)}.take()", P_POST, ctype=t)
                return E(f"{M}(copy={self.expr(inner).text})", P_POST, ctype=t)
            if a0.get("valueCategory") == "prvalue" or core.get("kind") in ("CXXTemporaryObjectExpr", "CXXConstructExpr", "CallExpr", "CXXMemberCallExpr", "CXXOperatorCallExpr", "CXXFunctionalCastExpr"):
                return self.expr(a0)
            if kind == "unique_ptr":
                raise Unsupported("copy of a std::unique_ptr")
            return E(f"{M}(copy={self.expr(a0).text})", P_POST, ctype=t)
        if kind == "string":
            if len(args) == 1 and self.env.is_pointer(a0t):
                return E(f"CppString({self.expr(a0).text})", P_POST, ctype=t)
            if len(args) == 2 and self.env.is_integer(a0t):
                n_ = self.typed(self.val(self.expr(args[0])), a0t)
                c = self.typed(self.val(self.expr(args[1])), T.parse(args[1]["type"]["qualType"]))
                return E(f"CppString(n=Int({n_.text}), c=Int8({c.text}))", P_POST, ctype=t)
            if len(args) == 2 and self.env.is_pointer(a0t):
                p = self.expr(args[0])
                n_ = self.typed(self.val(self.expr(args[1])), T.parse(args[1]["type"]["qualType"]))
                return E(f"CppString({p.text}, Int({n_.text}))", P_POST, ctype=t)
            raise Unsupported(f"std::string constructor `{ctor_t}`")
        if kind == "vector":
            el = cparse(targs[0])
            if a0.get("kind") == "CXXStdInitializerListExpr" or _strip_temps(a0).get("kind") == "CXXStdInitializerListExpr":
                il = _strip_temps(a0)
                arr = _strip_temps(_inner(il)[0])
                items = L.init_items(arr) if arr.get("kind") == "InitListExpr" else []
                vals = [self.typed(self.val(self.init_value(it, el)), el).text for it in items]
                return E(f"{M}.of([{', '.join(vals)}])", P_POST, ctype=t)
            if self.env.is_integer(a0t):
                n_ = self.typed(self.val(self.expr(args[0])), a0t)
                if len(args) == 1:
                    return E(f"{M}(Int({n_.text}), {self.construct_default(el)})", P_POST, ctype=t)
                v = self.typed(self.val(self.expr(args[1])), el)
                return E(f"{M}(Int({n_.text}), {v.text})", P_POST, ctype=t)
            raise Unsupported(f"std::vector constructor `{ctor_t}`")
        if kind in ("unique_ptr", "shared_ptr"):
            if self.env.is_pointer(a0t):
                return E(f"{M}({self.expr(a0).text})", P_POST, ctype=t)
        if kind == "pair" and len(args) == 2:
            a = self.typed(self.val(self.expr(args[0])), cparse(targs[0]))
            b = self.typed(self.val(self.expr(args[1])), cparse(targs[1]))
            return E(f"{M}({a.text}, {b.text})", P_POST, ctype=t)
        raise Unsupported(f"construction of `{strip_ref(t).name}`")

    def std_method(self, obj_t, mname, obj, args, rt, n) -> E:
        kind, targs = std_kind(strip_ref(obj_t).name)
        ats = [T.parse(a["type"]["qualType"]) for a in args]

        def av(i, t=None):
            e = self.val(self.expr(args[i]))
            return self.typed(e, t or ats[i]).text

        if kind == "vector":
            el = cparse(targs[0])
            simple = {"size": "size", "empty": "empty", "clear": "clear", "pop_back": "pop_back", "front": "front",
                      "back": "back", "data": "data", "begin": "begin", "end": "end", "capacity": "capacity",
                      "shrink_to_fit": "shrink_to_fit"}
            if mname in simple and not args:
                return E(f"{obj}.{simple[mname]}()", P_POST, ctype=rt)
            if mname in ("push_back", "emplace_back") and len(args) == 1:
                a = _strip_temps(args[0]) if mname == "push_back" else args[0]
                v = self.typed(self.val(self.expr(args[0])), el)
                return E(f"{obj}.push_back({v.text})", P_POST, ctype=rt)
            if mname == "emplace_back":
                rec = self.rec_of(el)
                if rec is not None:
                    raise Unsupported("emplace_back with constructor arguments")
            if mname in ("at", "operator[]") and len(args) == 1:
                return E(f"{obj}[{av(0)}]", P_POST, ctype=rt)
            if mname == "resize" and len(args) in (1, 2):
                v = av(1, el) if len(args) == 2 else self.construct_default(el)
                return E(f"{obj}.resize(Int({av(0)}), {v})", P_POST, ctype=rt)
            if mname == "reserve" and len(args) == 1:
                return E(f"{obj}.reserve(Int({av(0)}))", P_POST, ctype=rt)
            if mname == "insert" and len(args) == 2:
                return E(f"{obj}.insert({self.expr(args[0]).text}, {av(1, el)})", P_POST, ctype=rt)
            if mname == "erase" and len(args) == 1:
                return E(f"{obj}.erase({self.expr(args[0]).text})", P_POST, ctype=rt)
            if mname == "erase" and len(args) == 2:
                return E(f"{obj}.erase_range({self.expr(args[0]).text}, {self.expr(args[1]).text})", P_POST, ctype=rt)
            if mname == "assign" and len(args) == 2 and self.env.is_integer(ats[0]):
                return E(f"{obj}.assign(Int({av(0)}), {av(1, el)})", P_POST, ctype=rt)
            if mname == "swap" and len(args) == 1:
                return E(f"{obj}.swap({self.expr(args[0]).text})", P_POST, ctype=rt)
        if kind == "string":
            if mname in ("size", "length", "empty", "c_str", "data", "clear", "begin", "end", "front", "back", "pop_back") and not args:
                m = {"length": "size"}.get(mname, mname)
                return E(f"{obj}.{m}()", P_POST, ctype=rt)
            if mname in ("at", "operator[]") and len(args) == 1:
                return E(f"{obj}[{av(0)}]", P_POST, ctype=rt)
            if mname in ("append", "operator+=") and len(args) == 1:
                return E(f"{obj}.append({self.str_arg(args[0])})", P_POST, ctype=rt)
            if mname == "push_back" and len(args) == 1:
                return E(f"{obj}.push_back(Int8({av(0)}))", P_POST, ctype=rt)
            if mname == "substr" and len(args) in (1, 2):
                n2 = f", Int({av(1)})" if len(args) == 2 else ""
                return E(f"{obj}.substr(Int({av(0)}){n2})", P_POST, ctype=rt)
            if mname in ("find", "rfind") and len(args) in (1, 2):
                pos = f", Int({av(1)})" if len(args) == 2 else ""
                return E(f"{obj}.{mname}({self.str_arg(args[0])}{pos})", P_POST, ctype=rt)
            if mname == "compare" and len(args) == 1:
                return E(f"{obj}.compare({self.str_arg(args[0])})", P_POST, ctype=rt)
            if mname == "resize" and len(args) in (1, 2):
                c = f", Int8({av(1)})" if len(args) == 2 else ""
                return E(f"{obj}.resize(Int({av(0)}){c})", P_POST, ctype=rt)
            if mname == "reserve":
                return E(f"{obj}.reserve(Int({av(0)}))", P_POST, ctype=rt)
            if mname == "insert" and len(args) == 2 and self.env.is_integer(ats[0]):
                return E(f"{obj}.insert(Int({av(0)}), {self.str_arg(args[1])})", P_POST, ctype=rt)
            if mname == "erase" and len(args) in (1, 2) and all(self.env.is_integer(a) for a in ats):
                n2 = f", Int({av(1)})" if len(args) == 2 else ""
                return E(f"{obj}.erase(Int({av(0)}){n2})", P_POST, ctype=rt)
        if kind == "array":
            if mname in ("size", "data", "begin", "end", "front", "back", "empty") and not args:
                return E(f"{obj}.{mname}()", P_POST, ctype=rt)
            if mname in ("at", "operator[]") and len(args) == 1:
                return E(f"{obj}[{av(0)}]", P_POST, ctype=rt)
            if mname == "fill" and len(args) == 1:
                return E(f"{obj}.fill({av(0, cparse(targs[0]))})", P_POST, ctype=rt)
        if kind == "unique_ptr":
            if mname in ("get", "release") and not args:
                return E(f"{obj}.{mname}()", P_POST, ctype=rt)
            if mname == "reset":
                v = self.expr(args[0]).text if args else ""
                return E(f"{obj}.reset({v})", P_POST, ctype=rt)
            if mname == "operator bool":
                return E(f"Bool({obj}.get())", P_POST, True, False, rt)
        if kind == "shared_ptr":
            if mname == "get" and not args:
                return E(f"{obj}.get()", P_POST, ctype=rt)
            if mname == "use_count" and not args:
                return E(f"{obj}.use_count()", P_POST, ctype=rt)
            if mname == "reset" and not args:
                return E(f"{obj}.reset()", P_POST, ctype=rt)
            if mname == "operator bool":
                return E(f"Bool({obj}.get())", P_POST, True, False, rt)
        if kind == "ostream":
            if mname == "flush":
                return E(f"cpp_flush({obj})", P_POST, ctype=rt)
            if mname == "precision" and len(args) == 1:
                return E(f"cpp_setprecision({obj}, {av(0)})", P_POST, ctype=rt)
        if kind == "pair" and mname == "operator=":
            return E(f"cpp_assign({obj}, {self.expr(args[0]).text})", P_POST, ctype=rt)
        raise Unsupported(f"std::{kind} method `{mname}`")

    def str_arg(self, a) -> str:
        at = T.parse(a["type"]["qualType"])
        e = self.expr(a)
        if self.env.is_std(at, "string"):
            return e.text
        if self.env.is_pointer(at) or self.env.is_array(at):
            return f"CppString({e.text})"
        r = self.env.resolve(strip_ref(at))
        if isinstance(r, T.Builtin) and r.name in ("char", "signed char", "unsigned char"):
            return f"CppString(n=1, c=Int8({self.typed(self.val(e), at).text}))"
        raise Unsupported(f"string argument of type `{at}`")

    def std_operator(self, name, args, rt, member, n) -> E:
        ats = [T.parse(a["type"]["qualType"]) for a in args]
        a0 = args[0]
        k0 = std_kind(strip_ref(ats[0]).name)[0] if self.env.is_std(ats[0]) else None
        # iterators are CPtr: their operators are pointer operators
        if k0 == "iter" or (len(ats) > 1 and self.env.is_std(ats[1], "iter")):
            e0 = self.expr(a0)
            if name == "operator*" and len(args) == 1:
                return E(f"{e0.par(P_POST)}[]", P_POST, ctype=rt)
            if name == "operator->" and len(args) == 1:
                return e0
            if name in ("operator++", "operator--"):
                post = len(args) == 2
                fn = ("post_" if post else "pre_") + ("inc" if name == "operator++" else "dec")
                return E(f"{fn}({e0.text})", P_POST, ctype=rt)
            if name in ("operator==", "operator!=", "operator<", "operator>", "operator<=", "operator>="):
                e1 = self.expr(args[1])
                return E(f"{e0.par(P_CMP + 1)} {name[8:]} {e1.par(P_CMP + 1)}", P_CMP, True, False, T.Builtin("int"))
            if name in ("operator+", "operator-") and len(args) == 2:
                e1 = self.expr(args[1])
                if self.env.is_std(ats[1], "iter"):
                    return E(f"Int64({e0.par(P_ADD)} - {e1.par(P_ADD + 1)})", P_POST, ctype=rt)
                e1 = self.typed(self.val(e1), ats[1])
                return E(f"{e0.par(P_ADD)} {name[8:]} {e1.par(P_ADD + 1)}", P_ADD, ctype=rt)
            if name in ("operator+=", "operator-="):
                e1 = self.typed(self.val(self.expr(args[1])), ats[1])
                return E(f"c_set({e0.text}, {e0.par(P_ADD)} {name[8]} {e1.par(P_ADD + 1)})", P_POST, ctype=rt)
            if name == "operator[]":
                e1 = self.typed(self.val(self.expr(args[1])), ats[1])
                return E(f"{e0.par(P_POST)}[{e1.text}]", P_POST, ctype=rt)
            raise Unsupported(f"iterator operator `{name}`")
        if member and k0 in ("vector", "string", "array"):
            obj = self.expr(a0).par(P_POST)
            if name == "operator[]":
                return E(f"{obj}[{self.typed(self.val(self.expr(args[1])), ats[1]).text}]", P_POST, ctype=rt)
            if name == "operator=":
                if k0 == "string":
                    return E(f"cpp_assign({obj}, {self.str_arg(args[1]) if not self.env.is_std(ats[1], 'string') else self.expr(args[1]).text})", P_POST, ctype=rt)
                return E(f"cpp_assign({obj}, {self.expr(args[1]).text})", P_POST, ctype=rt)
            if name == "operator+=" and k0 == "string":
                return E(f"{obj}.append({self.str_arg(args[1])})", P_POST, ctype=rt)
            return self.std_method(ats[0], name, obj, args[1:], rt, n)
        if k0 == "shared_ptr" and member:
            obj = self.expr(a0).par(P_POST)
            if name == "operator*":
                return E(f"{obj}.get()[]", P_POST, ctype=rt)
            if name == "operator->":
                return E(f"{obj}.get()", P_POST, ctype=rt)
            if name == "operator=":
                a1t = ats[1]
                src = args[1]
                core = _strip_temps(src)
                if self.is_std_move(core):
                    src = _inner(core)[1]
                    a1t = T.parse(src["type"]["qualType"])
                v = self.expr(src).text
                if self.env.is_std(a1t, "shared_ptr") and canon(strip_ref(a1t).name) != canon(strip_ref(ats[0]).name):
                    v = f"{self.expr(src).par(P_POST)}.upcast[{self.mt(cparse(self.env.std_args(ats[0])[0]))}]()"
                return E(f"cpp_assign({obj}, {v})", P_POST, ctype=rt)
        if k0 == "unique_ptr" and member:
            obj = self.expr(a0).par(P_POST)
            if name == "operator*":
                return E(f"{obj}.get()[]", P_POST, ctype=rt)
            if name == "operator->":
                return E(f"{obj}.get()", P_POST, ctype=rt)
            if name == "operator=":
                core = _strip_temps(args[1])
                if self.is_std_move(core):
                    return E(f"cpp_assign({obj}, {self.expr(_inner(core)[1]).par(P_POST)}.take())", P_POST, ctype=rt)
                if self.is_null(args[1]) or strip_noops(args[1]).get("kind") == "CXXNullPtrLiteralExpr":
                    return E(f"{obj}.reset()", P_POST, ctype=rt)
                return E(f"cpp_assign({obj}, {self.expr(args[1]).text})", P_POST, ctype=rt)
        # free string operators
        strs = [self.env.is_std(t, "string") for t in ats]
        if any(strs) and name in ("operator+", "operator==", "operator!=", "operator<", "operator>", "operator<=", "operator>="):
            l = self.expr(a0).text if strs[0] else self.str_arg(a0)
            r = self.expr(args[1]).text if strs[1] else self.str_arg(args[1])
            op = name[8:]
            if op == "+":
                return E(f"cpp_str_concat({l}, {r})", P_POST, ctype=rt)
            return E(f"cpp_str_cmp({l}, {r}) {op} 0", P_CMP, True, False, T.Builtin("int"))
        if all(self.env.is_std(t, "pair") for t in ats) and name in ("operator==", "operator!=", "operator<"):
            raise Unsupported("std::pair comparison")
        raise Unsupported(f"std library operator `{name}`")

    def std_call(self, q, args, rt, n) -> E:
        q = canon(q).replace("std::__math::", "std::")
        ats = [T.parse(a["type"]["qualType"]) for a in args]
        base = q.split("<")[0]
        if base == "std::numeric_limits" and not args:
            return self.numeric_limit(q.rsplit("::", 1)[-1], strip_ref(rt))

        def tv(i, t=None):
            return self.typed(self.val(self.expr(args[i])), t or rt).text

        if base in ("std::min", "std::max") and len(args) == 2:
            t = strip_ref(rt)
            return E(f"cpp_{base[5:]}({tv(0, t)}, {tv(1, t)})", P_POST, ctype=t)
        if base == "std::swap" and len(args) == 2:
            return E(f"cpp_swap({self.expr(args[0]).text}, {self.expr(args[1]).text})", P_POST, ctype=rt)
        if base in ("std::move", "std::forward") and len(args) == 1:
            if self.env.is_std(ats[0], "unique_ptr") and base == "std::move":
                return E(f"{self.expr(args[0]).par(P_POST)}.take()", P_POST, ctype=rt)
            return self.expr(args[0])
        if base == "std::abs" and len(args) == 1:
            t = strip_ref(rt)
            return E(f"cpp_abs({tv(0, t)})", P_POST, ctype=t)
        name = base[5:]
        if name in STD_MATH:
            return self.math_call(name, args, rt)
        if base == "std::sort" and len(args) == 2:
            return E(f"cpp_sort({self.expr(args[0]).text}, {self.expr(args[1]).text})", P_POST, ctype=rt)
        if base == "std::sort" and len(args) == 3:
            at = T.parse(args[2]["type"]["qualType"])
            rec = self.rec_of(at)
            if rec is not None and rec.sortable:
                return E(f"{self.rec_mojo(rec)}._sort({self.expr(args[0]).text}, {self.expr(args[1]).text}, {self.expr(args[2]).text})", P_POST, ctype=rt)
            raise Unsupported("std::sort with a comparator that is not a two-argument lambda")
        if base == "std::reverse" and len(args) == 2:
            return E(f"cpp_reverse({self.expr(args[0]).text}, {self.expr(args[1]).text})", P_POST, ctype=rt)
        if base == "std::fill" and len(args) == 3:
            el = self.env.pointee(ats[0]) if self.env.is_pointer(ats[0]) else cparse(self.env.std_args(ats[0])[0].rstrip("*"))
            return E(f"cpp_fill({self.expr(args[0]).text}, {self.expr(args[1]).text}, {self.typed(self.val(self.expr(args[2])), el).text})", P_POST, ctype=rt)
        if base == "std::accumulate" and len(args) == 3:
            t = strip_ref(rt)
            return E(f"cpp_accumulate({self.expr(args[0]).text}, {self.expr(args[1]).text}, {tv(2, t)})", P_POST, ctype=t)
        if base == "std::make_pair" and len(args) == 2:
            pa = self.env.std_args(rt)
            M = self.mt(rt)
            return E(f"{M}({tv(0, cparse(pa[0]))}, {tv(1, cparse(pa[1]))})", P_POST, ctype=rt)
        if base in ("std::make_unique", "std::make_shared"):
            el = cparse(self.env.std_args(rt)[0])
            rec = self.rec_of(el)
            M = self.mt(rt)
            if rec is not None and getattr(rec, "is_cpp", False):
                # find the constructor by argument count / types (clang resolved it inside std::make_unique)
                ctor = rec.ctor_for_args(ats)
                if ctor is None:
                    raise Unsupported("std::make_unique: constructor not found")
                argt = self.arg_list(self.func_params(ctor), args) if ctor != "default" else []
                return E(f"{M}(cpp_new[{self.rec_mojo(rec)}]({self.rec_mojo(rec)}({', '.join(argt)})))", P_POST, ctype=rt)
            if len(args) == 1:
                return E(f"{M}(cpp_new[{self.mt(el)}]({self.typed(self.val(self.expr(args[0])), el).text}))", P_POST, ctype=rt)
        if base == "std::to_string" and len(args) == 1:
            t = strip_ref(ats[0])
            if self.env.is_float(t):
                return E(f"cpp_to_string_f(Float64({tv(0, t)}))", P_POST, ctype=rt)
            if self.env.is_signed(t):
                return E(f"cpp_to_string_i(Int64({tv(0, t)}))", P_POST, ctype=rt)
            return E(f"cpp_to_string_u(UInt64({tv(0, t)}))", P_POST, ctype=rt)
        if base in ("std::stoi", "std::stol", "std::stoll", "std::stod", "std::stof") and len(args) >= 1:
            s = self.expr(args[0]).text
            fn = {"std::stoi": "cpp_stoi", "std::stol": "cpp_stol", "std::stoll": "cpp_stol", "std::stod": "cpp_stod", "std::stof": "cpp_stof"}[base]
            return E(f"{fn}({s})", P_POST, ctype=rt)
        if base in ("std::operator<<",) and len(args) == 2:
            return self.stream_put(args[0], args[1], rt)
        if base == "std::endl":
            return E(f"cpp_endl({self.expr(args[0]).text})", P_POST, ctype=rt)
        if base in ("std::isdigit", "std::isalpha", "std::isspace", "std::isalnum", "std::isupper", "std::islower",
                    "std::toupper", "std::tolower", "std::rand", "std::srand", "std::atoi", "std::atof", "std::strlen",
                    "std::strcmp", "std::memcpy", "std::memset", "std::exit", "std::printf", "std::puts", "std::putchar",
                    "std::strcpy", "std::strncmp", "std::abort", "std::malloc", "std::free", "std::fflush"):
            return self.extern_call(name, args, rt)
        raise Unsupported(f"std library function `{q}`")

    def numeric_limit(self, what, t) -> E:
        mt = self.mt(t)
        isf = self.env.is_float(t)
        if what == "max":
            v = f"{mt}.MAX_FINITE" if isf else f"{mt}.MAX"
        elif what == "lowest":
            v = f"{mt}.MIN_FINITE" if isf else f"{mt}.MIN"
        elif what == "min":
            v = ({"Float64": "Float64(2.2250738585072014e-308)", "Float32": "Float32(1.17549435e-38)"}.get(mt)
                 if isf else f"{mt}.MIN")
        elif what == "epsilon" and isf:
            v = {"Float64": "Float64(2.220446049250313e-16)", "Float32": "Float32(1.1920929e-07)"}.get(mt)
        elif what == "infinity" and isf:
            self.imports.add(("std.utils.numerics", "inf"))
            v = f"inf[DType.{'float64' if mt == 'Float64' else 'float32'}]()"
        elif what in ("quiet_NaN", "signaling_NaN") and isf:
            self.imports.add(("std.utils.numerics", "nan"))
            v = f"nan[DType.{'float64' if mt == 'Float64' else 'float32'}]()"
        else:
            v = None
        if v is None:
            raise Unsupported(f"std::numeric_limits<...>::{what}")
        return E(v, P_POST, ctype=t)

    def callable_value(self, a) -> str:
        """A callable argument (lambda object / function) for std algorithms."""
        at = T.parse(a["type"]["qualType"])
        rec = self.rec_of(at)
        if rec is not None and rec.is_lambda:
            return self.expr(a).text
        c = strip_noops(a)
        if c.get("kind") == "ImplicitCastExpr" and c.get("castKind") == "FunctionToPointerDecay":
            d = strip_noops(_inner(c)[0])
            fi, _ = self.method_for(d.get("referencedDecl", {}).get("id"))
            if fi is not None:
                return f"CppFnCmp({self.callable_ref(fi)})"
        raise Unsupported("comparator that is not a lambda")
