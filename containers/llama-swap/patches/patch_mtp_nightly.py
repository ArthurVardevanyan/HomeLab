#!/usr/bin/env python3
"""B70 nightly port of patch_mtp_bf16_draft.py.

Adapted to vLLM main after f3698f2c, where qwen3_5_mtp.py no longer nulls
vllm_config.quant_config for GPTQ "-:mtp" checkpoints. With B70_MTP_BF16_DRAFT=1
this patch builds mtp.fc and the MTP decoder layer unquantized, matching the
BF16 mtp.* weights in our GPTQ-preserved checkpoint (dynamic=null).

Qwen4 uses its own Qwen4ExpMTP and is unaffected.
"""
import os
import sys


def main() -> None:
    import vllm

    vllm_dir = os.path.dirname(vllm.__file__)
    path = os.path.join(vllm_dir, "model_executor", "models", "qwen3_5_mtp.py")
    if not os.path.exists(path):
        sys.exit(f"qwen3_5_mtp.py not found at {path}")

    t = open(path).read()
    if "B70_MTP_NIGHTLY_DRAFT" in t:
        print("already patched")
        return

    # vLLM main (post f3698f2c) dropped the GPTQ "-:mtp" dynamic block this
    # patch used to extend; the draft layers are now built straight from
    # vllm_config.quant_config. Force them (and mtp.fc) unquantized instead.
    old_fc = (
        "            if (quant_config and quant_config.get_name() == \"modelopt_fp4\")\n"
        "            else quant_config\n"
        "        )\n"
    )
    new_fc = (
        "            if (quant_config and quant_config.get_name() == \"modelopt_fp4\")\n"
        "            or os.environ.get(\"B70_MTP_BF16_DRAFT\") == \"1\"\n"
        "            else quant_config\n"
        "        )\n"
    )
    old_layers = (
        "        self.layers = torch.nn.ModuleList(\n"
        "            Qwen3_5DecoderLayer(\n"
        "                vllm_config,\n"
        "                layer_type=\"full_attention\",\n"
        "                prefix=f\"{prefix}.layers.{idx}\",\n"
        "            )\n"
        "            for idx in range(self.num_mtp_layers)\n"
        "        )\n"
    )
    new_layers = (
        "        # B70_MTP_NIGHTLY_DRAFT\n"
        "        original_quant = vllm_config.quant_config\n"
        "        if os.environ.get(\"B70_MTP_BF16_DRAFT\") == \"1\":\n"
        "            print(\"[B70] MTP draft: forcing unquantized build \"\n"
        "                  \"(env B70_MTP_BF16_DRAFT=1)\")\n"
        "            vllm_config.quant_config = None\n"
        + old_layers +
        "        vllm_config.quant_config = original_quant\n"
    )
    if t.count(old_fc) != 1 or t.count(old_layers) != 1:
        sys.exit("anchor not found — qwen3_5_mtp.py changed")
    t = t.replace(old_fc, new_fc, 1).replace(old_layers, new_layers, 1)

    if "\nimport os\n" not in t and not t.startswith("import os\n"):
        t = t.replace("import torch\n", "import os\nimport torch\n", 1)
        if "\nimport os\n" not in t and not t.startswith("import os\n"):
            sys.exit("could not inject import os")

    open(path, "w").write(t)
    print(f"patched {path}")


if __name__ == "__main__":
    main()
