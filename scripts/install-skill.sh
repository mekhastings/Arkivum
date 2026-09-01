#!/bin/sh
# Universal installer for ark-memory skill + MCP + hook - works on any agent framework
# All agents share same homepuff2 WAL at http://192.168.68.75:8765
set -e
REPO="${1:-https://github.com/mekhastings/Arkivum.git}"
URL="${ARK_MEMORY_URL:-http://192.168.68.75:8765}"
echo "Ark Memory installer -> $URL"
echo "Repo: $REPO"

# 1. Install python package (hook + mcp)
if command -v pip >/dev/null 2>&1; then
  pip install -q "git+${REPO}" || pip install -q -e . || echo "pip install failed, trying hook copy"
fi
if command -v pip3 >/dev/null 2>&1; then
  pip3 install -q "git+${REPO}" 2>/dev/null || true
fi

# 2. Try to copy skill to local agent skills dirs (opencode, codex, claude, generic)
SKILL_SRC=""
for cand in "./.agents/skills/ark-memory/SKILL.md" "ark_memory/../.agents/skills/ark-memory/SKILL.md" "/tmp/ark-skill/SKILL.md"; do
  if [ -f "$cand" ]; then SKILL_SRC="$cand"; break; fi
done
if [ -z "$SKILL_SRC" ] && command -v curl >/dev/null 2>&1; then
  mkdir -p /tmp/ark-skill
  curl -fsSL "$URL/skill.md" -o /tmp/ark-skill/SKILL.md 2>/dev/null || curl -fsSL "https://raw.githubusercontent.com/mekhastings/Arkivum/main/.agents/skills/ark-memory/SKILL.md" -o /tmp/ark-skill/SKILL.md 2>/dev/null || true
  [ -f /tmp/ark-skill/SKILL.md ] && SKILL_SRC="/tmp/ark-skill/SKILL.md"
fi

for dest in "$HOME/.agents/skills/ark-memory" "$HOME/.config/opencode/skills/ark-memory" "$HOME/.codex/skills/ark-memory" "$HOME/.claude/skills/ark-memory" "./.agents/skills/ark-memory"; do
  if [ -n "$SKILL_SRC" ] && [ -f "$SKILL_SRC" ]; then
    mkdir -p "$dest" 2>/dev/null || true
    cp "$SKILL_SRC" "$dest/SKILL.md" 2>/dev/null && echo "Skill -> $dest" || true
  fi
done

# 3. Try to auto-configure opencode mcp (if opencode config exists)
OPECODE_JSONC="$HOME/.config/opencode/opencode.jsonc"
if [ -f "$OPECODE_JSONC" ] && command -v python3 >/dev/null 2>&1; then
  python3 -c "
import json, pathlib
p = pathlib.Path('$OPECODE_JSONC')
try:
    import re
    txt = p.read_text()
    # jsonc -> strip comments crudely
    txt2 = re.sub(r'//.*', '', txt)
    data = json.loads(txt2)
except: data = {}
mcp = data.get('mcp', {})
if 'ark-memory-local' not in mcp:
    mcp['ark-memory-local'] = {'type':'local','command':['python','-m','ark_memory.mcp'],'environment':{'ARK_MEMORY_URL':'$URL','PYTHONPATH':''},'enabled':True}
    data['mcp'] = mcp
    p.write_text(json.dumps(data, indent=2))
    print('opencode mcp auto-added')
else:
    print('opencode mcp already present')
"
fi

# 4. Test hook
echo "Testing hook..."
python -m ark_memory.hook --prompt "test hook wiring" --namespace world --limit 2 2>&1 | head -20 || python3 -m ark_memory.hook --prompt "test" 2>&1 | head -20 || echo "hook test failed (is $URL reachable?)"

echo "Done. All agents now share $URL"
echo "Use: python -m ark_memory.hook --prompt \"\$USER_PROMPT\"  or  MCP tools remember/recall"
