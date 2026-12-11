#!/bin/sh
# One-liner for any agent machine (laptop, WSL, the memory server itself)
# All share the same memory-server WAL (default below; set ARK_MEMORY_URL for remote)
set -e
URL="${ARK_MEMORY_URL:-http://127.0.0.1:8765}"
echo "Installing Ark Memory hook -> $URL"
pip install -q git+https://github.com/mekhastings/Arkivum.git || pip install -q -e .
python -m ark_memory.hook --prompt "test hook wiring" --namespace world --limit 2 | head -20
echo "Hook ready. Use: python -m ark_memory.hook --prompt \"\$USER_PROMPT\""
echo "For opencode, add to opencode.jsonc mcp.ark-memory-local as in AGENTS.md"
