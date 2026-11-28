"""Re-apply accepted agent patches (patches/<project>/*.patch) to freshly translated output."""
from __future__ import annotations

import glob
import os
import subprocess


def apply_patch_dir(patch_dir: str, out: str) -> list:
    """Apply every patch in order; returns messages for patches that no longer apply."""
    msgs = []
    for p in sorted(glob.glob(os.path.join(patch_dir, "*.patch"))):
        r = subprocess.run(["patch", "-p1", "-s", "-N", "-d", out, "-i", os.path.abspath(p)], capture_output=True, text=True)
        if r.returncode != 0:
            msgs.append(f"patch {os.path.basename(p)} no longer applies (translator output changed): {r.stdout.strip()[:200]}")
    return msgs
