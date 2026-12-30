#!/usr/bin/env python3
"""
blender_render_chunker.py — MIT Crash-Safe Blender Animation Render Time Estimator & Chunker
============================================================================================
Dual-mode zero-dependency Python 3 CLI + installable Blender (`bpy`) add-on.
Estimates Cycles/Eevee render time by resolution, sample count, engine, and hardware tier,
then splits long animations into crash-safe 60-120 second chunks with an atomic JSON resume
manifest and cross-platform CLI batch scripts (Bash + PowerShell).

Ideal for Google Colab GPU sessions, local workstations, and unattended overnight renders
where a single crash or disconnect would otherwise destroy hours of progress.

Usage (Standalone CLI):
  python -B blender_render_chunker.py --blend scene.blend --start 1 --end 600 --fps 24 \
      --width 1920 --height 1080 --samples 128 --engine CYCLES --gpu rtx_4070 --out-dir ./chunks
  python -B blender_render_chunker.py --mark-done ./chunks/resume_manifest.json --chunk 1
  python -B blender_render_chunker.py --self-test

Copyright (c) 2026 Sovereign Ops Press (MIT License)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.dont_write_bytecode = True
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

bl_info = {
    "name": "Blender Render Chunker (Crash-Safe 60-120s Manifest)",
    "author": "Sovereign Ops Press",
    "version": (1, 0, 0),
    "blender": (3, 6, 0),
    "location": "Properties > Output > Render Chunker",
    "description": "Estimate Cycles/Eevee render time and split animations into crash-safe 60-120s resume chunks.",
    "category": "Render",
}

# Relative throughput multipliers normalized to 1080p @ 64 Cycles samples baseline (12.0s/frame on T4)
GPU_SPEED_FACTORS: Dict[str, float] = {
    "cpu_8core": 0.16,
    "colab_t4": 1.00,
    "colab_l4": 2.10,
    "colab_a100": 4.40,
    "rtx_3060": 1.45,
    "rtx_4070": 2.65,
    "rtx_4090": 5.20,
    "apple_m3_max": 1.75,
}

ENGINE_BASE_SEC_1080P_64S: Dict[str, float] = {
    "CYCLES": 12.0,
    "EEVEE": 1.35,
    "BLENDER_EEVEE_NEXT": 1.65,
    "WORKBENCH": 0.35,
}

SCENE_COMPLEXITY_MULTIPLIER: Dict[str, float] = {
    "low": 0.65,       # Motion graphics, studio sweep, clean shader cards
    "medium": 1.00,    # Product CAD cutaway, moderate gloss & area lights
    "high": 1.85,      # Volumetrics, refractive glass, dense foliage/particles
    "extreme": 3.10,   # Multi-bounce caustics + subsurface + hair/smoke
}


@dataclass
class RenderChunk:
    chunk_index: int
    frame_start: int
    frame_end: int
    frame_count: int
    estimated_seconds: float
    status: str
    output_pattern: str
    blender_cmd: str


def estimate_seconds_per_frame(
    *,
    width: int,
    height: int,
    samples: int,
    engine: str = "CYCLES",
    gpu_tier: str = "colab_t4",
    complexity: str = "medium",
    denoise_overhead_s: float = 0.65,
) -> float:
    """Deterministically estimate wall-clock seconds per frame using resolution, sample, and hardware scaling."""
    if width <= 0 or height <= 0 or samples <= 0:
        raise ValueError("width, height, and samples must be positive integers")

    eng_key = engine.strip().upper()
    if eng_key not in ENGINE_BASE_SEC_1080P_64S:
        raise ValueError(f"Unsupported engine '{engine}'. Choose from {sorted(ENGINE_BASE_SEC_1080P_64S)}")

    gpu_key = gpu_tier.strip().lower()
    if gpu_key not in GPU_SPEED_FACTORS:
        raise ValueError(f"Unsupported gpu_tier '{gpu_tier}'. Choose from {sorted(GPU_SPEED_FACTORS)}")

    comp_key = complexity.strip().lower()
    if comp_key not in SCENE_COMPLEXITY_MULTIPLIER:
        raise ValueError(f"Unsupported complexity '{complexity}'. Choose from {sorted(SCENE_COMPLEXITY_MULTIPLIER)}")

    pixel_ratio = (width * height) / float(1920 * 1080)
    # Cycles scales near-linearly with sample count; Eevee scales sub-linearly
    if eng_key == "CYCLES":
        sample_ratio = samples / 64.0
    else:
        sample_ratio = math.pow(samples / 64.0, 0.55)

    base = ENGINE_BASE_SEC_1080P_64S[eng_key]
    raw_sec = (base * pixel_ratio * sample_ratio * SCENE_COMPLEXITY_MULTIPLIER[comp_key]) / GPU_SPEED_FACTORS[gpu_key]
    return round(max(0.2, raw_sec + denoise_overhead_s), 3)


def plan_render_chunks(
    *,
    blend_file: str,
    frame_start: int,
    frame_end: int,
    fps: int = 24,
    width: int = 1920,
    height: int = 1080,
    samples: int = 128,
    engine: str = "CYCLES",
    gpu_tier: str = "colab_t4",
    complexity: str = "medium",
    target_chunk_seconds: int = 90,
    min_chunk_seconds: int = 60,
    max_chunk_seconds: int = 120,
    output_prefix: str = "frames/frame_",
    blender_bin: str = "blender",
) -> Dict[str, Any]:
    """Partition an animation frame range into crash-safe 60-120s chunks with an atomic resume manifest."""
    if frame_end < frame_start:
        raise ValueError("frame_end must be >= frame_start")
    if not (min_chunk_seconds <= target_chunk_seconds <= max_chunk_seconds):
        raise ValueError(f"target_chunk_seconds must sit within [{min_chunk_seconds}, {max_chunk_seconds}]")

    sec_per_frame = estimate_seconds_per_frame(
        width=width,
        height=height,
        samples=samples,
        engine=engine,
        gpu_tier=gpu_tier,
        complexity=complexity,
    )
    total_frames = (frame_end - frame_start) + 1
    total_est_sec = round(total_frames * sec_per_frame, 2)
    frames_per_chunk = max(1, int(math.floor(target_chunk_seconds / sec_per_frame)))
    max_frames_cap = max(1, int(math.floor(max_chunk_seconds / sec_per_frame)))
    frames_per_chunk = min(frames_per_chunk, max_frames_cap)

    chunks: List[RenderChunk] = []
    cur = frame_start
    idx = 1
    while cur <= frame_end:
        end_f = min(frame_end, cur + frames_per_chunk - 1)
        f_cnt = (end_f - cur) + 1
        est_s = round(f_cnt * sec_per_frame, 2)
        out_pat = f"{output_prefix}####"
        cmd = (
            f'"{blender_bin}" -b "{blend_file}" '
            f'-E {engine.strip().upper()} '
            f'-o "{out_pat}" -F PNG '
            f'-s {cur} -e {end_f} -a'
        )
        chunks.append(
            RenderChunk(
                chunk_index=idx,
                frame_start=cur,
                frame_end=end_f,
                frame_count=f_cnt,
                estimated_seconds=est_s,
                status="PENDING",
                output_pattern=out_pat,
                blender_cmd=cmd,
            )
        )
        cur = end_f + 1
        idx += 1

    created_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    manifest: Dict[str, Any] = {
        "schema": "blender-render-chunker-v1",
        "created_utc": created_utc,
        "blend_file": blend_file,
        "settings": {
            "frame_start": frame_start,
            "frame_end": frame_end,
            "total_frames": total_frames,
            "fps": fps,
            "video_runtime_seconds": round(total_frames / max(fps, 1), 2),
            "resolution": f"{width}x{height}",
            "samples": samples,
            "engine": engine.strip().upper(),
            "gpu_tier": gpu_tier.strip().lower(),
            "complexity": complexity.strip().lower(),
            "target_chunk_seconds": target_chunk_seconds,
        },
        "estimates": {
            "seconds_per_frame": sec_per_frame,
            "frames_per_chunk": frames_per_chunk,
            "chunk_count": len(chunks),
            "total_estimated_seconds": total_est_sec,
            "total_estimated_minutes": round(total_est_sec / 60.0, 2),
        },
        "chunks": [asdict(c) for c in chunks],
    }
    digest = hashlib.sha256(
        json.dumps(manifest["chunks"], sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]
    manifest["plan_sha256_prefix"] = digest
    return manifest


def write_resume_bundle(manifest: Dict[str, Any], out_dir: Path) -> Dict[str, str]:
    """Write resume_manifest.json, run_pending.sh, and run_pending.ps1 into out_dir."""
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = out_dir / "resume_manifest.json"
    sh_path = out_dir / "run_pending.sh"
    ps1_path = out_dir / "run_pending.ps1"

    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    pending = [c for c in manifest.get("chunks", []) if c.get("status") != "COMPLETED"]
    sh_lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        f"# Crash-safe resume queue ({len(pending)} pending chunks)",
    ]
    ps1_lines = [
        "$ErrorActionPreference = 'Stop'",
        f"# Crash-safe resume queue ({len(pending)} pending chunks)",
    ]
    for c in pending:
        idx = c["chunk_index"]
        sh_lines.append(f'echo "[Chunk {idx}] Frames {c["frame_start"]}..{c["frame_end"]} (~{c["estimated_seconds"]}s)"')
        sh_lines.append(c["blender_cmd"])
        sh_lines.append(f'python3 -B blender_render_chunker.py --mark-done "{manifest_path.name}" --chunk {idx}')

        ps1_lines.append(f'Write-Host "[Chunk {idx}] Frames {c["frame_start"]}..{c["frame_end"]} (~{c["estimated_seconds"]}s)"')
        ps1_lines.append(f'& {c["blender_cmd"]}')
        ps1_lines.append(f'if ($LASTEXITCODE -ne 0) {{ throw "Chunk {idx} failed" }}')
        ps1_lines.append(f'python -B blender_render_chunker.py --mark-done "{manifest_path.name}" --chunk {idx}')

    sh_path.write_text("\n".join(sh_lines) + "\n", encoding="utf-8")
    ps1_path.write_text("\n".join(ps1_lines) + "\n", encoding="utf-8")
    return {
        "manifest": str(manifest_path),
        "bash_runner": str(sh_path),
        "powershell_runner": str(ps1_path),
    }


def mark_chunk_completed(manifest_path: Path, chunk_index: int) -> Dict[str, Any]:
    """Atomically mark a completed chunk in resume_manifest.json and report remaining progress."""
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    found = False
    for ch in data.get("chunks", []):
        if int(ch["chunk_index"]) == int(chunk_index):
            ch["status"] = "COMPLETED"
            ch["completed_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            found = True
            break
    if not found:
        raise ValueError(f"Chunk index {chunk_index} not found in {manifest_path}")

    completed = sum(1 for c in data["chunks"] if c.get("status") == "COMPLETED")
    total = len(data["chunks"])
    tmp_path = manifest_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(manifest_path)
    return {
        "status": "UPDATED",
        "chunk_marked_completed": chunk_index,
        "completed_chunks": completed,
        "total_chunks": total,
        "remaining_chunks": total - completed,
    }


def register_blender_addon() -> Tuple[bool, str]:
    """Optional Blender `bpy` add-on registration hook (no-op cleanly outside Blender runtime)."""
    try:
        import bpy  # type: ignore
    except ImportError:
        return False, "bpy_not_installed_cli_mode_active"

    class RENDER_OT_generate_chunk_manifest(bpy.types.Operator):
        bl_idname = "render.generate_chunk_manifest"
        bl_label = "Export Crash-Safe 90s Render Chunks"
        bl_description = "Generate 60-120s crash-safe render chunks and resume_manifest.json"

        def execute(self, context):
            scene = context.scene
            render = scene.render
            engine = str(render.engine)
            samples = int(getattr(scene.cycles, "samples", 64)) if engine == "CYCLES" else 64
            blend_path = bpy.data.filepath or "unsaved_scene.blend"
            out_dir = Path(bpy.path.abspath(render.filepath or "//render_chunks")).parent / "render_chunks"
            manifest = plan_render_chunks(
                blend_file=blend_path,
                frame_start=int(scene.frame_start),
                frame_end=int(scene.frame_end),
                fps=int(render.fps),
                width=int(render.resolution_x),
                height=int(render.resolution_y),
                samples=samples,
                engine=engine if engine in ENGINE_BASE_SEC_1080P_64S else "CYCLES",
            )
            write_resume_bundle(manifest, out_dir)
            self.report({"INFO"}, f"Wrote {manifest['estimates']['chunk_count']} render chunks to {out_dir}")
            return {"FINISHED"}

    bpy.utils.register_class(RENDER_OT_generate_chunk_manifest)
    return True, "blender_operator_registered"


def run_self_test() -> Dict[str, Any]:
    """Verify estimator math, 60-120s chunk bounds, bundle output, and atomic resume tracking."""
    spf_cycles = estimate_seconds_per_frame(width=1920, height=1080, samples=128, engine="CYCLES", gpu_tier="colab_t4")
    spf_eevee = estimate_seconds_per_frame(width=1920, height=1080, samples=64, engine="EEVEE", gpu_tier="colab_t4")
    assert spf_cycles > spf_eevee > 0.0, f"Unexpected engine timings: cycles={spf_cycles}, eevee={spf_eevee}"

    plan = plan_render_chunks(
        blend_file="product_turntable.blend",
        frame_start=1,
        frame_end=240,
        fps=24,
        width=1920,
        height=1080,
        samples=128,
        engine="CYCLES",
        gpu_tier="colab_l4",
        target_chunk_seconds=90,
    )
    assert plan["estimates"]["chunk_count"] >= 2, f"Expected multiple chunks: {plan['estimates']}"
    covered = sum(c["frame_count"] for c in plan["chunks"])
    assert covered == 240, f"Frame coverage mismatch: {covered} != 240"
    for ch in plan["chunks"][:-1]:
        assert ch["estimated_seconds"] <= 120.5, f"Chunk exceeded 120s safety cap: {ch}"

    with tempfile.TemporaryDirectory() as td:
        out_dir = Path(td) / "chunks"
        files = write_resume_bundle(plan, out_dir)
        mpath = Path(files["manifest"])
        assert mpath.is_file() and Path(files["bash_runner"]).is_file() and Path(files["powershell_runner"]).is_file()
        upd = mark_chunk_completed(mpath, 1)
        assert upd["completed_chunks"] == 1 and upd["remaining_chunks"] == plan["estimates"]["chunk_count"] - 1

    return {
        "status": "PASS",
        "cycles_1080p_128s_t4_spf": spf_cycles,
        "eevee_1080p_64s_t4_spf": spf_eevee,
        "sample_240f_chunks": plan["estimates"]["chunk_count"],
        "frames_per_chunk": plan["estimates"]["frames_per_chunk"],
        "resume_manifest_atomic_update": "VERIFIED",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Crash-Safe 60-120s Blender Animation Render Estimator & Chunker (MIT)")
    parser.add_argument("--blend", default="scene.blend", help="Path to .blend project file")
    parser.add_argument("--start", type=int, default=1, help="Start frame")
    parser.add_argument("--end", type=int, default=240, help="End frame")
    parser.add_argument("--fps", type=int, default=24, help="Frames per second")
    parser.add_argument("--width", type=int, default=1920, help="Render width px")
    parser.add_argument("--height", type=int, default=1080, help="Render height px")
    parser.add_argument("--samples", type=int, default=128, help="Render samples per pixel")
    parser.add_argument("--engine", default="CYCLES", choices=sorted(ENGINE_BASE_SEC_1080P_64S.keys()))
    parser.add_argument("--gpu", default="colab_t4", choices=sorted(GPU_SPEED_FACTORS.keys()))
    parser.add_argument("--complexity", default="medium", choices=sorted(SCENE_COMPLEXITY_MULTIPLIER.keys()))
    parser.add_argument("--chunk-sec", type=int, default=90, help="Target chunk wall time in seconds (60-120)")
    parser.add_argument("--out-dir", default="", help="Optional output folder to write resume_manifest.json & runner scripts")
    parser.add_argument("--mark-done", default="", help="Path to existing resume_manifest.json to mark --chunk completed")
    parser.add_argument("--chunk", type=int, default=0, help="Chunk index to mark completed when using --mark-done")
    parser.add_argument("--self-test", action="store_true", help="Run built-in verification self-test")
    args = parser.parse_args()

    if args.self_test:
        print(json.dumps(run_self_test(), indent=2))
        return 0

    if args.mark_done:
        if args.chunk <= 0:
            print(json.dumps({"error": "Provide --chunk >= 1 with --mark-done"}))
            return 2
        res = mark_chunk_completed(Path(args.mark_done), args.chunk)
        print(json.dumps(res, indent=2))
        return 0

    plan = plan_render_chunks(
        blend_file=args.blend,
        frame_start=args.start,
        frame_end=args.end,
        fps=args.fps,
        width=args.width,
        height=args.height,
        samples=args.samples,
        engine=args.engine,
        gpu_tier=args.gpu,
        complexity=args.complexity,
        target_chunk_seconds=args.chunk_sec,
    )
    if args.out_dir:
        written = write_resume_bundle(plan, Path(args.out_dir))
        plan["written_files"] = written
    print(json.dumps(plan, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
