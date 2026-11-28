# cpp-to-mojo

An open-source **C++ → Mojo source translator**. It reads clang's C++ AST and writes a Mojo
package that builds with Mojo 1.2 and behaves like the original program, checked by running
both and comparing their output.

It is built on top of [c-to-mojo](https://github.com/lee101/c-to-mojo) (`c2mojo`). c2mojo
already handles C expressions and statements, the pointer model (`CPtr`), function pointers,
globals, the shadow stack and the honesty contract. cpp-to-mojo extends it, mostly by
subclassing and composition, with the C++ object model and a small std-library runtime.

```
python -m cpp2mojo src/ -o out/          # translate a directory (or .cpp files)
mojo build -I out -o prog out/main.mojo  # build the generated package
./prog
```

## Results

Every case below is checked by a runtime diff. The C++ source is built with
`clang++ -std=c++17 -O1` and run. The same source is translated, built with `mojo build` at
the default optimisation level (-O3) and run. A case passes when stdout and the exit code
are identical.

| suite | cases | pass | items | translated | stubbed |
| --- | ---: | ---: | ---: | ---: | ---: |
| `tests/cases` (feature tests) | 11 | **11** | 180 | 175 | 5 (all in `t11_unsupported`, on purpose) |
| `examples/` (real libraries) | 3 | **3** | 131 | 131 | 0 |

An *item* is a function, method, constructor, destructor, class, lambda or global.
*Translated* means it was emitted as Mojo; *stubbed* means it became a `todo()` stub that
keeps its signature.

| example | upstream | licence | what it exercises | coverage |
| --- | --- | --- | --- | --- |
| `examples/simplexnoise` | [SRombauts/SimplexNoise](https://github.com/SRombauts/SimplexNoise) | MIT | a class with static and const methods, overloads, static local tables, default args | 19/19 items (100%) |
| `examples/delaunator` | [delfrrr/delaunator-cpp](https://github.com/delfrrr/delaunator-cpp) | MIT | `std::vector`, reference data members, a functor comparator passed to `std::sort`, `std::tie`, `numeric_limits`, exceptions thrown from a constructor, comma-operator loop conditions | 24/24 items (100%) |
| `examples/raytracer` | [Ray Tracing in One Weekend](https://github.com/RayTracing/raytracing.github.io) (final InOneWeekend sources, unmodified headers) | CC0 | virtual dispatch through `shared_ptr<hittable>`/`shared_ptr<material>`, an abstract base, operator overloading on `vec3`, `static` class members, `std::rand`, iostream output. The rendered PPM is byte-identical | 88/88 items (100%) |

Each example directory has the upstream licence file and a small driver `main.cpp`. Run
them with `python3 tests/run_diff.py --cases examples`.

Optimisation levels: all 11 tests and all 3 examples pass at `-O3` (the default). At `-O0`
the tests pass, and delaunator and the raytracer pass. `simplexnoise` differs in the 6th
decimal at `-O0` because Mojo only contracts `a*b+c` into FMAs when optimising, while the
clang reference contracts at every level (see *Floating point*).

## How it works

```
clang++ -Xclang -ast-dump=json        (c2mojo.clang_ast.dump_ast, lang="c++")
  -> cpp2mojo.prepass      qualify every type spelling (desugared types, scope lookup of
                           `Vec` -> `geo::Vec`, using-declarations), index decls by id per TU
  -> cpp2mojo.driver       collect classes / template specialisations / methods / lambdas /
                           enums / globals across TUs; name overloads; vtable layout; which
                           functions may throw; emit the package
  -> cpp2mojo.lower        CppLowerer(c2mojo FuncLowerer): the C++ expression and
                           statement kinds
  -> cpp2mojo/runtime/cpprt.mojo   C++ runtime next to c2mojo's crt.mojo
```

The generated package has the same layout as c2mojo's. `_types.mojo` holds the classes, now
with their methods. Free functions go in one module per source file. There is also
`_globals.mojo` (globals, static members, static locals and vtable instances in c2mojo's
`CGlobals`), `_extern.mojo` (libc), `main.mojo`, and `coverage.json` / `coverage.md`.

**Relation to c2mojo.** c2mojo is a git submodule at `third_party/c-to-mojo`. To set it up:

```
git clone --recursive https://github.com/lee101/cpp-to-mojo
# or, in an existing clone: git submodule update --init
```

Alternatively, `pip install "c2mojo @ git+https://github.com/lee101/c-to-mojo"`. The import
shim in `cpp2mojo/_core.py` prefers an installed `c2mojo`, then the submodule, then
`$C2MOJO_PATH`.

cpp-to-mojo never edits c2mojo. It plugs in through:
- subclasses: `CppTranslator(Translator)`, `CppLowerer(FuncLowerer)`, `CppTypeEnv(TypeEnv)`,
  `CppParser(_Parser)`;
- three module-level hooks, swapped only while a translation runs (`driver.cpp_hooks()`):
  `c2mojo.ctypes.parse` (the C++ type parser), `c2mojo.driver.FuncLowerer` (so c2mojo's own
  `emit_function` / `emit_globals` / `stub` use `CppLowerer`) and
  `c2mojo.driver.module_name_for`.

## C++ → Mojo mapping

| C++ | Mojo |
| --- | --- |
| `class` / `struct` with methods | `struct` in `_types.mojo` with methods: const methods take `self`, others `mut self`, static methods are `@staticmethod` |
| constructors, member-init lists, default member initialisers | `__init__` overloads. Each field is initialised exactly once, in declaration order (base first). Delegating constructors become `self = Self(...)` |
| implicit default / copy constructor | synthesised `__init__(out self)` / `__init__(out self, *, copy: Self)`. Every class also gets `__init__(out self, *, _zero: NoneType)` for value-initialisation |
| user copy constructor | `__init__(out self, *, copy: Self)` with the translated body (implicit Mojo copies call it) |
| move constructor | dropped: Mojo moves are bitwise and moved-from values are not destroyed, which matches what C++ move constructors are written to achieve |
| destructor | `__deinit__(deinit self)`. Members (in reverse order), then the base, are destroyed explicitly after the body, as in C++ |
| scope-exit destruction | Mojo destroys values at their last use, C++ at the end of the scope. Locals with destructors, and locals that own heap memory raw pointers may point into (`std::string`, `std::vector`, smart pointers, classes containing them), get `deinit(x^)` at every exit of their C++ scope (fall-through, `return`, `break`, `continue`) in reverse declaration order |
| `operator=` (user) | `op_assign` method. The implicit one becomes Mojo assignment, or a synthesised memberwise `op_assign` when a member has a destructor or a user copy constructor |
| `new T(...)` / `delete p` | `cpp_new[T](T(...))` / `cpp_delete(p)` (the destructor runs, then free). `delete` through a base pointer with a virtual destructor dispatches through the vtable |
| `new T[n]` / `new T[n]{...}` / `delete[]` | `cpp_new_array_default` / `cpp_new_array_list` / `cpp_delete_array`, with a C++-style count header. Elements are destroyed in reverse |
| `T&` parameter | `mut` argument. A `const T&` parameter is a default (immutable) borrow. `T&&` and class-by-value parameters are `var` |
| `T&` local | `ref r = ...`. A `const T&` bound to a temporary becomes `var` |
| `T&` return | `-> ref[origin] T`. The origin is inferred from the return statements: `self` for `*this`, `self.f1, self.f2` for fields, the referenced parameter(s), or `MutUntrackedOrigin` for pointer-reached storage. `cond ? a : b` reference returns become `if/else` |
| `const` / non-const accessor pair (`T& at(i)` + `T at(i) const`) | one `ref self` method (Mojo cannot overload on the mutability of `self`) |
| reference data member | a `CPtr` field, dereferenced at each use |
| namespaces, nested namespaces, `using` declarations / aliases | flattened name prefixes (`geo::Vec` → `geo_Vec`). Clang resolves the `using`s |
| overloading | Mojo overloads for constructors and operators. Other overloads get a type-derived suffix (`clamp_int_int_int`, `twice_double`) |
| operator overloading | binary arithmetic and comparison operators become `__add__`, `__eq__`, ... and are called with natural syntax; `[]` → `__getitem__`, `()` → `__call__`, unary `-` → `__neg__`; compound assignment and `++`/`--` become `op_iadd` / `op_inc` / `op_postinc` ...; free operators become free functions |
| class templates / function templates | clang's instantiated specialisations become concrete, name-mangled structs and functions (`FixedStack<int,4>` → `FixedStack_int_4`, `max_of<double>` → `max_of_double`), including member templates |
| single inheritance | the base is embedded as the first field `_base`. Clang's `DerivedToBase` casts become `._base` paths (values) or `.cast[Base]()` (pointers, same address) |
| virtual methods | an explicit vtable: a `<Class>_vtable` struct of `CFn` slots (base table first), one instance per class in `CGlobals`, `_vptr` in the root. The constructor sets it after the base constructor runs. Slots are filled with per-class static thunks, and `<Intro>._v_<method>(this, ...)` dispatches. Pure virtual slots abort. Qualified calls (`Base::f()`) are static |
| lambdas | a closure struct with `__call__`: by-value captures are fields, by-reference captures are `CPtr` fields (captured locals move to the shadow stack), plus `this` and init-captures. Generic lambdas become `__call__` overloads. Lambdas and functor classes passed to `std::sort` get a `_sort` helper |
| `auto`, range-for | clang's deduced types. Range-for over arrays, `std::vector`, `std::array` and `std::string` becomes an index loop with a `ref` element; other ranges use the begin/end/`!=`/`++` clang spelled out |
| `throw` / `try` / `catch` | functions that can throw (a whole-program fixpoint over calls, constructors and virtual slots) become `raises`. `throw` becomes `raise` of an `Error` tagged `\x01<type>\x01<payload>`. `catch` clauses match by type tag, including the std exception hierarchy and user class hierarchies; `catch (...)` and `throw;` are supported. An uncaught exception calls `cpp_terminate` (libc++'s message + abort) |
| `std::vector` | `CppVector[T]` (heap storage; iterators are `CPtr[T]` like libc++'s `__wrap_iter`) |
| `std::string` | `CppString` (NUL-terminated heap bytes; `+`, `+=`, comparisons, `find`, `substr`, `c_str`, ...) |
| `std::array`, `std::pair`, `std::unique_ptr`, `std::shared_ptr` | `CppStdArray`, `CppPair`, `CppUniquePtr` (explicit `take()` for `std::move`), `CppSharedPtr` (refcount plus a type-erased deleter; `shared_ptr<D>` → `shared_ptr<B>` is `upcast`) |
| `std::min/max/swap/abs/sort/reverse/fill/accumulate`, `make_pair`, `make_unique`, `make_shared`, `to_string`, `stoi`, `numeric_limits`, `<cmath>` | `cpp_*` helpers / libc calls / constants |
| `std::cout` / `std::cerr << ...` | `cpp_put_*` on a `CppOStream` token, going through C stdio so it interleaves with `printf`. C++ default float formatting (`%g`, precision 6), `std::endl`, `setprecision`, `fixed`, `setw`, `boolalpha`, `hex`. User `operator<<(std::ostream&, const T&)` works |

## The subset, and what is not covered

Anything outside the subset raises `Unsupported(reason)` and the item becomes a **counted
stub**. The stub keeps its signature (so the program still builds), carries the original C++
in comments and aborts with a TODO if it is ever reached. A function that uses a class which
could not be translated is stubbed too. `coverage.md` lists every stub with its reason, and
`tests/cases/t11_unsupported.cpp` checks this behaviour.

Not supported (these become stubs):
- multiple inheritance, virtual inheritance, `dynamic_cast`, `typeid`;
- bit-fields;
- `std::map`, `std::unordered_map`, `std::function`, `std::tuple`, streams other than
  `cout`/`cerr`, iterator adaptors;
- placement new, variadic templates beyond what clang instantiates, coroutines;
- virtual methods that return references.

Known semantic gaps (the code is translated, but behaviour can differ):
- copies and moves are elided differently, so copy constructors with visible side effects
  may run a different number of times;
- class temporaries with destructors are destroyed when Mojo decides, not at the end of the
  full-expression;
- `std::sort` is a stable merge sort. Elements that compare equal but are distinguishable can
  end up in a different order than libc++'s introsort;
- arguments to virtual calls are marshalled: class arguments are copied into the shadow stack,
  and non-const references are passed as pointers. A local reaches a virtual method's `T&`
  parameter only directly or through other `T&` parameters (see *Mojo 1.2 constraints*);
- static locals are initialised at program start, not at first use.

## Mojo 1.2 constraints that shaped the design

Each of these was verified with small Mojo programs.

- **Stack memory reached through an untracked pointer is miscompiled at -O1+.** c2mojo puts
  address-escaping locals on a heap shadow stack. cpp-to-mojo adds to that: objects of
  polymorphic classes, objects of classes whose methods leak `this`, locals captured by
  reference in a lambda, and locals passed to a virtual method's non-const reference
  parameter all live there too.
- **`mut` arguments and borrowed struct arguments passed through thin function pointers are
  miscompiled at -O3**, and so are the stores that built a temporary whose address escapes.
  Vtable slots therefore only take scalars and pointers; the dispatcher copies struct
  arguments into the shadow stack.
- **Inline arrays in objects are indexed with the tracked `Array.unsafe_get`.** c2mojo's
  `decay(arr)[i]` goes through an untracked pointer, and then
  `opadd(opadd(a, b), c)`-style code reads garbage at -O3. Length-1 arrays keep `decay`,
  because C code over-indexes them.
- **ASAP destruction.** Owners are kept alive to the end of their scope (see the mapping
  table). Inside the runtime, copies are kept alive with `deinit(tmp^)` wherever a raw
  pointer into them is still used.
- `ref` returns need concrete origins (`ref[self.x, self.y]`). Register-passable referents
  (`Int32&` parameters) have no origin, so those returns use `MutUntrackedOrigin`.

**Floating point.** Mojo's optimiser contracts `a*b+c` into FMA the way clang does by
default, so the C++ reference is built with clang's default `-ffp-contract` (not `off`). At
`-O0` Mojo does not contract, which is why `simplexnoise` differs in the last printed digit
there.

## Tests

```
python3 tests/run_diff.py                    # 11 feature tests (C++ vs Mojo runtime diff)
python3 tests/run_diff.py --cases examples   # the 3 vendored libraries
python3 tests/run_diff.py t03 --keep -v      # one case, keep build dir, full errors
python3 tests/run_diff.py --opt=-O0          # another Mojo optimisation level
scripts/try.sh tests/cases/t02_operators.cpp # translate + build + run + diff, printing stubs
```

| test | covers |
| --- | --- |
| t01_classes | classes, constructors, init lists, default member initialisers, const methods, namespaces, overloads, `T&` parameters |
| t02_operators | member and free operators, `[]`, `()`, unary, compound, `operator<<` to `std::ostream`, iostream number formatting |
| t03_inheritance | embedding, virtual methods, pure virtual, virtual destructors, `Base::f()` calls, dispatch through references and pointers |
| t04_templates | function and class templates, non-type parameters, member templates |
| t05_raii | destructor order at scope exit / `return` / loops, `new`/`delete`, `new[]`/`delete[]`, copy constructors |
| t06_references | reference returns (fields, `*this`, parameters), reference locals, chained calls |
| t07_std_containers | vector, string, array, pair, unique_ptr, sort/reverse/min/max, range-for |
| t08_lambdas | captures by value, by reference, `this` and init-captures; `mutable`; `std::sort` comparators; lambdas passed to templates |
| t09_exceptions | std exceptions, `int` / class exceptions, rethrow, `catch (...)` |
| t10_namespaces_statics | nested namespaces, `enum class`, static members and methods, default args, namespace aliases |
| t11_unsupported | multiple inheritance, `std::map`, `dynamic_cast` → counted stubs, program still runs |

## Agent fix-up passes

`scripts/agent_pass.py` follows the design of c-to-mojo's agent driver. The translator stays
deterministic and honest. Agents work on what is left over, one small item at a time, and a
change is kept only if it verifies.

- **Work items** come from `coverage.json` (stubbed items and stub reasons), from
  `mojo build` errors, and from the runtime diff against clang++.
- **`--mode patch`** (default): the agent edits the generated `.mojo` for one item, for
  example to hand-port a stub. The result is rebuilt and diffed again. It is accepted only if
  no axis gets worse and at least one improves; the axes are build OK, diff OK, stub count and
  error count. Accepted changes are stored as unified diffs in `patches/<project>/` and
  re-applied on every re-translation with `python -m cpp2mojo ... --pkg <project> --patches
  patches/<project>`, so they survive translator updates.
- **`--mode teach`**: the agent edits the translator in a git worktree to handle a recurring
  stub reason. The change is accepted only if the full runtime-diff suite (tests and
  examples) still passes; the branch is kept.
- **Backends**: `codex exec -m gpt-6.2-sol -c model_reasoning_effort=low --skip-git-repo-check`
  is the default. The script falls back to `claude -p` when codex is missing or not logged in.
  `--backend dry-run` only writes the prompts.

```
python3 scripts/agent_pass.py tests/cases/t11_unsupported.cpp --backend dry-run
python3 scripts/agent_pass.py examples/raytracer --mode patch --max-items 2
python3 scripts/agent_pass.py tests/cases/t11_unsupported.cpp --mode teach --backend claude --max-items 1
```

Example run (claude backend, one item): the `count_words` stub (`std::map`) in
`t11_unsupported` was hand-ported to a Mojo `Dict`. The run was accepted with stubs going
from 3 to 2, the build still OK and the diff still OK. The patch is
`patches/t11_unsupported/`. `coverage.json` still reports what the translator itself
produced; patches are applied on top.

## Licence

MIT, see [LICENSE](LICENSE). The vendored examples keep their own licences (MIT, MIT, CC0)
in their directories.
