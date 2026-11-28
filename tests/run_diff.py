#!/usr/bin/env python3
"""Runtime diff: compile each C++ test with clang++ and run it; translate it with cpp-to-mojo,
build with Mojo (default optimisation level, -O3) and run it; compare stdout and exit code.

    python3 tests/run_diff.py                    # all cases in tests/cases
    python3 tests/run_diff.py t03 t05            # cases whose name contains t03 or t05
    python3 tests/run_diff.py --cases examples   # the vendored libraries (one dir per case)
    python3 tests/run_diff.py --keep             # keep build dirs under build/diff/
    python3 tests/run_diff.py --opt -O0          # also try other optimisation levels
"""
import argparse
import difflib
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from cpp2mojo.driver import CPP_EXTS, translate  # noqa: E402

MOJO = os.environ.get("MOJO", shutil.which("mojo") or os.path.expanduser("~/.venvs/mojo/bin/mojo"))
CXX = os.environ.get("CXX", "clang++")


def run(cmd, cwd=None, timeout=300):
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


def mojo_errors(stderr):
    return [l for l in stderr.splitlines() if "error:" in l and "Crashpad" not in l]


def sources(src):
    if os.path.isfile(src):
        return [src]
    out = []
    for ext in CPP_EXTS:
        out += glob.glob(os.path.join(src, "*" + ext))
    return sorted(out)


def check_case(src, work, verbose=False, opt=None):
    name = os.path.splitext(os.path.basename(src))[0]
    d = os.path.join(work, name)
    os.makedirs(d, exist_ok=True)
    srcs = sources(src)
    exe_c = os.path.join(d, "c.out")
    # clang's default floating-point contraction (FMA within expressions) is what Mojo's
    # optimiser also does; see README "Floating point".
    rc, out, err = run([CXX, "-std=c++17", "-O1", "-w", "-o", exe_c] + srcs + ["-lm"])
    if rc:
        return name, "CXX-BUILD", err[-800:], None
    rc_c, out_c, _ = run([exe_c])
    out_dir = os.path.join(d, "mojo")
    shutil.rmtree(out_dir, ignore_errors=True)
    tr = translate(srcs, out_dir, pkg=name.replace("-", "_"))
    totals = tr.summary["totals"]
    stubs = totals.get("stubbed", 0)
    exe_m = os.path.join(d, "m.out")
    rc, out, err = run([MOJO, "build"] + ([opt] if opt else []) + ["-I", out_dir, "-o", exe_m, os.path.join(out_dir, "main.mojo")], timeout=900)
    if rc:
        errs = mojo_errors(err)
        return name, "MOJO-BUILD", "\n".join(errs[:15]) if not verbose else err, tr.summary
    rc_m, out_m, err_m = run([exe_m])
    if rc_m == rc_c and out_m == out_c:
        return name, "PASS" + (f" ({stubs} stubs)" if stubs else ""), "", tr.summary
    diff = "".join(difflib.unified_diff(out_c.splitlines(True), out_m.splitlines(True), "c++", "mojo"))
    return name, "DIFF", f"exit c++={rc_c} mojo={rc_m}\n{diff[-1500:]}\n{err_m[-500:]}", tr.summary


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("filters", nargs="*")
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("-v", action="store_true")
    ap.add_argument("--opt", default=None, help="extra mojo build flag, e.g. -O0")
    ap.add_argument("--cases", default=os.path.join(ROOT, "tests", "cases"))
    ap.add_argument("--json", help="write per-case results (with coverage totals) to this file")
    args = ap.parse_args()
    cases = sorted([p for ext in CPP_EXTS for p in glob.glob(os.path.join(args.cases, "*" + ext))] +
                   [p for p in glob.glob(os.path.join(args.cases, "*")) if os.path.isdir(p)])
    if args.filters:
        cases = [c for c in cases if any(f in os.path.basename(c) for f in args.filters)]
    work = os.path.join(ROOT, "build", "diff") if args.keep else tempfile.mkdtemp(prefix="cpp2mojo-diff-")
    os.makedirs(work, exist_ok=True)
    npass = 0
    results = []
    for c in cases:
        name, status, detail, summary = check_case(c, work, args.v, args.opt)
        cov = (summary or {}).get("totals", {})
        results.append({"case": name, "status": status, "coverage": cov,
                        "emitted_pct": (summary or {}).get("emitted_pct"), "clean_pct": (summary or {}).get("clean_pct")})
        extra = f"  [{sum(cov.values())} items, {cov.get('translated', 0)} translated, {cov.get('stubbed', 0)} stubbed]" if cov else ""
        print(f"{status:16s} {name}{extra}", flush=True)
        if detail:
            print("    " + detail.replace("\n", "\n    "), flush=True)
        npass += status.startswith("PASS")
    print(f"\n{npass}/{len(cases)} pass")
    if args.json:
        with open(args.json, "w") as fh:
            json.dump(results, fh, indent=1)
    if not args.keep:
        shutil.rmtree(work, ignore_errors=True)
    sys.exit(0 if npass == len(cases) else 1)


if __name__ == "__main__":
    main()
