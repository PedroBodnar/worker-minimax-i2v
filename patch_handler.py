#!/usr/bin/env python3
"""Build-time patch: make the stock runpod/worker-comfyui handler return VIDEO output.

Why this exists
---------------
Inherited verbatim from `serverless/worker-wan-i2v/patch_handler.py`, where it was proven by the
Phase-4 tracer (2026-08-03). The canonical MiniMax graph ends in `VHS_VideoCombine`, which
ComfyUI reports in the `/history` outputs under the **`gifs`** key (its convention for
video/animated files), NOT under `images`. The stock worker-comfyui handler (all versions
through 5.8.6) only harvests the `images` key — it treats every other key as an "unhandled
output" and logs a warning. So a fully-rendered clip comes back as
`{"images": [], "status": "success_no_images"}`: the mp4 is written on the worker but never
returned (neither inline base64 nor S3 — the S3 branch is *inside* the images loop).

Without this patch the endpoint builds green, renders correctly, costs GPU-minutes, and hands
back nothing. It is not optional for any graph that ends in VHS_VideoCombine.

The fix
-------
The stock per-file body already reads a file from ComfyUI's `/view` endpoint by
(filename, subfolder, type) and returns it as base64 (or uploads to S3 when
BUCKET_ENDPOINT_URL is set). `gifs` entries carry the same fields, so they go through the SAME
body. Two surgical edits:

  1. Harvest `images` + `gifs` together into one media list.
  2. Stop flagging `gifs` as an "unhandled output key".

Same fail-loud guarantee as verify_nodes.py: if either anchor is not found EXACTLY once (e.g.
the base image bumped its handler), the build FAILS rather than silently shipping a worker that
drops video again.
"""
import os
import sys

# The handler is the only file that carries this sentinel string.
SENTINEL = 'final_result["status"] = "success_no_images"'

MARKER = "PATCH(worker-minimax-i2v)"

OLD_1 = '''            if "images" in node_output:
                print(
                    f"worker-comfyui - Node {node_id} contains {len(node_output['images'])} image(s)"
                )
                for image_info in node_output["images"]:'''

NEW_1 = '''            # PATCH(worker-minimax-i2v): harvest video/animated outputs too.
            # VHS_VideoCombine reports its mp4 under the "gifs" key, not "images";
            # feed both through the identical per-file body below so the video comes
            # back inline (base64) exactly like an image would.
            media_items = list(node_output.get("images", [])) + list(
                node_output.get("gifs", [])
            )
            if media_items:
                print(
                    f"worker-comfyui - Node {node_id} contains {len(media_items)} media file(s)"
                )
                for image_info in media_items:'''

OLD_2 = '''            other_keys = [k for k in node_output.keys() if k != "images"]'''
NEW_2 = '''            other_keys = [k for k in node_output.keys() if k not in ("images", "gifs")]'''


def find_handler():
    for root, _dirs, files in os.walk("/"):
        # keep the walk cheap: only look where python app code plausibly lives
        if root.startswith(("/proc", "/sys", "/dev", "/comfyui/models")):
            continue
        for f in files:
            if not f.endswith(".py"):
                continue
            p = os.path.join(root, f)
            try:
                if SENTINEL in open(p, encoding="utf-8", errors="ignore").read():
                    return p
            except OSError:
                continue
    return None


def main() -> int:
    path = find_handler()
    if not path:
        print("FATAL: could not locate the worker-comfyui handler "
              f"(no file contains {SENTINEL!r})", file=sys.stderr)
        return 1
    print(f"  [OK] handler located -> {path}")

    src = open(path, encoding="utf-8").read()

    if MARKER in src:
        print("  [OK] handler already patched — nothing to do")
        return 0

    for label, old in (("images+gifs harvest", OLD_1), ("other_keys filter", OLD_2)):
        n = src.count(old)
        if n != 1:
            print(f"FATAL: anchor for '{label}' found {n} time(s), expected exactly 1. "
                  "The base image handler changed — refusing to ship an unpatched worker.",
                  file=sys.stderr)
            return 1

    src = src.replace(OLD_1, NEW_1).replace(OLD_2, NEW_2)
    open(path, "w", encoding="utf-8").write(src)
    print("  [OK] patched: images+gifs harvested together; gifs no longer 'unhandled'")

    # prove the patch is syntactically valid before the build continues
    compile(src, path, "exec")
    print("  [OK] patched handler compiles")
    return 0


if __name__ == "__main__":
    sys.exit(main())
