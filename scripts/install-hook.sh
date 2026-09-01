#!/bin/sh
# One-liner for any agent machine (MacBook Air, WSL, homepuff2)
# All share same homepuff2 WAL at http://192.168.68.75:8765
set -e
URL="${ARK_MEMORY_URL:-http://192.168.68.75:8765}"
echo "Installing Ark Memory hook -> $URL"
pip install -q git+https://github.com/mekhastings/Arkivum.git || pip install -q -e .
python -m ark_memory.hook --prompt "test hook wiring" --namespace world --limit 2 | head -20
echo "Hook ready. Use: python -m ark_memory.hook --prompt \"\$USER_PROMPT\""
echo "For opencode, add to opencode.jsonc mcp.ark-memory-local as in AGENTS.md"
