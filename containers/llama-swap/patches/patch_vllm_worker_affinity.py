#!/usr/bin/env python3
"""Per-worker ZE_AFFINITY_MASK for vLLM-XPU TP=2 on dual Arc B70 (no PCIe P2P).

With a container-wide ZE_AFFINITY_MASK=0,1 both TP workers see both GPUs,
oneCCL falls back to its libfabric scale-out path and segfaults in
ofi_copy_iov_buf. Giving each worker a single-device mask at spawn time lets
oneCCL use the Level Zero path. Pattern from
SergiioB/intel-arc-pro-b70-inference-cookbook docs/DUAL-B70-TP2.md, ported to
this vLLM (python3.14, concurrent worker start).

Runtime-gated: inert unless B70_WORKER_AFFINITY=1 is set.

1. multiproc_executor.make_worker_process: export ZE_AFFINITY_MASK=<local_rank>
   around proc.start() so the spawned worker inherits it.
2. multiproc_executor._can_start_workers_concurrently: return False under the
   gate, because workers started from threads would race on os.environ.
3. xpu_worker.init_device: the worker sees one device, so local_rank is 0.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

EXEC_START_OLD = '''        with numa_utils.configure_subprocess(
            vllm_config, local_rank, process_kind="worker"
        ):
            proc.start()
'''
EXEC_START_NEW = '''        # B70_WORKER_AFFINITY: single-device mask per worker, set at spawn time
        _b70_gate = os.environ.get("B70_WORKER_AFFINITY") == "1"
        _b70_prev = os.environ.get("ZE_AFFINITY_MASK")
        if _b70_gate:
            os.environ["ZE_AFFINITY_MASK"] = str(local_rank)
            print(
                f"[B70_WORKER_AFFINITY_SPAWN] rank={rank} mask={local_rank}",
                flush=True,
            )
        try:
            with numa_utils.configure_subprocess(
                vllm_config, local_rank, process_kind="worker"
            ):
                proc.start()
        finally:
            if _b70_gate:
                if _b70_prev is None:
                    os.environ.pop("ZE_AFFINITY_MASK", None)
                else:
                    os.environ["ZE_AFFINITY_MASK"] = _b70_prev
'''

EXEC_CONC_OLD = '''            and not self.parallel_config.numa_bind
        )
'''
EXEC_CONC_NEW = '''            and not self.parallel_config.numa_bind
            # B70_WORKER_AFFINITY: per-worker env must not race across threads
            and os.environ.get("B70_WORKER_AFFINITY") != "1"
        )
'''

WORKER_OLD = '''    def init_device(self):
        # In DP mode, XPU workers see all visible devices.
'''
WORKER_NEW = '''    def init_device(self):
        if os.environ.get("B70_WORKER_AFFINITY") == "1":
            # B70_WORKER_AFFINITY: spawn-time mask leaves exactly one device
            n = torch.accelerator.device_count()
            if n != 1:
                raise RuntimeError(
                    f"B70_WORKER_AFFINITY: rank {self.rank} sees {n} devices; "
                    "spawn-time ZE_AFFINITY_MASK injection failed"
                )
            print(
                f"[B70_WORKER_AFFINITY] pid={os.getpid()} rank={self.rank} "
                f"visible={n}",
                flush=True,
            )
            self.local_rank = 0
        # In DP mode, XPU workers see all visible devices.
'''

MARKER = "B70_WORKER_AFFINITY"


def patch_file(path: Path, edits: list[tuple[str, str]]) -> None:
    text = path.read_text()
    if MARKER in text:
        print(f"already patched: {path.name}")
        return
    for old, new in edits:
        if text.count(old) != 1:
            sys.exit(f"FATAL: anchor count {text.count(old)} != 1 in {path}")
        text = text.replace(old, new, 1)
    path.write_text(text)
    print(f"patched: {path}")


def main() -> None:
    spec = importlib.util.find_spec("vllm")
    if spec is None or spec.origin is None:
        sys.exit("FATAL: vllm not importable")
    root = Path(spec.origin).parent / "v1"
    patch_file(
        root / "executor" / "multiproc_executor.py",
        [(EXEC_START_OLD, EXEC_START_NEW), (EXEC_CONC_OLD, EXEC_CONC_NEW)],
    )
    worker = root / "worker" / "xpu_worker.py"
    patch_file(worker, [(WORKER_OLD, WORKER_NEW)])
    if "import os\n" not in worker.read_text():
        sys.exit("FATAL: xpu_worker.py lacks 'import os'")


if __name__ == "__main__":
    main()
