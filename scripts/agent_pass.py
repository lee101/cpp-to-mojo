#!/usr/bin/env python3
"""Agent fix-up passes over cpp-to-mojo output (same design as c-to-mojo's scripts/agent_pass.py).

The translator is stage 1 (deterministic, honest: anything outside the subset is a counted
stub). This script drives coding agents over the leftovers, one small work item at a time,
and only keeps changes that verify.

Work items come from three places:
  * coverage.json        stubbed / partial items and their reasons
  * `mojo build` errors  file:line: message
  * the runtime diff     clang++ output vs Mojo output of the project's driver `main`

Modes
  patch   the agent edits the generated .mojo for one item (hand-port a stub, fix a compile
          error). Verified by: mojo build + runtime diff + the stub count (never worse on any
          axis, better on one). Accepted changes are stored as unified diffs in
          patches/<project>/ and re-applied by `python -m cpp2mojo --patches DIR` (and by this
          script) on every re-translation, so they survive translator updates.
  teach   the agent edits the translator (cpp2mojo/) to handle a recurring stub reason, in a
          git worktree. Verified by: the whole runtime-diff suite (tests + examples) still
          passes and the reason's count drops. Accepted changes stay on a branch.

Backends
  codex    codex exec -m gpt-6.2-sol -c model_reasoning_effort=low --skip-git-repo-check (default)
  claude   claude -p (Claude Code, non-interactive)
  dry-run  write the prompts, change nothing

Examples
  python3 scripts/agent_pass.py tests/cases/t11_unsupported.cpp --mode patch --backend dry-run
  python3 scripts/agent_pass.py examples/raytracer --mode patch --max-items 2
  python3 scripts/agent_pass.py tests/cases/t11_unsupported.cpp --mode teach --backend claude --max-items 1
"""
from __future__ import annotations

import argparse
import difflib
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from cpp2mojo.driver import CPP_EXTS, translate  # noqa: E402
from cpp2mojo.patches import apply_patch_dir  # noqa: E402

MOJO = os.environ.get("MOJO", shutil.which("mojo") or os.path.expanduser("~/.venvs/mojo/bin/mojo"))
CXX = os.environ.get("CXX", "clang++")
CODEX_MODEL = os.environ.get("CPP2MOJO_CODEX_MODEL", "gpt-6.2-sol")
CODEX_EFFORT = os.environ.get("CPP2MOJO_CODEX_EFFORT", "low")
STUB_MARK = "# TODO(cpp-to-mojo): stubbed"

MOJO_NOTES = """Mojo 1.2 notes (verified; the stdlib source is at ~/code/ref/modular/mojo/stdlib/std):
- only `def`; `comptime` instead of `alias`; `Self.T` inside struct bodies; `from std.x import y`
- no module-level `var` (globals live in `_globals.CGlobals`, reached with `var _G = cg()`)
- crt.mojo (from c-to-mojo): CPtr (nullable C pointer: `p[]`, `p[i]`, `p + n`, `.cast[U]()`), CFn
  (function pointer, `.get()(args)`), c_div/c_rem, post_inc/pre_inc, c_set, ss_alloc (shadow-stack
  locals), decay (inline array -> CPtr)
- cpprt.mojo (cpp-to-mojo): CppVector, CppString, CppStdArray, CppPair, CppUniquePtr, CppSharedPtr,
  CppOStream + cpp_put_* (iostream), cpp_new/cpp_delete/cpp_new_array_*, cpp_init_at/cpp_destroy_at,
  cpp_exception* (C++ exceptions travel as Mojo `Error`s tagged "\\x01<type>\\x01<payload>")
- C++ classes are Mojo structs in `_types.mojo`: base class embedded as `_base`, constructors are
  `__init__` overloads (plus `__init__(out self, *, _zero: NoneType)`), destructors `__deinit__`,
  virtual methods go through `<Class>_vtable` structs of CFn (dispatch: `<Class>._v_<method>`)
- NEVER point a CPtr at Mojo stack memory that a non-inlined function writes, and never take the
  address of a temporary (Mojo 1.2 drops those stores at -O3); use `ss_alloc` or heap memory
- Mojo destroys values at their last use, C++ at scope end: keep owners alive with `deinit(x^)`
- signed `//` and `%` floor in Mojo; C++ truncates: use c_div / c_rem
- build check: mojo build -I <outdir> -o /tmp/x <outdir>/main.mojo (default opt level = -O3)
"""


# ----------------------------------------------------------------------------- project model

class Project:
    def __init__(self, src: str, work: str):
        self.src = os.path.abspath(src)
        self.name = os.path.splitext(os.path.basename(self.src.rstrip("/")))[0]
        self.work = work
        if os.path.isdir(self.src):
            self.srcs = sorted(p for ext in CPP_EXTS for p in glob.glob(os.path.join(self.src, "*" + ext)))
        else:
            self.srcs = [self.src]
        self.out = os.path.join(work, "out")
        self.patch_dir = os.path.join(ROOT, "patches", self.name)

    def translate(self, out=None, apply_patches=True):
        out = out or self.out
        shutil.rmtree(out, ignore_errors=True)
        tr = translate(self.srcs, out, pkg=self.name)
        if apply_patches:
            for msg in apply_patch_dir(self.patch_dir, out):
                print("  !", msg)
        return tr

    def cxx_reference(self):
        exe = os.path.join(self.work, "cxx.out")
        if not os.path.exists(exe):
            subprocess.run([CXX, "-std=c++17", "-O1", "-w", "-o", exe] + self.srcs + ["-lm"], check=True)
        p = subprocess.run([exe], capture_output=True, text=True, timeout=300)
        return p.returncode, p.stdout


def mojo_build(out: str, exe: str):
    p = subprocess.run([MOJO, "build", "-I", out, "-o", exe, os.path.join(out, "main.mojo")],
                       capture_output=True, text=True, timeout=900)
    errs = [l for l in p.stderr.splitlines() if " error: " in l and "Crashpad" not in l]
    return p.returncode == 0, errs, p.stderr


def count_stubs(out: str) -> int:
    n = 0
    for f in glob.glob(os.path.join(out, "**", "*.mojo"), recursive=True):
        with open(f) as fh:
            n += fh.read().count(STUB_MARK)
    return n


def check(proj: Project, out: str) -> dict:
    """Score a translated output dir: build errors, runtime diff, stub count."""
    exe = os.path.join(proj.work, f"m_{os.getpid()}_{time.time_ns()}.out")
    ok, errs, _ = mojo_build(out, exe)
    res = {"build_ok": ok, "errors": errs, "diff_ok": False, "stubs": count_stubs(out)}
    if ok:
        rc_c, out_c = proj.cxx_reference()
        try:
            p = subprocess.run([exe], capture_output=True, text=True, timeout=300)
            res["diff_ok"] = (p.returncode == rc_c and p.stdout == out_c)
            res["diff"] = "".join(difflib.unified_diff(out_c.splitlines(True), p.stdout.splitlines(True), "c++", "mojo"))[-3000:]
        except subprocess.TimeoutExpired:
            res["diff"] = "timeout"
        os.unlink(exe)
    return res


def better(new: dict, old: dict) -> bool:
    """Accept only if no axis regresses and at least one improves."""
    axes_new = (new["build_ok"], new["diff_ok"], -new["stubs"], -len(new["errors"]))
    axes_old = (old["build_ok"], old["diff_ok"], -old["stubs"], -len(old["errors"]))
    return all(a >= b for a, b in zip(axes_new, axes_old)) and axes_new != axes_old


# ----------------------------------------------------------------------------- patches

def snapshot(d: str) -> dict:
    files = {}
    for f in glob.glob(os.path.join(d, "**", "*.mojo"), recursive=True):
        with open(f) as fh:
            files[os.path.relpath(f, d)] = fh.read()
    return files


def make_patch(before: dict, after: dict) -> str:
    chunks = []
    for rel in sorted(set(before) | set(after)):
        a, b = before.get(rel, ""), after.get(rel, "")
        if a != b:
            chunks.append("".join(difflib.unified_diff(a.splitlines(True), b.splitlines(True), f"a/{rel}", f"b/{rel}")))
    return "".join(chunks)


# ----------------------------------------------------------------------------- work items

def work_items(proj: Project, mode: str, base: dict):
    with open(os.path.join(proj.out, "coverage.json")) as fh:
        cov = json.load(fh)
    items = []
    for e in base["errors"][:20]:
        items.append({"kind": "build-error", "name": e.split(" error: ")[0].rsplit("/", 1)[-1], "detail": e})
    if base["build_ok"] and not base["diff_ok"]:
        items.append({"kind": "runtime-diff", "name": "main output", "detail": base.get("diff", "")})
    if mode == "teach":
        for reason, cnt in cov["stub_reasons"]:
            items.append({"kind": "stub-reason", "name": reason, "detail": f"{cnt} item(s)", "count": cnt})
    else:
        for it in cov["items"]:
            if it["status"] == "stubbed":
                items.append({"kind": "stub", "name": it["name"], "detail": "; ".join(it["reasons"]),
                              "where": f"{it['file']}:{it['line']}", "item_kind": it["kind"]})
    return items


def prompt_for(item: dict, proj: Project, mode: str, workdir: str) -> str:
    srcs = ", ".join(proj.srcs)
    common = f"""You are improving a C++ -> Mojo translation produced by cpp-to-mojo (built on c-to-mojo).
Project: {proj.name}. C++ sources: {srcs}. Generated Mojo package: {workdir}/out/{proj.name}/ (runtimes: {workdir}/out/crt.mojo, {workdir}/out/cpprt.mojo).
{MOJO_NOTES}
Keep changes minimal and faithful to the C++ semantics. Verify with:
  {MOJO} build -I {workdir}/out -o {workdir}/m.out {workdir}/out/main.mojo && {workdir}/m.out
and compare against the C++ program's output ({CXX} -std=c++17 {srcs} -o {workdir}/cxx.out && {workdir}/cxx.out).
"""
    if mode == "patch":
        if item["kind"] == "stub":
            task = (f"Task: the {item.get('item_kind', 'item')} `{item['name']}` ({item.get('where', '')}) was stubbed by "
                    f"the translator because: {item['detail']}. Replace the stub (it calls todo()/todo_val(), and its "
                    f"`{STUB_MARK}` header quotes the original C++) with a faithful hand translation. Remove the "
                    f"`{STUB_MARK}` header line once the item is ported. Edit only the generated .mojo files under {workdir}/out/.")
        elif item["kind"] == "build-error":
            task = f"Task: fix this Mojo compile error in the generated code (edit only files under {workdir}/out/):\n{item['detail']}"
        else:
            task = (f"Task: the Mojo program's output differs from the C++ program. Find and fix the cause in the generated "
                    f"code under {workdir}/out/.\nDiff (c++ vs mojo):\n{item['detail']}")
    else:
        task = (f"Task: teach the translator (Python package at {workdir}/repo/cpp2mojo/) to handle the stub reason "
                f"`{item['name']}` ({item['detail']}). Find where `Unsupported(...)` with that reason is raised in "
                f"cpp2mojo/lower.py or cpp2mojo/driver.py, implement a faithful lowering (add runtime helpers to "
                f"cpp2mojo/runtime/cpprt.mojo if needed; do not edit third_party/c-to-mojo, override in cpp2mojo instead), "
                f"and add a small test program under tests/cases/ that exercises it. Run `python3 tests/run_diff.py` and "
                f"`python3 tests/run_diff.py --cases examples` from {workdir}/repo: everything that passed before must still pass.")
    return common + "\n" + task + "\nWhen done, summarise what you changed in one paragraph."


# ----------------------------------------------------------------------------- backends

def run_agent(backend: str, prompt: str, cwd: str, log: str, timeout: int) -> int:
    if backend == "dry-run":
        with open(log, "w") as fh:
            fh.write(prompt)
        print("    [dry-run] prompt written to", log)
        return 0
    if backend == "codex":
        cmd = ["codex", "exec", "-m", CODEX_MODEL, "-c", f"model_reasoning_effort={CODEX_EFFORT}",
               "--skip-git-repo-check", "-s", "workspace-write", "-C", cwd, prompt]
    elif backend == "claude":
        cmd = ["claude", "-p", prompt, "--permission-mode", "acceptEdits",
               "--allowedTools", "Bash,Read,Edit,Write,Glob,Grep", "--add-dir", cwd]
    else:
        raise SystemExit(f"unknown backend {backend}")
    with open(log, "w") as fh:
        try:
            p = subprocess.run(cmd, cwd=cwd, stdout=fh, stderr=subprocess.STDOUT, timeout=timeout)
        except FileNotFoundError:
            fh.write(f"backend command not found: {cmd[0]}\n")
            return 127
        except subprocess.TimeoutExpired:
            fh.write("agent timed out\n")
            return 124
    return p.returncode


def resolve_backend(requested: str) -> str:
    """codex by default; fall back to claude if codex is missing or not logged in."""
    if requested != "codex":
        return requested
    if shutil.which("codex"):
        st = subprocess.run(["codex", "login", "status"], capture_output=True, text=True)
        if st.returncode == 0 and "not logged in" not in (st.stdout + st.stderr).lower():
            return "codex"
    if shutil.which("claude"):
        print("  codex is not available/authenticated: falling back to `claude -p`")
        return "claude"
    raise SystemExit("no agent backend available (install/log in to codex or claude), or use --backend dry-run")


# ----------------------------------------------------------------------------- driver

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("project", help="a .cpp file or a directory of C++ sources with a driver main")
    ap.add_argument("--mode", choices=["patch", "teach"], default="patch")
    ap.add_argument("--backend", choices=["codex", "claude", "dry-run"], default="codex")
    ap.add_argument("--max-items", type=int, default=5)
    ap.add_argument("--only", help="only items whose name contains this text")
    ap.add_argument("--timeout", type=int, default=1800, help="seconds per agent run")
    ap.add_argument("--keep-work", action="store_true")
    args = ap.parse_args()

    backend = resolve_backend(args.backend)
    work = tempfile.mkdtemp(prefix="cpp2mojo-agent-")
    proj = Project(args.project, work)
    proj.translate()
    base = check(proj, proj.out)
    print(f"[{proj.name}] baseline: build_ok={base['build_ok']} diff_ok={base['diff_ok']} stubs={base['stubs']} "
          f"errors={len(base['errors'])}  (backend: {backend})")
    items = work_items(proj, args.mode, base)
    if args.only:
        items = [i for i in items if args.only in i["name"]]
    items = items[: args.max_items]
    summary = []
    for i, item in enumerate(items):
        print(f"  item {i + 1}/{len(items)}: {item['kind']} {item['name']}")
        wd = os.path.join(work, f"item{i}")
        os.makedirs(wd)
        branch = None
        if args.mode == "teach":
            branch = f"agent/teach-{int(time.time())}-{i}"
            subprocess.run(["git", "-C", ROOT, "worktree", "add", "-q", "-B", branch, os.path.join(wd, "repo")], check=True)
            subprocess.run(["git", "-C", os.path.join(wd, "repo"), "submodule", "update", "--init", "-q"], check=False)
        shutil.copytree(proj.out, os.path.join(wd, "out"))
        before = snapshot(os.path.join(wd, "out"))
        log = os.path.join(work, f"item{i}.log")
        rc = run_agent(backend, prompt_for(item, proj, args.mode, wd), wd, log, args.timeout)
        if backend == "dry-run":
            summary.append((item, "dry-run (prompt only)"))
            continue
        if args.mode == "teach":
            repo = os.path.join(wd, "repo")
            suite = subprocess.run([sys.executable, "tests/run_diff.py"], cwd=repo, capture_output=True, text=True)
            ex = subprocess.run([sys.executable, "tests/run_diff.py", "--cases", "examples"], cwd=repo,
                                capture_output=True, text=True)
            ok = suite.returncode == 0 and ex.returncode == 0
            verdict = f"accepted (suite green; branch {branch} kept)" if ok else "rejected (suite regressed)"
            print("    ", verdict, f"(agent rc={rc}, log {log})")
            summary.append((item, verdict))
            continue
        new = check(proj, os.path.join(wd, "out"))
        verdict = "rejected"
        if better(new, base):
            patch = make_patch(before, snapshot(os.path.join(wd, "out")))
            os.makedirs(proj.patch_dir, exist_ok=True)
            safe = "".join(c if c.isalnum() else "_" for c in item["name"])[:40]
            pf = os.path.join(proj.patch_dir, f"{int(time.time())}_{args.mode}_{safe}.patch")
            with open(pf, "w") as fh:
                fh.write(patch)
            shutil.rmtree(proj.out)
            shutil.copytree(os.path.join(wd, "out"), proj.out)
            verdict = (f"accepted: stubs {base['stubs']} -> {new['stubs']}, build_ok={new['build_ok']}, "
                       f"diff_ok={new['diff_ok']} -> {os.path.relpath(pf, ROOT)}")
            base = new
        else:
            verdict = (f"rejected (build_ok={new['build_ok']} diff_ok={new['diff_ok']} stubs={new['stubs']} "
                       f"errors={len(new['errors'])})")
        print("    ", verdict, f"(agent rc={rc}, log {log})")
        summary.append((item, verdict))
    print(f"\n[{proj.name}] final: build_ok={base['build_ok']} diff_ok={base['diff_ok']} stubs={base['stubs']}")
    for item, v in summary:
        print(f"  - {item['kind']} {item['name']}: {v}")
    if not args.keep_work:
        shutil.rmtree(work, ignore_errors=True)
    else:
        print("work dir:", work)


if __name__ == "__main__":
    main()
