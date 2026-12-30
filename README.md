# blender-render-chunker (MIT)

Zero-dependency Python 3 CLI and Blender (`bpy`) add-on that estimates Cycles/Eevee render time by resolution, sample count, scene complexity, and GPU tier—then splits long animations into crash-safe **60–120 second frame chunks** backed by an atomic `resume_manifest.json`.

## Why It Exists
Unattended overnight renders and Google Colab GPU sessions frequently disconnect, hit VRAM spikes, or reboot halfway through a 600-frame Cycles render. Rendering directly to an MP4 container loses the entire file on crash; rendering unbounded PNG batches without a resume ledger forces manual frame accounting after every interruption.

`blender-render-chunker` computes exact chunk boundaries targeting `60–120s` per batch, outputs PNG frame sequences, generates runnable Bash (`run_pending.sh`) and PowerShell (`run_pending.ps1`) scripts, and tracks each completed chunk atomically inside `resume_manifest.json`.

## Quick Start (Standalone CLI)

```bash
# 1. Verify self-test (zero dependencies, Python 3.9+)
python -B blender_render_chunker.py --self-test

# 2. Plan a 600-frame 1080p Cycles render on a Colab L4 GPU targeting 90s chunks
python -B blender_render_chunker.py \
  --blend product_hero.blend \
  --start 1 --end 600 --fps 24 \
  --width 1920 --height 1080 --samples 128 \
  --engine CYCLES --gpu colab_l4 --complexity medium \
  --chunk-sec 90 --out-dir ./render_queue

# 3. Mark a completed chunk atomically
python -B blender_render_chunker.py --mark-done ./render_queue/resume_manifest.json --chunk 1
```

## Installing Inside Blender (`3.6+` / `4.x`)
1. Open Blender -> **Edit -> Preferences -> Add-ons -> Install**.
2. Select `blender_render_chunker.py` and enable **Render: Blender Render Chunker**.
3. Open Operator Search (`F3`) and invoke **Export Crash-Safe 90s Render Chunks** to write `resume_manifest.json`, `run_pending.sh`, and `run_pending.ps1` beside your output directory.

## Supported Hardware Tiers
`cpu_8core`, `colab_t4`, `colab_l4`, `colab_a100`, `rtx_3060`, `rtx_4070`, `rtx_4090`, `apple_m3_max`.

## License
Released under the **MIT License** (`LICENSE`). Free for personal, agency, and commercial pipeline use.
