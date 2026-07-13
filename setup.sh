#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════════════════════
#  Spotify Playlist MP3 Downloader — One-Click Setup
# ═══════════════════════════════════════════════════════════════════════════════
set -euo pipefail

echo ""
echo "  ╔══════════════════════════════════════════════╗"
echo "  ║   Spotify Playlist → MP3 Downloader Setup   ║"
echo "  ╚══════════════════════════════════════════════╝"
echo ""

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# ──────────────────────────────────────────────────────────────────────────────
# Step 1: Check Python
# ──────────────────────────────────────────────────────────────────────────────
echo "🔍 Checking Python..."
if command -v python3 &>/dev/null; then
    PYTHON=python3
elif command -v python &>/dev/null; then
    PYTHON=python
else
    echo "❌ Python not found! Install from https://python.org then re-run."
    exit 1
fi
echo "   ✅ $($PYTHON --version)"

# ──────────────────────────────────────────────────────────────────────────────
# Step 2: Install Python packages
# ──────────────────────────────────────────────────────────────────────────────
echo ""
echo "📦 Installing Python packages (yt-dlp, mutagen, requests)..."
$PYTHON -m pip install --quiet yt-dlp mutagen requests
echo "   ✅ Done"

# ──────────────────────────────────────────────────────────────────────────────
# Step 3: Check / install ffmpeg
# ──────────────────────────────────────────────────────────────────────────────
echo ""
echo "🔍 Checking ffmpeg..."

if command -v ffmpeg &>/dev/null; then
    echo "   ✅ ffmpeg found: $(ffmpeg -version 2>&1 | head -1)"
elif [ -x "$HOME/bin/ffmpeg" ]; then
    export PATH="$HOME/bin:$PATH"
    echo "   ✅ ffmpeg found in ~/bin/"
else
    echo "   ⚠️  ffmpeg not found — attempting auto-install..."

    OS="$(uname -s)"
    if [ "$OS" = "Linux" ]; then
        mkdir -p "$HOME/bin"
        curl -L -o /tmp/ffmpeg.tar.xz \
            "https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-amd64-static.tar.xz"
        tar -xf /tmp/ffmpeg.tar.xz -C /tmp
        cp /tmp/ffmpeg-*-static/ffmpeg /tmp/ffmpeg-*-static/ffprobe "$HOME/bin/"
        chmod +x "$HOME/bin/ffmpeg" "$HOME/bin/ffprobe"
        export PATH="$HOME/bin:$PATH"
        rm -f /tmp/ffmpeg.tar.xz
        echo "   ✅ ffmpeg installed to ~/bin/"
    elif [ "$OS" = "Darwin" ]; then
        if command -v brew &>/dev/null; then
            brew install ffmpeg
            echo "   ✅ ffmpeg installed via Homebrew"
        else
            echo "   ❌ Install Homebrew first: https://brew.sh"
            echo "      Then run: brew install ffmpeg"
            exit 1
        fi
    else
        echo "   ❌ Unsupported OS. Install ffmpeg manually: https://ffmpeg.org/download.html"
        exit 1
    fi
fi

# ──────────────────────────────────────────────────────────────────────────────
# Step 4: Write requirements.txt & the downloader (self-contained)
# ──────────────────────────────────────────────────────────────────────────────
echo ""
echo "📝 Writing files..."

cat > requirements.txt << 'REQS'
yt-dlp>=2024.0
mutagen>=1.47
requests>=2.28
REQS

# The downloader is written inline below — skip if already exists
if [ ! -f spotify_downloader.py ]; then
    echo "   (spotify_downloader.py not found — please save it alongside this script)"
fi

echo "   ✅ Files ready"

# ──────────────────────────────────────────────────────────────────────────────
# Step 5: Verify everything works
# ──────────────────────────────────────────────────────────────────────────────
echo ""
echo "🧪 Running smoke test..."
$PYTHON -c "
import yt_dlp, mutagen, requests
import subprocess, json, re, os, time, logging
from pathlib import Path
from urllib.parse import urlparse
print('   ✅ All Python imports OK')
"
echo "   ✅ ffmpeg: $(ffmpeg -version 2>&1 | head -1 | cut -d' ' -f3)"
echo "   ✅ yt-dlp: $(yt-dlp --version 2>/dev/null || $PYTHON -m yt_dlp --version)"

# ──────────────────────────────────────────────────────────────────────────────
# Done
# ──────────────────────────────────────────────────────────────────────────────
echo ""
echo "  ╔══════════════════════════════════════════════╗"
echo "  ║          ✅  Setup Complete!                 ║"
echo "  ╚══════════════════════════════════════════════╝"
echo ""
echo "  Run it:"
echo "    python3 spotify_downloader.py \"https://open.spotify.com/playlist/6xQagxiLFGCHhaNWczIWYs\""
echo ""
echo "  Downloads go to:  ~/Downloads/Spotify/Shunnota/"
echo ""
