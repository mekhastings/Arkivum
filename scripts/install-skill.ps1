# Universal installer for Windows (PowerShell) - any agent
$Url = $env:ARK_MEMORY_URL
if (-not $Url) { $Url = "http://127.0.0.1:8765" }  # default; set $env:ARK_MEMORY_URL for a remote memory server
$Repo = "https://github.com/mekhastings/Arkivum.git"
Write-Host "Ark Memory installer -> $Url"

pip install -q "git+$Repo" 2>$null
if (-not $?) { pip install -q -e . 2>$null }

$skillSrc = $null
foreach ($cand in @(".\.agents\skills\ark-memory\SKILL.md", "$env:TEMP\ark-skill\SKILL.md")) {
  if (Test-Path $cand) { $skillSrc = $cand; break }
}
if (-not $skillSrc) {
  New-Item -ItemType Directory -Force -Path "$env:TEMP\ark-skill" | Out-Null
  try { Invoke-WebRequest -Uri "$Url/skill.md" -OutFile "$env:TEMP\ark-skill\SKILL.md" -UseBasicParsing } catch {}
  try { Invoke-WebRequest -Uri "https://raw.githubusercontent.com/mekhastings/Arkivum/main/.agents/skills/ark-memory/SKILL.md" -OutFile "$env:TEMP\ark-skill\SKILL.md" -UseBasicParsing } catch {}
  if (Test-Path "$env:TEMP\ark-skill\SKILL.md") { $skillSrc = "$env:TEMP\ark-skill\SKILL.md" }
}

foreach ($dest in @("$env:USERPROFILE\.agents\skills\ark-memory", "$env:USERPROFILE\.config\opencode\skills\ark-memory", "$env:USERPROFILE\.codex\skills\ark-memory", ".\.agents\skills\ark-memory")) {
  if ($skillSrc -and (Test-Path $skillSrc)) {
    New-Item -ItemType Directory -Force -Path $dest | Out-Null
    Copy-Item -Force $skillSrc "$dest\SKILL.md" -ErrorAction SilentlyContinue
    if (Test-Path "$dest\SKILL.md") { Write-Host "Skill -> $dest" }
  }
}

# opencode mcp auto-add
$opencode = "$env:USERPROFILE\.config\opencode\opencode.jsonc"
if (Test-Path $opencode) {
  $txt = Get-Content $opencode -Raw
  if ($txt -notmatch "ark-memory-local") {
    Write-Host "Add mcp.ark-memory-local to $opencode manually (see SKILL.md)"
  } else { Write-Host "opencode mcp already present" }
}

Write-Host "Testing hook..."
try { python -m ark_memory.hook --prompt "test hook wiring" --namespace world --limit 2 | Select-Object -First 5 | Out-String -Width 800 | Write-Host } catch { Write-Host "hook test failed (is $Url reachable?)" }
Write-Host "Done. All agents now share $Url"
