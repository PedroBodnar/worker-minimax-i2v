# worker-minimax-i2v

Build repo for the **MiniMax H3 image-to-video evaluation endpoint** on RunPod serverless.
RunPod builds from this repo's **root**, which is the only reason these files live here — the
source of truth is `serverless/worker-minimax-i2v/` in the (private) content repo, which also
carries the full README, the graph builder and the guard self-test.

Thin layer on `runpod/worker-comfyui:5.8.6-base`:

- ComfyUI upgraded in place to the exact tag **`v0.31.1`** (MiniMax H3 nodes + `CLIPLoader
  type=minimax` first appear at `v0.30.0`; the workflow was authored against `v0.31.1`).
- **Five custom-node packs, each pinned to an exact commit** — ComfyUI-KJNodes,
  ComfyUI_LayerStyle, ComfyUI-VideoHelperSuite, comfyui-minimax-h3-audio-T8,
  ComfyUI-PT_H3ConcatAVLatent.
- `patch_handler.py` teaches the stock handler to return `gifs` (video) output — without it a
  rendered clip comes back as `{"images": [], "status": "success_no_images"}`.
- `verify_nodes.py` runs at build time and **fails the build** on any of five checks, all derived
  from `canonical-graph.json`: ComfyUI version floor · every declared `CLIPLoader` type selectable ·
  every node class resolving *from the pack the graph names* · runtime deps import · every
  injection placeholder present with the right multiplicity.

**No models are baked in.** The five MiniMax weights (~41.3 GB) are served at runtime from the
dedicated `MINIMAX-H3` network volume (EU-RO-1, 60 GB) via `extra_model_paths.yaml`.

| File | Role |
|---|---|
| `Dockerfile` | the image |
| `canonical-graph.json` | frozen i2v-only API graph — single source of truth |
| `verify_nodes.py` | build-time guard |
| `patch_handler.py` | video output fix for the stock handler |
| `extra_model_paths.yaml` | maps `diffusion_models` / `text_encoders` / `vae` / `loras` from `/runpod-volume` |

## Endpoint config

Network volume `MINIMAX-H3` · region EU-RO-1 · a Blackwell GPU (prefer a 96 GB RTX PRO 6000) ·
FlashBoot on · min workers 0 · max workers 1 for calibration, 2 afterwards ·
**execution timeout ≥ 20 min** (a cold worker reads ~41 GB from the volume before its first job).
