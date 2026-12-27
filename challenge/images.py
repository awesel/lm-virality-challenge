"""Modal container images for the orchestrator, L4 GPU worker, and agent sandboxes."""

from __future__ import annotations

from pathlib import Path

import modal

from challenge.config import BLENDER_URL

_SANDBOX_LOCAL_DIR = Path(__file__).resolve().parent.parent / "sandbox"

ORCHESTRATOR_IMAGE = (
    modal.Image.debian_slim(python_version="3.12")
    .add_local_python_source("challenge")
    .add_local_dir(str(_SANDBOX_LOCAL_DIR), remote_path="/app/sandbox")
)

GPU_API_IMAGE = (
    modal.Image.debian_slim(python_version="3.12")
    .pip_install("fastapi[standard]", "python-multipart")
    .add_local_python_source("challenge")
)

GPU_WORKER_IMAGE = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install(
        "curl",
        "xz-utils",
        "ca-certificates",
        "ffmpeg",
        "xvfb",
        "libx11-6",
        "libxxf86vm1",
        "libxfixes3",
        "libxi6",
        "libxkbcommon0",
        "libsm6",
        "libgl1",
        "libegl1",
        "libgomp1",
        "libxrender1",
        "libxcursor1",
        "libxrandr2",
        "libxinerama1",
        "libfreetype6",
        "libsndfile1",
        "espeak-ng",
    )
    .run_commands(
        f"mkdir -p /opt/blender && "
        f"curl -fsSL '{BLENDER_URL}' | tar -xJ --strip-components=1 -C /opt/blender && "
        f"ln -sf /opt/blender/blender /usr/local/bin/blender && "
        f"blender --version",
    )
    .pip_install(
        "numpy",
        "scipy",
        "pillow",
        "imageio",
        "imageio-ffmpeg",
        "soundfile",
        "fastapi",
        "python-multipart",
        "torch",
    )
    .add_local_python_source("challenge")
)

SANDBOX_IMAGE = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install(
        "curl",
        "git",
        "ffmpeg",
        "imagemagick",
        "jq",
        "ripgrep",
        "ca-certificates",
        "sudo",
        "python3-pip",
        "python3-venv",
        "pkg-config",
        "gcc",
        "g++",
        "libcairo2-dev",
        "libpango1.0-dev",
        "espeak-ng",
        "libsndfile1",
        "fontconfig",
        "fonts-dejavu-core",
        "fonts-liberation",
        "fonts-noto-color-emoji",
    )
    .run_commands(
        "curl -fsSL https://deb.nodesource.com/setup_22.x | bash -",
        "apt-get install -y nodejs",
        "npm install -g @anthropic-ai/claude-code@latest @openai/codex@latest",
        "mkdir -p /usr/share/fonts/truetype/poppins && "
        "for w in Regular Medium SemiBold Bold ExtraBold; do "
        "curl -fsSL https://raw.githubusercontent.com/google/fonts/main/ofl/poppins/Poppins-${w}.ttf "
        "-o /usr/share/fonts/truetype/poppins/Poppins-${w}.ttf; done && fc-cache -fv",
        "pip install --no-cache-dir torch==2.6.0 --index-url https://download.pytorch.org/whl/cpu",
        "pip install --no-cache-dir 'kokoro>=0.9.4' soundfile edge-tts pycairo cairosvg pillow numpy scipy matplotlib imageio imageio-ffmpeg moviepy pygame playwright",
        "python3 -m spacy download en_core_web_sm",
        "PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers playwright install chromium --with-deps && chmod -R a+rX /opt/pw-browsers",
        "mkdir -p /opt/hf_cache && HF_HOME=/opt/hf_cache python3 -c \""
        "from kokoro import KPipeline; "
        "p_b = KPipeline(lang_code='b', repo_id='hexgrad/Kokoro-82M'); "
        "list(p_b('Hello.', voice='bf_emma')); "
        "list(p_b('Hello.', voice='bm_george')); "
        "p_a = KPipeline(lang_code='a', repo_id='hexgrad/Kokoro-82M'); "
        "list(p_a('Hello.', voice='af_heart')); "
        "list(p_a('Hello.', voice='am_adam'))\" && chmod -R a+rX /opt/hf_cache",
        "useradd -m -s /bin/bash agent && echo 'agent ALL=(ALL) NOPASSWD:ALL' >> /etc/sudoers",
    )
    .run_commands(
        "apt-get update && apt-get install -y --no-install-recommends blender && rm -rf /var/lib/apt/lists/*",
        "pip install --no-cache-dir manim pymunk pydub",
        "mkdir -p /opt/web_libs && cd /opt/web_libs && npm init -y && npm install three gsap d3 matter-js && chmod -R a+rX /opt/web_libs",
    )
)
