#!/usr/bin/env python3
"""Cross-platform one-shot installer: pip + hook + MCP + skill, all share memory-server WAL."""
import subprocess, sys, pathlib, json, re, urllib.request, os

URL = os.getenv("ARK_MEMORY_URL", "http://127.0.0.1:8765").rstrip("/")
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
    changed=False
    if "ark-memory-local" not in m:
        m["ark-memory-local"]={"type":"local","command":["python","-m","ark_memory.mcp"],"environment":{"ARK_MEMORY_URL":URL},"enabled":True}
        changed=True
    if "ark-memory-remote" not in m:
        m["ark-memory-remote"]={"type":"remote","url":f"{URL}/mcp","enabled":True}
        changed=True
    if changed or not cfg.exists():
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(json.dumps(d, indent=2), encoding="utf-8")
        print(f"opencode mcp -> {cfg} ({'updated' if changed else 'created'})")
    else:
        print(f"opencode mcp already present -> {cfg}")
    break

# 4. test hook + mcp
print("Testing hook...")
try:
    subprocess.run([sys.executable, "-m", "ark_memory.hook", "--prompt", "test hook wiring", "--namespace", "world", "--limit", "2"], check=False)
except Exception as e:
    print(f"hook test failed (is {URL} reachable?): {e}")
print(f"Done. All agents now share {URL}")
print("Use: python -m ark_memory.hook --prompt \"hello\"  |  MCP tools remember/recall")
