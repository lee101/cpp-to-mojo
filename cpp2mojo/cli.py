import argparse
import fnmatch
import glob
import os
import sys

from .driver import CPP_EXTS, translate


def main(argv=None):
    ap = argparse.ArgumentParser(prog="cpp2mojo", description="Translate C++ sources to a Mojo package.")
    ap.add_argument("inputs", nargs="+", help=".cpp files or directories (searched recursively)")
    ap.add_argument("-o", "--out", required=True, help="output directory")
    ap.add_argument("--root", help="project root (files under it are 'project' code; default: common dir)")
    ap.add_argument("--pkg", help="Mojo package name (default: root dir name)")
    ap.add_argument("-I", dest="includes", action="append", default=[], help="include directory")
    ap.add_argument("-D", dest="defines", action="append", default=[], help="preprocessor define")
    ap.add_argument("--std", default=None, help="C++ standard (default c++17)")
    ap.add_argument("--exclude", action="append", default=[], help="glob of files to skip")
    ap.add_argument("--patches", help="directory of accepted agent patches to re-apply (patches/<project>)")
    args = ap.parse_args(argv)
    files = []
    for inp in args.inputs:
        if os.path.isdir(inp):
            for ext in CPP_EXTS:
                files += sorted(glob.glob(os.path.join(inp, "**", "*" + ext), recursive=True))
        else:
            files.append(inp)
    files = [f for f in files if not any(fnmatch.fnmatch(f, ex) for ex in args.exclude)]
    if not files:
        print("no input files", file=sys.stderr)
        return 2
    tr = translate(files, args.out, root=args.root, pkg=args.pkg, include_dirs=args.includes,
                   defines=args.defines, std=args.std)
    if args.patches:
        from .patches import apply_patch_dir
        for msg in apply_patch_dir(args.patches, args.out):
            print("  !", msg, file=sys.stderr)
    s = tr.summary
    t = s["totals"]
    print(f"{s['package']}: {sum(t.values())} items, translated {t.get('translated', 0)}, partial {t.get('partial', 0)}, "
          f"stubbed {t.get('stubbed', 0)}  (emitted {s['emitted_pct']}%, clean {s['clean_pct']}%)")
    for r, c in s["stub_reasons"][:8]:
        print(f"  {c:4d} x {r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
