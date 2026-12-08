#!/usr/bin/env python3
"""Shrink the QSA indexer prefill tile so it fits Arc B70 shared memory.

Upstream tuned _prefill_logits for GB300 (fp8: TILE_R=32, STAGES=2). On Intel
Triton that needs 160 KiB of SLM, but B70 has 128 KiB, so warmup fails with
OutOfResources. Use TILE_R=16, STAGES=1 for fp8 and TILE_R=32, STAGES=1 for
the other dtypes.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

OLD_FP8 = "TILE_R, STAGES, num_warps = 32, 2, 8"
NEW_FP8 = "TILE_R, STAGES, num_warps = 16, 1, 8"
OLD_OTHER = "TILE_R, STAGES, num_warps = 64, 2, 4"
NEW_OTHER = "TILE_R, STAGES, num_warps = 32, 1, 4"

spec = importlib.util.find_spec("vllm")
if spec is None or not spec.submodule_search_locations:
    sys.exit("vllm not found")
path = (
    Path(spec.submodule_search_locations[0])
    / "models/qwen4_exp/xpu/ops/qsa_indexer.py"
)
src = path.read_text()
if NEW_FP8 in src:
    print("already patched")
    sys.exit(0)
for old in (OLD_FP8, OLD_OTHER):
    if src.count(old) != 1:
        sys.exit(f"anchor not found in {path}: {old}")
src = src.replace(OLD_FP8, NEW_FP8).replace(OLD_OTHER, NEW_OTHER)
path.write_text(src)
print(f"patched {path}")
