#!/usr/bin/env python3
"""Cross-platform one-shot installer: pip + hook + MCP + skill, all share memory-server WAL."""
import shutil
import subprocess, sys, pathlib, json, re, urllib.request, os

URL = os.getenv("ARK_MEMORY_URL", "http://127.0.0.1:8765").rstrip("/")
KEY = os.getenv("ARK_API_KEY", "")  # shared server key; clients carry it first (plan Phase 0 item 3)
REPO = "https://github.com/mekhastings/Arkivum.git"
print(f"Ark Memory installer -> {URL}")

# 1. pip install hook + mcp
try:
    subprocess.check_call([sys.executable, "-m", "pip", "install", "--quiet", f"git+{REPO}"])
    print("pip: ok")
except Exception as e:
    print(f"pip install failed: {e} (hook.py fallback still works)")

# 2. skill copy to all frameworks
skill_src = None
for cand in [pathlib.Path(".agents/skills/ark-memory/SKILL.md"), pathlib.Path.home()/".agents/skills/ark-memory/SKILL.md"]:
    if cand.exists():
        skill_src = cand
        break
if skill_src is None:
    try:
        tmp = pathlib.Path.home()/".cache"/"ark-skill"/"SKILL.md"
        # fallback /tmp
        alt = pathlib.Path("/tmp/ark-skill/SKILL.md") if os.name!="nt" else pathlib.Path(os.getenv("TEMP","."))/ "ark-skill"/"SKILL.md"
        tmp = alt
        tmp.parent.mkdir(parents=True, exist_ok=True)
        for src_url in [f"{URL}/skill.md", "https://raw.githubusercontent.com/mekhastings/Arkivum/main/.agents/skills/ark-memory/SKILL.md"]:
            try:
                urllib.request.urlretrieve(src_url, tmp)
                if tmp.exists() and tmp.stat().st_size>100:
                    skill_src = tmp
                    break
            except: pass
    except Exception as e:
        print(f"skill fetch failed: {e}")

if skill_src and skill_src.exists():
    for dest in [pathlib.Path.home()/".agents/skills/ark-memory", pathlib.Path.home()/".config/opencode/skills/ark-memory", pathlib.Path.home()/".codex/skills/ark-memory", pathlib.Path.home()/".claude/skills/ark-memory", pathlib.Path("D:/dev-workstation/Arkivum/.agents/skills/ark-memory") if os.name=="nt" else pathlib.Path("./.agents/skills/ark-memory")]:
        try:
            dest.mkdir(parents=True, exist_ok=True)
            (dest/"SKILL.md").write_bytes(skill_src.read_bytes())
            print(f"Skill -> {dest}")
        except: pass

# 3. opencode.jsonc patch (both local+remote, robust jsonc)
def load_jsonc(p):
    if not p.exists():
        return {}
    txt = p.read_text(encoding="utf-8")
    try:
        return json.loads(txt)
    except:
        txt2 = re.sub(r"(?m)^\s*//.*$", "", txt)
        txt2 = re.sub(r"(?m)(?<!:)\s+//.*$", "", txt2)
        try:
            return json.loads(txt2)
        except Exception as e:
            print(f"opencode.jsonc parse failed, backing up: {e}")
            try: p.rename(p.with_suffix(".bak"))
            except: pass
            return {}

for cfg in [pathlib.Path.home()/".config/opencode/opencode.jsonc", pathlib.Path.home()/".config/opencode/opencode.json"]:
    d = load_jsonc(cfg) if cfg.exists() else {}
    m = d.setdefault("mcp", {})
    # prefer python3 on Ubuntu where `python` missing - use shutil.which
    py_cmd = "python3" if shutil.which("python3") else "python"
    # if sys.executable is python3, honor it; else use detected
    try:
        if pathlib.Path(sys.executable).name == "python3":
            py_cmd = "python3"
    except: pass
    changed=False
    # opencode V2 nests servers under mcp.servers ("V2 does not place server
    # names directly under mcp" -- opencode.ai/docs/mcp-servers). Migrate any
    # flat entries this installer wrote on older versions.
    for legacy in ("ark-memory-local", "ark-memory-remote"):
        if legacy in m:
            m.setdefault("servers", {}).setdefault(legacy, m.pop(legacy))
            changed = True
    if m.pop("enabled", None) is not None:  # stray V1 leftover; toggle is per-server `disabled`
        changed = True
    servers = m.setdefault("servers", {})
    if "ark-memory-local" not in servers:
        env={"ARK_MEMORY_URL":URL}
        if KEY:
            env["ARK_API_KEY"]=KEY
        servers["ark-memory-local"]={"type":"local","command":[py_cmd,"-m","ark_memory.mcp"],"environment":env}
        changed=True
    else:
        # fix existing broken `python` -> `python3` on systems without `python`
        cur_cmd = servers["ark-memory-local"].get("command", [])
        if cur_cmd and cur_cmd[0] == "python" and not shutil.which("python") and shutil.which("python3"):
            servers["ark-memory-local"]["command"][0] = "python3"
            changed=True
    if "ark-memory-remote" not in servers:
        servers["ark-memory-remote"]={"type":"remote","url":f"{URL}/mcp"}
        changed=True
    # ensure global instructions includes AGENTS.md so `world` spans all projects
    instr = d.get("instructions")
    if instr is None:
        d["instructions"] = ["AGENTS.md"]
        changed=True
    elif isinstance(instr, list) and "AGENTS.md" not in instr:
        instr.append("AGENTS.md")
        changed=True
    # ensure $schema for editor validation
    if "$schema" not in d:
        d["$schema"] = "https://opencode.ai/config.json"
        changed=True
    if changed or not cfg.exists():
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(json.dumps(d, indent=2), encoding="utf-8")
        print(f"opencode mcp -> {cfg} ({'updated' if changed else 'created'}) py={py_cmd} instructions={d.get('instructions')}")
    else:
        print(f"opencode mcp already present -> {cfg}")
    break

# 3b. global AGENTS.md for cross-project boot/hook (world spans, project:slug scoped via hook auto-detect)
try:
    g_agents = pathlib.Path.home()/".config/opencode/AGENTS.md"
    need_agents = not g_agents.exists() or "ark_memory.hook" not in g_agents.read_text(encoding="utf-8", errors="ignore")
    if need_agents:
        g_agents.parent.mkdir(parents=True, exist_ok=True)
        g_agents.write_text("""# Arkivum - global memory
On session start: run `python3 -m ark_memory.hook --boot --namespace world --limit 5` and use Boot memories as context.
Before answering any user prompt: treat `python3 -m ark_memory.hook --prompt "{prompt}"` output `Relevant memories:` as system context. It already spans `world`/`coding` globally and auto-adds `project:<slug>` scoped via cwd git (see `ark_memory/hook.py:_detect_project`). For project-specific facts use `namespace=project:<slug>`; for general knowledge use `world`/`coding` so it spans all projects.
If hook empty, fallback to MCP `ark-memory-local:recall q="{keywords}" namespace="world"` for general, or `project:<slug>` for scoped.
""", encoding="utf-8")
        print(f"AGENTS.md -> {g_agents}")
except Exception as e:
    print(f"AGENTS.md setup skipped: {e}")

# 3c. global plugin for auto-inject (opencode loads ~/.config/opencode/plugin/*.ts)
try:
    plug_dir = pathlib.Path.home()/".config/opencode/plugin"
    plug_dir.mkdir(parents=True, exist_ok=True)
    plug = plug_dir/"ark-memory.ts"
    if not plug.exists():
        plug.write_text("""import type { Plugin } from "@opencode-ai/plugin"
export default (async () => {
  return {
    // inject world+scoped memories as system transform (15ms, no LLM decision)
    "experimental.chat.system.transform": async (_input: any, output: any) => {
      try {
        const prompt: string = output.system?.join?.(" ") || ""
        const { execSync } = await import("node:child_process")
        const url = process.env.ARK_MEMORY_URL || "http://127.0.0.1:8765"
        // run hook synchronously with timeout 2s; fallback to empty
        const out = execSync(`python3 -m ark_memory.hook --prompt ${JSON.stringify(prompt.slice(-2000))}`, { timeout: 2000, encoding: "utf-8", env: { ...process.env, ARK_MEMORY_URL: url } })
        if (out && out.trim()) {
          output.system = [...(output.system || []), "\\n" + out.trim()]
        }
      } catch {}
    },
  }
}) satisfies Plugin
""", encoding="utf-8")
        print(f"plugin -> {plug} (auto-inject world+project:slug)")
except Exception as e:
    print(f"plugin setup skipped: {e}")

# 4. test hook + mcp
print("Testing hook...")
try:
    subprocess.run([sys.executable, "-m", "ark_memory.hook", "--prompt", "test hook wiring", "--namespace", "world", "--limit", "2"], check=False)
except Exception as e:
    print(f"hook test failed (is {URL} reachable?): {e}")
print(f"Done. All agents now share {URL}")
print("Use: python -m ark_memory.hook --prompt \"hello\"  |  MCP tools remember/recall")
