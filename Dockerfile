# Thin worker-comfyui image for the MiniMax H3 i2v EVALUATION endpoint (worker-minimax-i2v).
#
# Base = official RunPod ComfyUI serverless worker (ComfyUI + the /run|/status job handler baked
# in). We add ONLY the five custom-node packs `canonical-graph.json` declares beyond core
# ComfyUI. Models are NEVER baked: the five MiniMax files (~41.3 GB) are served at runtime from
# the dedicated MINIMAX-H3 network volume via extra_model_paths.yaml.
#
# Why a custom image at all: worker-comfyui CANNOT load custom nodes from a network volume —
# they must live in the image. Same constraint as worker-pony-theme and worker-wan-i2v.
#
# This is an EVALUATION endpoint (PRD/plan `minimax-i2v-serverless-worker`, ADR-0011). Nothing in
# the pipeline reads it; the `wan22` i2v profile stays active and untouched.
FROM runpod/worker-comfyui:5.8.6-base

# --- ComfyUI version -------------------------------------------------------------------------
# `comfy_extras/nodes_minimax_h3.py` (MiniMaxH3ImageToVideo) plus `comfy/text_encoders/minimax.py`
# (CLIPLoader type=minimax) first appear at v0.30.0. The authored workflow was built and tested
# against v0.31.1, which is also where the graph's other core nodes live
# (nodes_resolution.ResolutionSelector, nodes_math.ComfyMathExpression,
# nodes_primitive.PrimitiveStringMultiline / PrimitiveFloat). 5.8.6-base — still the newest
# published -base tag — bundles ComfyUI 0.25.0, which predates all of it, so we upgrade the
# in-place checkout to an EXACT tag (never a moving ref). Same pattern as worker-krea2-t2i.
ARG COMFYUI_VERSION=0.31.1
ARG COMFYUI_MIN_VERSION=0.31.1

# --- node packs, each pinned to an exact commit --------------------------------------------
# Two of the five are single-author repos with no releases, so `main` is not a stable target.
# Commits resolved 2026-08-16.
ARG KJNODES_COMMIT=3f20054214fec9f9234fd3841ae6f1e4287948f6
ARG LAYERSTYLE_COMMIT=64f976fec8492ea4930c0e30c32369573189b23d
ARG VHS_COMMIT=4ee72c065db22c9d96c2427954dc69e7b908444b
ARG MINIMAX_AUDIO_T8_COMMIT=8975a6177ca2456d7bb71cfd79b2a91857d4db9b
ARG PT_CONCAT_COMMIT=2387e990a025f9b2f98ccac4ff1c466086e34a6e

# Upgrade the comfy-cli-managed git checkout at /comfyui to the pinned tag and top up new Python
# deps. ComfyUI's requirements.txt lists torch bare (env-provided), so the base image's CUDA
# torch is NOT touched. `checkout -f` discards comfy-cli's local tree edits; the tag is fetched
# shallow so this works even on a shallow base clone.
RUN cd /comfyui && \
    git fetch --depth 1 origin "refs/tags/v${COMFYUI_VERSION}:refs/tags/v${COMFYUI_VERSION}" && \
    git checkout -f "v${COMFYUI_VERSION}" && \
    pip install --no-cache-dir -r requirements.txt

# --- the five node packs, cloned at their pinned commits -------------------------------------
# `git init` + `fetch --depth 1 <sha>` fetches exactly one commit (GitHub allows fetch-by-sha),
# so a pinned pack costs no more than a shallow clone of its tip.
RUN set -eux; \
    clone_at() { \
      mkdir -p "$2" && cd "$2" && git init -q && git remote add origin "$1" && \
      git fetch -q --depth 1 origin "$3" && git checkout -q FETCH_HEAD; \
    }; \
    clone_at https://github.com/kijai/ComfyUI-KJNodes \
      /comfyui/custom_nodes/ComfyUI-KJNodes "${KJNODES_COMMIT}"; \
    clone_at https://github.com/chflame163/ComfyUI_LayerStyle \
      /comfyui/custom_nodes/ComfyUI_LayerStyle "${LAYERSTYLE_COMMIT}"; \
    clone_at https://github.com/Kosinkadink/ComfyUI-VideoHelperSuite \
      /comfyui/custom_nodes/ComfyUI-VideoHelperSuite "${VHS_COMMIT}"; \
    clone_at https://github.com/T8mars/comfyui-minimax-h3-audio-T8 \
      /comfyui/custom_nodes/comfyui-minimax-h3-audio-T8 "${MINIMAX_AUDIO_T8_COMMIT}"; \
    clone_at https://github.com/ptmaster/ComfyUI-PT_H3ConcatAVLatent \
      /comfyui/custom_nodes/ComfyUI-PT_H3ConcatAVLatent "${PT_CONCAT_COMMIT}"

# --- pack Python deps ------------------------------------------------------------------------
# Source presence is not enough: ComfyUI drops a pack whose import raises, and its nodes then
# report "not found" at job time. ComfyUI_LayerStyle is the strict one — its __init__ imports
# every module under py/ OUTSIDE the try/except, so one missing dep kills the whole pack.
#
# The three requirements files ask for three DIFFERENT opencv distributions
# (opencv-python-headless / opencv-python / opencv-contrib-python). They all provide `cv2` and
# installing all three leaves whichever landed last, which is how a half-broken cv2 happens. So
# the opencv lines are filtered out and `opencv-contrib-python` (the superset) is installed once.
# `comfyui-minimax-h3-audio-T8` ships a comment-only requirements file; PT_H3ConcatAVLatent has
# none — both rely on torch/torchaudio from the base.
RUN set -eux; \
    for req in /comfyui/custom_nodes/ComfyUI-KJNodes/requirements.txt \
               /comfyui/custom_nodes/ComfyUI_LayerStyle/requirements.txt \
               /comfyui/custom_nodes/ComfyUI-VideoHelperSuite/requirements.txt; do \
      grep -iv '^[[:space:]]*opencv' "$req" > "${req}.filtered"; \
      pip install --no-cache-dir -r "${req}.filtered"; \
    done; \
    pip install --no-cache-dir opencv-contrib-python

# --- patch the stock handler to RETURN VIDEO -------------------------------------------------
# The canonical graph ends in VHS_VideoCombine, which ComfyUI reports under the "gifs" output
# key. The stock worker-comfyui handler (through 5.8.6) harvests only "images" and drops every
# other key with a warning — a fully-rendered clip comes back as
# {"images": [], "status": "success_no_images"}. Proven on worker-wan-i2v (Phase-4 tracer,
# 2026-08-03); this worker inherits the same fix. Fails the build if the base handler no longer
# matches its anchors.
COPY patch_handler.py /tmp/patch_handler.py
RUN python /tmp/patch_handler.py

# --- build-time guard (mandatory) ------------------------------------------------------------
# Every check is derived from canonical-graph.json: version floor, `minimax` CLIP type, each node
# class resolving FROM THE PACK THE GRAPH NAMES (this is what catches
# `LayerUtility: ImageScaleByAspectRatio V2` resolving from ComfyUI_Swwan instead of LayerStyle),
# runtime deps, and the injection placeholders. A silent install failure must fail THIS build,
# not every render job.
COPY canonical-graph.json /tmp/canonical-graph.json
COPY verify_nodes.py /tmp/verify_nodes.py
RUN python /tmp/verify_nodes.py /tmp/canonical-graph.json --min-version "${COMFYUI_MIN_VERSION}"

# Point ComfyUI at the MiniMax weights on the attached MINIMAX-H3 network volume (mounted at
# /runpod-volume on serverless). ComfyUI auto-loads this file from its base dir. Nothing is
# downloaded or baked here.
COPY extra_model_paths.yaml /comfyui/extra_model_paths.yaml
