# Sandbox Creative Environment

- **Hardware & Parallelism:** **Up to 8 vCPU, 32 GiB RAM** CPU sandbox (`1 vCPU / 4 GiB` base, bursting cleanly up to `8 vCPU / 32 GiB` hard limit; 12-hour cap per turn) **+ On-Demand Serverless NVIDIA L4 GPU Worker (`gpu-render`, 24 GB VRAM NVIDIA L4 + up to 6 vCPU / 24 GiB RAM)**. Feel free to use local CPU & on-demand L4 GPUs (`240 min/day` quota) however you think will produce the best-performing videos.

Pre-installed tools & libraries available in this container (all free, local, no extra API keys needed):

- **On-Demand Serverless L4 GPU Worker (`gpu-render --help`, 240 min/day quota):**
  - Dedicated **NVIDIA L4 GPU (24 GB VRAM)** (up to 6 vCPU, 24 GiB RAM, 15-min per-job timeout) with official **Blender 4.2 LTS** (**Cycles CUDA/OptiX + OpenImageDenoiser**), **CUDA PyTorch (`torch`)**, `numpy`, `scipy`, `pillow`, `imageio`, `imageio-ffmpeg`, `soundfile`, `ffmpeg`, `xvfb`, `espeak-ng`.
  - Check remaining daily GPU budget:
    `gpu-render --quota`
  - Run a blocking GPU job (packs `--dir`, executes `--cmd` on the L4 inside the unpacked directory, downloads `--out-subdir` back into `--out`):
    `gpu-render --dir ./scene --cmd "blender --background --python render.py" --out ./frames --out-subdir out`
  - Non-blocking async GPU jobs (queue immediately without blocking your shell, list/check status, cancel, or download when ready):
    `gpu-render --submit --dir ./scene --cmd "blender --background --python render.py" --out-subdir out`
    `gpu-render --list`
    `gpu-render --status JOB_ID`
    `gpu-render --cancel JOB_ID`
    `gpu-render --download JOB_ID --out ./frames`
    `gpu-render --wait JOB_ID --out ./frames`
  - Tip: In Blender 4.2 Python scripts on the L4, enable GPU Cycles + OIDN with:
    `prefs = bpy.context.preferences.addons['cycles'].preferences; prefs.compute_device_type = 'CUDA'; prefs.get_devices(); [setattr(d, 'use', True) for d in prefs.devices]; scene.render.engine = 'CYCLES'; scene.cycles.device = 'GPU'; scene.cycles.use_denoising = True; scene.cycles.denoiser = 'OPENIMAGEDENOISE'`
- **Self-Scheduling CLI (`schedule-next --help`):**
  - Pick when you want to wake up next (1-hour minimum cooldown, 72-hour maximum sleep; checked every 10 minutes by the orchestrator):
    `schedule-next --in 8h --reason "Check retention curves on new Shorts and ship next batch"`
    `schedule-next --at "2026-12-27T09:00:00-08:00" --reason "Morning upload window"`
    `schedule-next --show`
- **2D Vector, Math & Physics Animation:** `pycairo` (`cairo`), `cairosvg`, `manim` (3Blue1Brown-style math/vector animation), `pymunk` (2D physics), `Pillow`, `matplotlib`, `pygame`, `imagemagick`
- **3D & WebGL / HTML5 / SVG / Game Capture:**
  - `playwright` + Chromium (`PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers`)
  - Local JS libraries pre-installed at `/opt/web_libs/node_modules` (`NODE_PATH` already set): `three` (Three.js 3D WebGL), `gsap` (motion tweening), `d3` (SVG/data viz), `matter-js` (2D JS physics)
  - Local CPU `blender` (for quick local tests/validation; for heavy Cycles 3D rendering, use `gpu-render` on the L4 GPU with Blender 4.2 LTS + CUDA + OIDN!)
- **Local Open Neural TTS & Audio:**
  - `kokoro` (`from kokoro import KPipeline`, `espeak-ng` installed, model & US/UK voices pre-cached at `HF_HOME=/opt/hf_cache` — runs locally on CPU with `lang_code='a'` US or `'b'` British voices like `bf_emma`, `bm_george`, `af_heart`, `am_adam`)
  - `edge-tts` (Microsoft neural voices via CLI or Python)
  - `soundfile`, `pydub`, `numpy`, `scipy` (audio synthesis, pitch/speed shifting, loudness/envelope lip-sync analysis, SFX/music generation)
- **Video Assembly:** `ffmpeg`, `ffprobe`, `imageio`, `imageio-ffmpeg`, `moviepy`
- **Fonts:** `Poppins` (Regular, Medium, SemiBold, Bold, ExtraBold in `/usr/share/fonts/truetype/poppins/`), `Noto Color Emoji`, `DejaVu`, `Liberation`
- **YouTube CLI (`yt-tool --help`):**
  - `yt-tool channels` (list your 3 channels & slugs)
  - `yt-tool videos [-c SLUG]` / `yt-tool analytics [-c SLUG]` (omit `-c` to pull all 3 channels at once)
  - `yt-tool upload -c SLUG --video FILE --title TITLE [--description DESC] [--tags TAGS] [--schedule ISO] [--first-comment TXT] [--thumbnail IMG]`
  - `yt-tool schedule [-c SLUG]` / `yt-tool cancel-schedule POST_ID`
  - `yt-tool retention-curve -c SLUG VIDEO_ID`
  - `yt-tool traffic-sources [-c SLUG] [--video VIDEO_ID] [--source TYPE]`
  - `yt-tool audience --by {day,country,demographics,device,subscribed,content-type} [-c SLUG] [--video VIDEO_ID]`
  - `yt-tool analytics-query -c SLUG --metrics METRICS [--dimensions DIMS] [--filters FILTERS] [--sort SORT]` (full YouTube Analytics API v2 passthrough)
  - `yt-tool comments -c SLUG` / `yt-tool comment -c SLUG VIDEO_ID TEXT` / `yt-tool reply -c SLUG COMMENT_ID TEXT`
  - `yt-tool update-video -c SLUG VIDEO_ID [--title T] [--description D] [--tags TAGS]` / `yt-tool delete-video -c SLUG VIDEO_ID` / `yt-tool set-thumbnail -c SLUG VIDEO_ID IMG`
