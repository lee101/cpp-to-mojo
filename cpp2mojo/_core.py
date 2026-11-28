"""Locate and import the c-to-mojo core (`c2mojo`).

Resolution order:
  1. an installed `c2mojo` package (`pip install git+https://github.com/lee101/c-to-mojo`)
  2. the git submodule at third_party/c-to-mojo (`git submodule update --init`)
  3. $C2MOJO_PATH
"""
from __future__ import annotations

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_CANDIDATES = [
    os.environ.get("C2MOJO_PATH"),
    os.path.join(os.path.dirname(_HERE), "third_party", "c-to-mojo"),
]

try:  # pragma: no cover - depends on the environment
    import c2mojo  # noqa: F401
except ImportError:
    for c in _CANDIDATES:
        if c and os.path.isdir(os.path.join(c, "c2mojo")):
            sys.path.insert(0, c)
            break
    import c2mojo  # noqa: F401,E402

from c2mojo import ctypes as T  # noqa: E402,F401
from c2mojo import lower as L  # noqa: E402,F401
from c2mojo import driver as D  # noqa: E402,F401
from c2mojo import clang_ast as A  # noqa: E402,F401

C2MOJO_RUNTIME_DIR = os.path.join(os.path.dirname(c2mojo.__file__), "runtime")
