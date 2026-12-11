#!/bin/sh
# Universal installer for ark-memory skill + MCP + hook - works on any agent framework
# All agents share the same memory-server WAL (default below; ARK_MEMORY_URL for remote)
set -e
REPO="${1:-https://github.com/mekhastings/Arkivum.git}"
URL="${ARK_MEMORY_URL:-http://127.0.0.1:8765}"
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

# 3. Try to auto-configure opencode mcp + global AGENTS.md + plugin (spans projects world/coding, scoped project:slug via hook auto-detect)
OPECODE_JSONC="$HOME/.config/opencode/opencode.jsonc"
if command -v python3 >/dev/null 2>&1; then
  PY_CMD="python3"; [ -x "$(command -v python)" ] || PY_CMD="python3"
  python3 -c "
import json, pathlib, re, shutil, os
url=os.getenv('ARK_MEMORY_URL','http://127.0.0.1:8765')
# resolve jsonc path with fallback
for cand in [os.path.expanduser('~/.config/opencode/opencode.jsonc'), os.path.expanduser('~/.config/opencode/opencode.json')]:
    p=pathlib.Path(cand)
    try:
        txt=p.read_text() if p.exists() else ''
        data=json.loads(re.sub(r'//.*','',txt)) if txt.strip() else {}
    except:
        try:
            txt2=re.sub(r'(?m)^\s*//.*$','',txt); txt2=re.sub(r'(?m)(?<!:)\s+//.*$','',txt2); data=json.loads(txt2)
        except:
            data={}
    d=data
    m=d.setdefault('mcp',{})
    py='python3' if shutil.which('python3') else 'python'
    changed=False
    if 'ark-memory-local' not in m:
        m['ark-memory-local']={'type':'local','command':[py,'-m','ark_memory.mcp'],'environment':{'ARK_MEMORY_URL':url},'enabled':True}
        changed=True
    else:
        cur=m['ark-memory-local'].get('command',[])
        if cur and cur[0]=='python' and not shutil.which('python') and shutil.which('python3'):
            m['ark-memory-local']['command'][0]='python3'; changed=True
    if 'ark-memory-remote' not in m:
        m['ark-memory-remote']={'type':'remote','url':f'{url}/mcp','enabled':True}
        changed=True
    instr=d.get('instructions')
    if instr is None:
        d['instructions']=['AGENTS.md']; changed=True
    elif isinstance(instr,list) and 'AGENTS.md' not in instr:
        instr.append('AGENTS.md'); changed=True
    if '\$schema' not in d:
        d['\$schema']='https://opencode.ai/config.json'; changed=True
    if changed or not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(d, indent=2))
        print(f'opencode mcp -> {p} py={py} instructions={d.get(\"instructions\")}')
    else:
        print(f'opencode mcp already present -> {p}')
    break
"
  # global AGENTS.md for cross-project world span
  mkdir -p "$HOME/.config/opencode"
  if [ ! -f "$HOME/.config/opencode/AGENTS.md" ] || ! grep -q "ark_memory.hook" "$HOME/.config/opencode/AGENTS.md" 2>/dev/null; then
    cat > "$HOME/.config/opencode/AGENTS.md" <<'AGENTSEOF'
# Arkivum - global memory
On session start: run `python3 -m ark_memory.hook --boot --namespace world --limit 5` and use Boot memories as context.
Before answering any user prompt: treat `python3 -m ark_memory.hook --prompt "{prompt}"` output `Relevant memories:` as system context. It already spans `world`/`coding` globally and auto-adds `project:<slug>` scoped via cwd git (see ark_memory/hook.py:_detect_project). For project-specific facts use `namespace=project:<slug>`; for general knowledge use `world`/`coding` so it spans all projects.
If hook empty, fallback to MCP `ark-memory-local:recall q="{keywords}" namespace="world"` for general, or `project:<slug>` for scoped.
AGENTSEOF
    echo "AGENTS.md -> $HOME/.config/opencode/AGENTS.md"
  fi
  # global plugin for auto-inject (world+scoped)
  mkdir -p "$HOME/.config/opencode/plugin"
  if [ ! -f "$HOME/.config/opencode/plugin/ark-memory.ts" ]; then
    cat > "$HOME/.config/opencode/plugin/ark-memory.ts" <<'PLUGINEOF'
import type { Plugin } from "@opencode-ai/plugin"
export default (async () => {
  return {
    "experimental.chat.system.transform": async (_input: any, output: any) => {
      try {
        const prompt: string = output.system?.join?.(" ") || ""
        const { execSync } = await import("node:child_process")
        const url = process.env.ARK_MEMORY_URL || "http://127.0.0.1:8765"
        const out = execSync(`python3 -m ark_memory.hook --prompt ${JSON.stringify(prompt.slice(-2000))}`, { timeout: 2000, encoding: "utf-8", env: { ...process.env, ARK_MEMORY_URL: url } })
        if (out && out.trim()) {
          output.system = [...(output.system || []), "\n" + out.trim()]
        }
      } catch {}
    },
  }
}) satisfies Plugin
PLUGINEOF
    echo "plugin -> $HOME/.config/opencode/plugin/ark-memory.ts (auto-inject world+project:slug)"
  fi
fi

# 4. Test hook (prefer python3 on Ubuntu where python missing)
echo "Testing hook..."
if command -v python3 >/dev/null 2>&1; then
  python3 -m ark_memory.hook --prompt "test hook wiring" --namespace world --limit 2 2>&1 | head -20 || echo "hook test failed (is $URL reachable?)"
else
  python -m ark_memory.hook --prompt "test hook wiring" --namespace world --limit 2 2>&1 | head -20 || echo "hook test failed (is $URL reachable?)"
fi

echo "Done. All agents now share $URL"
echo "Use: python -m ark_memory.hook --prompt \"\$USER_PROMPT\"  or  MCP tools remember/recall"
