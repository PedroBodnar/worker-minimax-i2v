#!/usr/bin/env python3
"""Build-time guard for the MiniMax H3 i2v worker: fail the image build LOUDLY unless the
built ComfyUI can actually serve `canonical-graph.json`.

Same rationale as the three existing workers (`worker-pony-theme`, `worker-wan-i2v`,
`worker-krea2-t2i`): a pack can land its source and skip its deps, a registry install can exit 0
without installing anything, and two packs can publish the same node name. Every one of those
only surfaces at JOB time — `Node '<name>' not found`, hours and GPU-seconds later. This script
turns each into a red build.

**Every check is derived from the graph JSON.** There is no hand-written node list in this file:
the graph declares each node's `class_type` and, in `_meta.pack`, the pack it must resolve from.
Change the graph and the checks change with it.

Exactly two constants are declared here, and neither describes the graph — both are contracts the
graph must satisfy, so deriving them from it would make their checks tautological:
  - REQUIRED_PLACEHOLDERS  — the harness's injection contract (which tokens, how many slots).
  - FORBIDDEN_WIDGET_VALUES — the documented deviations: widget values that quietly require a
    native library this image does not carry. Keyed by class, but it is a ban list, not a list of
    nodes that must exist.

Five checks, all cheap — NO GPU, NO network:
  1. Version floor   — ComfyUI's own version >= --min-version.
  2. CLIP types      — every `CLIPLoader.type` the graph declares is selectable in this build
                       (`minimax` lives in comfy/text_encoders/minimax.py, ComfyUI >= 0.30.0).
  3. Node sources    — every class the graph declares resolves, AND resolves from the pack
                       `_meta.pack` names. This is what catches
                       `LayerUtility: ImageScaleByAspectRatio V2` resolving from
                       `ComfyUI_Swwan` instead of `ComfyUI_LayerStyle`.
  4. Runtime deps    — the imports a present-but-broken pack would fail on, plus the assertion
                       that no graph widget selects a path needing a native library this image
                       deliberately does not carry (`nvidia_rtx_vsr` -> `nvvfx`).
  5. Placeholders    — every injection placeholder is still present, the right number of times.

Usage:
    python verify_nodes.py [canonical-graph.json] [--min-version 0.31.1]
"""
import importlib
import json
import os
import re
import sys

# /comfyui in the image. Overridable so the guard's negative cases can be exercised offline
# against a fixture tree (see verify_nodes_selftest.py) without Docker or a GPU.
COMFY_DIR = os.environ.get("COMFYUI_DIR", "/comfyui")
CUSTOM_NODES = os.path.join(COMFY_DIR, "custom_nodes")
DEFAULT_MIN_VERSION = "0.31.1"

GRAPH_CANDIDATES = [
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "canonical-graph.json"),
    "/tmp/canonical-graph.json",
]

# The injection contract the harness relies on: token -> exact number of slots it must occupy.
# SEED lands on BOTH RandomNoise nodes and ASPECT on BOTH resolution selectors.
REQUIRED_PLACEHOLDERS = {
    "{{START_IMAGE}}": 1,
    "{{POSITIVE_PROMPT}}": 1,
    "{{FILENAME_PREFIX}}": 1,
    "{{SEED}}": 2,
    "{{DURATION_S}}": 1,
    "{{MP_STAGE1}}": 1,
    "{{MP_STAGE2}}": 1,
    "{{ASPECT}}": 2,
    "{{LORA_STRENGTH}}": 1,
}

# Deps whose absence makes an otherwise-installed pack fail to import, so ComfyUI silently drops
# its nodes and every job reports "not found" (module -> pip name).
REQUIRED_IMPORTS = {
    "cv2": "opencv-contrib-python",   # VideoHelperSuite + LayerStyle
    "imageio_ffmpeg": "imageio-ffmpeg",  # VideoHelperSuite mp4 encode
    "simpleeval": "simpleeval",       # core ComfyMathExpression
    "blend_modes": "blend_modes",     # LayerStyle imports its whole py/ tree eagerly
    "skimage": "scikit-image",        # idem
    "pymatting": "pymatting",         # idem
}

# Widget values that quietly require a native library this image does not carry. Keyed by
# (class_type, input name) -> {forbidden value: what it would need}.
FORBIDDEN_WIDGET_VALUES = {
    ("ImageResizeKJv2", "upscale_method"): {
        "nvidia_rtx_vsr": "the nvvfx / nvidia-vfx native library (deliberately not installed)",
    },
}


def parse_args(argv):
    graph, min_version = None, DEFAULT_MIN_VERSION
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--min-version" and i + 1 < len(argv):
            i += 1
            min_version = argv[i]
        elif not a.startswith("-"):
            graph = a
        i += 1
    if graph is None:
        graph = next((c for c in GRAPH_CANDIDATES if os.path.isfile(c)), None)
    return graph, min_version


def version_tuple(s):
    return tuple(int(n) for n in re.findall(r"\d+", s or "")[:3])


def read_comfy_version():
    vpy = os.path.join(COMFY_DIR, "comfyui_version.py")
    if os.path.isfile(vpy):
        m = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']',
                      open(vpy, encoding="utf-8", errors="ignore").read())
        if m:
            return m.group(1)
    pyproj = os.path.join(COMFY_DIR, "pyproject.toml")
    if os.path.isfile(pyproj):
        m = re.search(r'(?m)^\s*version\s*=\s*["\']([^"\']+)["\']',
                      open(pyproj, encoding="utf-8", errors="ignore").read())
        if m:
            return m.group(1)
    return None


def python_sources(root):
    for base, _dirs, files in os.walk(root):
        for f in files:
            if f.endswith(".py"):
                yield os.path.join(base, f)


def registration_needles(class_type):
    """Forms a node class is registered under. Tight on purpose: a bare mention of the name in a
    comment or a docstring must NOT count as a registration, or the shadowing check would fire on
    noise."""
    return (f'"{class_type}":', f"'{class_type}':",
            f'node_id="{class_type}"', f"node_id='{class_type}'")


def find_registrations(class_type, texts):
    return [path for path, text in texts.items()
            if any(needle in text for needle in registration_needles(class_type))]


def pack_of(path):
    """Top-level custom_nodes/<pack> a source file belongs to, or None when it is core ComfyUI."""
    rel = os.path.relpath(path, CUSTOM_NODES)
    if rel.startswith(".."):
        return None
    return rel.replace("\\", "/").split("/")[0]


# --- checks -----------------------------------------------------------------------------------

def check_version(min_version):
    ver = read_comfy_version()
    if ver is None:
        print("FATAL: could not read ComfyUI version (comfyui_version.py / pyproject.toml).",
              file=sys.stderr)
        return False
    if version_tuple(ver) < version_tuple(min_version):
        print(f"\nFATAL: ComfyUI {ver} is older than the required floor {min_version}.",
              file=sys.stderr)
        print("  The MiniMax H3 core nodes (comfy_extras/nodes_minimax_h3.py) first appear at "
              "v0.30.0;", file=sys.stderr)
        print("  this graph was authored against v0.31.1. Bump COMFYUI_VERSION and rebuild.",
              file=sys.stderr)
        return False
    print(f"  [OK] ComfyUI {ver} >= {min_version}")
    return True


def offered_clip_types():
    """Authoritative: CLIPLoader's selectable `type` list. None when it cannot be introspected."""
    if COMFY_DIR not in sys.path:
        sys.path.insert(0, COMFY_DIR)
    try:
        from nodes import CLIPLoader
        spec = CLIPLoader.INPUT_TYPES()
        choices = spec.get("required", {}).get("type") or spec.get("optional", {}).get("type")
        if isinstance(choices, tuple):
            choices = choices[0]
        if isinstance(choices, (list, tuple)):
            return {str(c) for c in choices}
    except Exception as exc:
        print(f"  [info] CLIPLoader introspection unavailable ({type(exc).__name__}: {exc}); "
              "falling back to source markers")
    return None


def check_clip_types(graph):
    required = sorted({n["inputs"]["type"] for n in graph.values()
                       if n.get("class_type") == "CLIPLoader"
                       and isinstance(n.get("inputs", {}).get("type"), str)})
    if not required:
        print("  [info] the graph declares no CLIPLoader type — nothing to check")
        return True
    offered = offered_clip_types()
    ok = True
    for t in required:
        if offered is not None:
            hit, how = t in offered, "selectable in CLIPLoader"
        else:
            te = os.path.join(COMFY_DIR, "comfy", "text_encoders", f"{t}.py")
            sd = os.path.join(COMFY_DIR, "comfy", "sd.py")
            hit = os.path.isfile(te) and os.path.isfile(sd) and \
                t in open(sd, encoding="utf-8", errors="ignore").read().lower()
            how = f"source markers (text_encoders/{t}.py + sd.py)"
        print(f"  [{'OK' if hit else 'MISSING'}] CLIP type '{t}' ({how})")
        if not hit:
            ok = False
    if not ok:
        print(f"\nFATAL: the built ComfyUI does not offer required CLIP type(s): {required}",
              file=sys.stderr)
        if offered is not None:
            print(f"  CLIPLoader offers: {sorted(offered)}", file=sys.stderr)
        print("  Every job would fail at runtime with \"CLIPLoader: type not in list\".",
              file=sys.stderr)
    return ok


def check_node_sources(graph):
    """Every class the graph declares resolves — and from the pack the graph names."""
    expected = {}
    for node in graph.values():
        cls = node.get("class_type")
        pack = (node.get("_meta") or {}).get("pack", "core")
        if cls:
            expected.setdefault(cls, pack)

    texts = {}
    for root in (CUSTOM_NODES, os.path.join(COMFY_DIR, "comfy_extras")):
        if os.path.isdir(root):
            for path in python_sources(root):
                try:
                    texts[path] = open(path, encoding="utf-8", errors="ignore").read()
                except OSError:
                    continue
    core_nodes_py = os.path.join(COMFY_DIR, "nodes.py")
    if os.path.isfile(core_nodes_py):
        texts[core_nodes_py] = open(core_nodes_py, encoding="utf-8", errors="ignore").read()

    failures = []
    for cls, want in sorted(expected.items()):
        hits = find_registrations(cls, texts)
        packs = {pack_of(p) for p in hits}
        in_core = None in packs
        in_packs = {p for p in packs if p is not None}

        if want == "core":
            if not in_core:
                failures.append(f"{cls}: expected core ComfyUI, found nowhere in "
                                f"comfy_extras/ or nodes.py")
            elif in_packs:
                failures.append(f"{cls}: expected core ComfyUI but a custom pack also registers "
                                f"it ({sorted(in_packs)}) — shadowing risk, remove the pack")
            else:
                print(f"  [OK] {cls} <- core ComfyUI")
        else:
            if want not in in_packs:
                failures.append(f"{cls}: expected pack '{want}', "
                                f"resolved from {sorted(in_packs) or 'nothing'}"
                                f"{' + core' if in_core else ''}")
            elif in_packs - {want}:
                failures.append(f"{cls}: pack '{want}' is present but "
                                f"{sorted(in_packs - {want})} also registers it — the two shadow "
                                f"each other, remove the extra pack")
            else:
                print(f"  [OK] {cls} <- {want}")

    if failures:
        print("\nFATAL: node class resolution failed:", file=sys.stderr)
        for f in failures:
            print(f"  - {f}", file=sys.stderr)
        try:
            print(f"\ncustom_nodes/ contains: {sorted(os.listdir(CUSTOM_NODES))}", file=sys.stderr)
        except OSError:
            pass
        print("\nA node that does not resolve fails EVERY job at runtime with "
              "\"Node '<name>' not found\".", file=sys.stderr)
    return not failures


def check_runtime_deps(graph):
    ok = True
    for mod, pip_name in sorted(REQUIRED_IMPORTS.items()):
        try:
            importlib.import_module(mod)
            print(f"  [OK] import {mod} ({pip_name})")
        except Exception as exc:
            print(f"  [MISSING] import {mod} ({pip_name}) -> {type(exc).__name__}: {exc}")
            ok = False
    if not ok:
        print("\nFATAL: required runtime dependencies do not import. The node source is present "
              "but\n  the pack fails to import at runtime, so its nodes report \"not found\".",
              file=sys.stderr)

    for nid, node in sorted(graph.items()):
        for name, value in node.get("inputs", {}).items():
            banned = FORBIDDEN_WIDGET_VALUES.get((node.get("class_type"), name), {})
            if isinstance(value, str) and value in banned:
                print(f"\nFATAL: node {nid} ({node['class_type']}.{name}) selects {value!r}, "
                      f"which needs\n  {banned[value]}.", file=sys.stderr)
                print("  This image carries no natively compiled dependency by design — either "
                      "rebuild the\n  graph without that value or accept the dependency "
                      "explicitly.", file=sys.stderr)
                ok = False
    if ok:
        print("  [OK] no graph widget selects a path needing an absent native library")
    return ok


def check_placeholders(graph_text):
    ok = True
    for token, want in sorted(REQUIRED_PLACEHOLDERS.items()):
        got = graph_text.count(token)
        status = "OK" if got == want else "BAD"
        print(f"  [{status}] {token} x{got} (expected x{want})")
        if got != want:
            ok = False
    if not ok:
        print("\nFATAL: the graph's injection contract is broken. The harness substitutes these "
              "tokens\n  before every submit; a renamed or missing one means the job silently "
              "renders at a\n  hardcoded default instead of the requested value.", file=sys.stderr)
    return ok


def main():
    graph_path, min_version = parse_args(sys.argv[1:])

    if not os.path.isdir(COMFY_DIR):
        print(f"FATAL: {COMFY_DIR} does not exist (is this a worker-comfyui image?)",
              file=sys.stderr)
        return 1
    if not graph_path or not os.path.isfile(graph_path):
        print(f"FATAL: canonical-graph.json not found (looked in {GRAPH_CANDIDATES}). "
              "Every check is derived from it — refusing to pass a build without it.",
              file=sys.stderr)
        return 1

    graph_text = open(graph_path, encoding="utf-8").read()
    try:
        graph = json.loads(graph_text)
    except ValueError as exc:
        print(f"FATAL: {graph_path} is not valid JSON ({exc})", file=sys.stderr)
        return 1
    print(f"  anchored to {os.path.basename(graph_path)}: {len(graph)} nodes, "
          f"{len({n.get('class_type') for n in graph.values()})} distinct classes\n")

    results = [
        ("1/5 ComfyUI version floor", check_version(min_version)),
        ("2/5 CLIP types offered", check_clip_types(graph)),
        ("3/5 node classes + pack sources", check_node_sources(graph)),
        ("4/5 runtime deps + native-dep guard", check_runtime_deps(graph)),
        ("5/5 injection placeholders", check_placeholders(graph_text)),
    ]
    print()
    for label, ok in results:
        print(f"  {'PASS' if ok else 'FAIL'}  {label}")
    if all(ok for _, ok in results):
        print("\nAll five checks passed — this image can serve the canonical graph. Build OK.")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
