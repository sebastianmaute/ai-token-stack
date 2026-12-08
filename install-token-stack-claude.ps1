#Requires -Version 5.1
<#
.SYNOPSIS
    One-shot installer for the Claude token-optimization stack.

.DESCRIPTION
    Installs one tool per job and wires them into Claude Code (default) or
    Claude Desktop (-ClaudeDesktop):

      Context-Mode  shell/tool output       sandboxes large tool output (MCP + hooks)
      SigMap        code navigation         ranks files, serves signatures (MCP)
      Caveman       response style          terse replies (hooks)
      ast-grep      structural code search  plain CLI (sg / ast-grep), no MCP

    RTK, tokf, LeanCTX, codebase-memory-mcp, Repomix (MCP) and caveman-shrink
    are no longer installed: each duplicated one of the tools above. If an
    earlier run wired them in, this script unwires them (hooks and MCP entries;
    the binaries stay on disk).

    Nothing here needs Rust or the MSVC compiler.

    Run once per machine. Re-running is safe -- every step is idempotent.

    Prerequisites (must be installed before running):
      - Git for Windows  https://git-scm.com/download/win
      - Node.js >= 18    https://nodejs.org  (Context-Mode needs 22.5+)

.PARAMETER SkipClone
    Skip cloning the caveman repo (use if you already cloned it next to this script).

.PARAMETER ClaudeDesktop
    Wire tools into Claude Desktop (%APPDATA%\Claude\claude_desktop_config.json)
    instead of Claude Code. Only MCP servers are registered -- Claude Desktop
    has no hook system, so Caveman is activated by saying "caveman mode" in chat.

.EXAMPLE
    .\install-token-stack-claude.ps1

.EXAMPLE
    .\install-token-stack-claude.ps1 -SkipClone

.EXAMPLE
    .\install-token-stack-claude.ps1 -ClaudeDesktop
#>

param(
    [switch]$SkipClone,
    [switch]$ClaudeDesktop
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

# ============================================================================
# CONFIG -- upstream repo URLs
# ============================================================================
$REPOS = [ordered]@{
    "caveman"   = "https://github.com/JuliusBrussee/caveman.git"
}

# Tools dropped from the stack, and how to unwire each one if an earlier run
# installed it. MCP server names are removed from the user / Desktop config.
$DROPPED_MCP_SERVERS = @("repomix", "caveman-shrink", "lean-ctx", "codebase-memory", "codebase-memory-mcp")
# Context-Mode is installed as a Claude Code plugin: that brings its hooks too.
$CTX_MODE_MARKETPLACE = "mksglu/context-mode"
$CTX_MODE_PLUGIN      = "context-mode@context-mode"

# Hook commands that run a dropped tool. Must match $DROPPED_HOOK_PATTERN in the verifier.
# The tool must be what the hook runs: the first word (optionally a path,
# optionally quoted), the program after a launcher (cmd /c, npx, env), or the
# script an interpreter (node, bash, pwsh...) runs: its first non-option
# argument. Which options take a value differs per interpreter (bash -ex is
# two switches, pwsh -ex Bypass is -ExecutionPolicy), so each family has its own. A hook that only mentions the name -- as an argument, in an echo,
# in a -c / -Command body -- doesn't match.
$DROPPED_HOOK_PATTERN = '^\s*(?:(?:"(?:[^"]*[\\/])?|(?:[^"''\s]*[\\/])?)(?:(?:node(?:\.exe)?"?\s+(?:(?:-(?:r|-require|-import|-loader|-experimental-loader|-title|-env-file)\s+\S+|-(?!(?:c|e|p|-check|-eval|-print|r|-require|-import|-loader|-experimental-loader|-title|-env-file)(?:\s|$))\S+)\s+)*|(?:bash|sh)(?:\.exe)?"?\s+(?:(?:-[a-bd-z]*o\s+\S+|--(?:rcfile|init-file)\s+\S+|-[a-bd-z]*[a-bd-np-z]|--(?!(?:rcfile|init-file)(?:\s|$))[\w-]+)\s+)*|(?:pwsh|powershell)(?:\.exe)?"?\s+(?:(?:-(?:ExecutionPolicy|ep|exec|ex|WorkingDirectory|wd|Version|WindowStyle|w|InputFormat|OutputFormat|ConfigurationName|o)\s+\S+|-(?!(?:c|e|ec|Command|EncodedCommand|ExecutionPolicy|ep|exec|ex|WorkingDirectory|wd|Version|WindowStyle|w|InputFormat|OutputFormat|ConfigurationName|o)(?:\s|$))\S+)\s+)*)|(?:cmd(?:\.exe)?"?(?:\s+/[^ck\s]\S*)*\s+/[ck]|npx(?:\.cmd)?"?(?:\s+-\S+)*|env(?:\s+-\S+|\s+\w+=\S*)*)\s+))?(?:"(?:[^"]*[\\/])?|(?:[^"''\s]*[\\/])?)(rtk|lean-ctx|tokf)((-[\w.-]+)?\.(sh|ps1|js|cmd)|\.exe)?([\s"'']|$)'

$DROPPED_HOOK_UNINSTALLS = [ordered]@{
    "rtk"      = @("init", "-g", "--uninstall")
    "lean-ctx" = @("uninstall")
    "tokf"     = @("hook", "uninstall", "--global")
}

# ============================================================================
# PATHS -- all dynamic, no hardcoded usernames
# ============================================================================
$SCRIPT_DIR      = $PSScriptRoot
$CAVEMAN_DIR     = Join-Path $SCRIPT_DIR "caveman"
$CLAUDE_DIR      = Join-Path $env:USERPROFILE ".claude"
$USER_CONFIG     = Join-Path $env:USERPROFILE ".claude.json"
$DESKTOP_CONFIG  = Join-Path $env:APPDATA "Claude\claude_desktop_config.json"

$GIT_BIN = @(
    (Join-Path $env:LOCALAPPDATA "Programs\Git\bin"),
    "C:\Program Files\Git\bin"
) | Where-Object { Test-Path $_ } | Select-Object -First 1

# ============================================================================
# HELPERS
# ============================================================================

$_stepIndex = 0

function Write-Step([string]$msg) {
    $script:_stepIndex++
    Write-Host ""
    Write-Host "[$script:_stepIndex] $msg" -ForegroundColor Cyan
}

function Write-Ok([string]$msg)   { Write-Host "    OK  $msg" -ForegroundColor Green }
function Write-Skip([string]$msg) { Write-Host "    --  $msg" -ForegroundColor DarkGray }
function Write-Info([string]$msg) { Write-Host "    >>  $msg" }
function Write-Warn([string]$msg) { Write-Host "  WARN  $msg" -ForegroundColor Yellow }

function Add-ToUserPath([string]$dir) {
    if (-not (Test-Path $dir)) { return }
    $current = [System.Environment]::GetEnvironmentVariable("PATH", "User")
    if ($current -notlike "*$dir*") {
        [System.Environment]::SetEnvironmentVariable("PATH", "$dir;$current", "User")
        Write-Info "Added to user PATH: $dir"
    }
    if ($env:PATH -notlike "*$dir*") {
        $env:PATH = "$dir;$env:PATH"
    }
}

function Test-Command([string]$name) {
    return [bool](Get-Command $name -ErrorAction SilentlyContinue)
}

# ConvertFrom-Json -AsHashtable requires PS 7+. This helper recursively converts
# the PSCustomObject tree that PS 5.1's ConvertFrom-Json returns into ordered
# dictionaries (key order of the user's file is kept) so the rest of the
# settings-merge code can use .Contains() / [key]
# on all PS versions.
function ConvertTo-Hashtable {
    param([Parameter(ValueFromPipeline)][AllowNull()]$InputObject)
    if ($null -eq $InputObject)                              { return $null }
    if ($InputObject -is [System.Collections.IEnumerable] -and
        $InputObject -isnot [string]) {
        # Wrap in @() to force PS to keep it as an array even when it has 1 element.
        # Without this, ConvertTo-Json collapses a single-element array to a plain
        # object, which breaks Claude Code's Zod validation on hook arrays.
        $items = @($InputObject | ForEach-Object { ConvertTo-Hashtable $_ })
        return ,$items   # the leading comma forces array output from the pipeline
    }
    # Exact type check: "-is [PSCustomObject]" is also true for any PSObject-wrapped
    # string or number from the pipeline, which turned "--mcp" into {"Length":5}.
    if ($InputObject.GetType() -eq [System.Management.Automation.PSCustomObject]) {
        $ht = [ordered]@{}
        foreach ($prop in $InputObject.PSObject.Properties) {
            $ht[$prop.Name] = ConvertTo-Hashtable $prop.Value
        }
        return $ht
    }
    return $InputObject
}

# Read a JSON config as a hashtable: @{} if the file doesn't exist, $null if it
# can't be parsed. Callers must not write when they get $null -- writing @{}
# would replace the whole file (auth state, projects) with a stub.
# Node parses package.json strictly; PS 7's ConvertFrom-Json also accepts
# comments and trailing commas, so on PS 7 check with System.Text.Json too.
function Test-StrictJson([string]$Text) {
    if ($PSVersionTable.PSVersion.Major -lt 6) { return $true }
    try { ([System.Text.Json.JsonDocument]::Parse($Text)).Dispose(); return $true } catch { return $false }
}

function Read-JsonConfig([string]$Path) {
    if (-not (Test-Path $Path)) { return @{} }
    try {
        $cfg = Get-Content $Path -Raw | ConvertFrom-Json -ErrorAction Stop | ConvertTo-Hashtable
    } catch {
        Write-Warn "Could not parse $Path -- leaving it unchanged: $_"
        return $null
    }
    if ($cfg -is [System.Collections.IDictionary]) { return $cfg }
    Write-Warn "$Path is not a JSON object -- leaving it unchanged"
    return $null
}

function Write-JsonConfig([string]$Path, [System.Collections.IDictionary]$Config) {
    $dir = Split-Path $Path
    if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Force $dir | Out-Null }
    $json = $Config | ConvertTo-Json -Depth 20
    [System.IO.File]::WriteAllText($Path, $json, (New-Object System.Text.UTF8Encoding $false))
}

# Add or replace one MCP server in a JSON config. Returns $false if the config
# couldn't be read (it is then left untouched).
function Set-McpServer([string]$ConfigPath, [string]$Name, [System.Collections.IDictionary]$Server) {
    $cfg = Read-JsonConfig $ConfigPath
    if ($null -eq $cfg) { return $false }
    if (-not ($cfg['mcpServers'] -is [System.Collections.IDictionary])) { $cfg['mcpServers'] = @{} }   # missing or null
    $cfg['mcpServers'][$Name] = $Server
    Write-JsonConfig $ConfigPath $cfg
    return $true
}

function Add-DesktopMcpServer([string]$Name, [string]$Command, [string[]]$McpArgs) {
    if (Set-McpServer $DESKTOP_CONFIG $Name @{ command = $Command; args = [object[]]$McpArgs }) {
        Write-Ok "$Name registered in Claude Desktop config"
    } else {
        Write-Warn "$Name NOT registered -- fix $DESKTOP_CONFIG and re-run"
    }
}

# Write a user-scoped MCP server directly to ~/.claude.json.
# Bypasses `claude mcp add` which incorrectly intercepts flag-style args (e.g. --mcp)
# even after the -- separator.
function Add-UserMcpServer([string]$Name, [string]$Command, [string[]]$McpArgs) {
    $server = @{ command = $Command; args = [object[]]$McpArgs; type = 'stdio'; scope = 'user' }
    if (Set-McpServer $USER_CONFIG $Name $server) {
        Write-Ok "$Name registered in user MCP config (~/.claude.json)"
    } else {
        Write-Warn "$Name NOT registered -- fix $USER_CONFIG and re-run"
    }
}

# Copy a config file to <file>.pre-tokenstack-backup, once: the first backup is
# the state before this stack touched it, so later runs never overwrite it.
function Backup-Config([string]$Path) {
    if (-not (Test-Path $Path)) { Write-Skip "No $(Split-Path $Path -Leaf) yet -- nothing to back up"; return }
    $backup = "$Path.pre-tokenstack-backup"
    if (Test-Path $backup) {
        Write-Skip "Keeping existing backup $backup"
    } else {
        Copy-Item $Path $backup
        Write-Ok "Backed up to $backup"
    }
}

# True if a hooks.<Event> entry already runs a command like $Like. Tolerates
# entries without 'hooks' or 'command' (prompt hooks, hand-edited files).
function Test-HookPresent($Hooks, [string]$EventName, [string]$Like) {
    if (-not $Hooks.Contains($EventName)) { return $false }
    foreach ($matcher in @($Hooks[$EventName])) {
        if (-not ($matcher -is [System.Collections.IDictionary]) -or -not $matcher.Contains('hooks')) { continue }
        foreach ($h in @($matcher['hooks'])) {
            if (($h -is [System.Collections.IDictionary]) -and $h.Contains('command') -and "$($h['command'])" -like $Like) { return $true }
        }
    }
    return $false
}

# Append a command hook to hooks.<Event>, keeping whatever is there already.
function Add-CommandHook($Hooks, [string]$EventName, [string]$Command, [string]$Status) {
    $entry = [ordered]@{ hooks = [object[]]@([ordered]@{ type = 'command'; command = $Command; timeout = 5; statusMessage = $Status }) }
    # @() around the whole if: an if-expression unrolls a one-element array into
    # its element, and dictionary + array throws.
    $existing = @(if ($Hooks.Contains($EventName) -and $null -ne $Hooks[$EventName]) { $Hooks[$EventName] })
    $Hooks[$EventName] = [object[]]($existing + , $entry)
}

# Remove hooks.<Event> commands like $Like (matchers and events left empty go
# too; anything else is kept as it is). Returns how many were removed.
function Remove-CommandHooks($Hooks, [string]$EventName, [string]$Like) {
    if (-not $Hooks.Contains($EventName)) { return 0 }
    $removed = 0
    $kept = @()
    foreach ($matcher in @($Hooks[$EventName])) {
        if (-not ($matcher -is [System.Collections.IDictionary]) -or -not $matcher.Contains('hooks')) { $kept += , $matcher; continue }
        $inner = @()
        $hits = 0
        foreach ($h in @($matcher['hooks'])) {
            if (($h -is [System.Collections.IDictionary]) -and $h.Contains('command') -and "$($h['command'])" -like $Like) { $hits++ } else { $inner += , $h }
        }
        $removed += $hits
        if ($hits -eq 0) { $kept += , $matcher }
        elseif ($inner.Count -gt 0) { $matcher['hooks'] = [object[]]$inner; $kept += , $matcher }
    }
    if ($removed -gt 0) {
        if ($kept.Count -gt 0) { $Hooks[$EventName] = [object[]]$kept } else { $Hooks.Remove($EventName) }
    }
    return $removed
}

function Test-PluginEnabled([string]$Name) {
    $s = Read-JsonConfig (Join-Path $CLAUDE_DIR "settings.json")
    if ($null -eq $s -or -not ($s['enabledPlugins'] -is [System.Collections.IDictionary])) { return $false }
    return [bool]@($s['enabledPlugins'].Keys | Where-Object { $_ -like "$Name@*" -and $s['enabledPlugins'][$_] -eq $true }).Count
}

# Install Context-Mode as a Claude Code plugin (MCP server + hooks). $true on success.
function Install-CtxModePlugin {
    if (-not (Test-Command claude)) { Write-Warn "claude CLI not on PATH -- cannot install the plugin"; return $false }
    Write-Info "Installing Context-Mode plugin ($CTX_MODE_PLUGIN from $CTX_MODE_MARKETPLACE)..."
    # Non-zero if the marketplace is already added: harmless, the install decides.
    $null = Invoke-Native { claude plugin marketplace add $CTX_MODE_MARKETPLACE } -Quiet
    $code = Invoke-Native { claude plugin install $CTX_MODE_PLUGIN }
    if ($code -ne 0) {
        Write-Warn "Plugin install failed (exit code $code) -- falling back to the MCP server only"
        return $false
    }
    return $true
}

# The plugin already provides the context-mode MCP server; a user-scope copy
# from an older install would load its tools twice.
function Remove-DuplicateCtxMcp {
    $removed = @(Remove-McpServers $USER_CONFIG @("context-mode"))
    if ($removed.Count -gt 0) { Write-Ok "Removed duplicate user-scope context-mode MCP server" }
}

# Run a native command and return its exit code. Its output is shown, never
# returned (so it can't leak into a function's return value), and its stderr
# can't throw: PS 5.1 turns redirected native stderr into a terminating error
# when $ErrorActionPreference is Stop.
function Invoke-Native([scriptblock]$Command, [switch]$Quiet) {
    $eap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $global:LASTEXITCODE = 0
        & $Command 2>&1 | ForEach-Object { if (-not $Quiet) { Write-Host "    $_" } }
        return [int]$global:LASTEXITCODE
    } catch {
        Write-Warn "  $_"
        return 1
    } finally {
        $ErrorActionPreference = $eap
    }
}

# Runs a scriptblock, streams output naturally (no 2>&1 wrapping), checks exit
# code, and prints a structured FAILED / Error / Hint block on failure.
function Invoke-Tool {
    param(
        [string]$Label,
        [scriptblock]$ScriptBlock,
        [string]$ErrorHint = ""
    )
    Write-Info "Running: $Label"
    try {
        & $ScriptBlock
        if ($LASTEXITCODE -and $LASTEXITCODE -ne 0) {
            throw "Process exited with code $LASTEXITCODE"
        }
    } catch {
        Write-Host ""
        Write-Host "  FAILED: $Label" -ForegroundColor Red
        Write-Host "  Error : $_" -ForegroundColor Red
        if ($ErrorHint) {
            Write-Host "  Hint  : $ErrorHint" -ForegroundColor Yellow
        }
        Write-Host ""
        exit 1
    }
}

# Remove MCP servers from a JSON config: the top-level mcpServers (user scope,
# or Claude Desktop) and, in ~/.claude.json, every projects.<path>.mcpServers
# (local scope). Returns "name" / "name (project <path>)" for each removal.
function Remove-McpServers([string]$ConfigPath, [string[]]$Names) {
    if (-not (Test-Path $ConfigPath)) { return @() }
    $cfg = Read-JsonConfig $ConfigPath
    if ($null -eq $cfg) { return @() }
    $scopes = @(@{ Label = ""; Servers = $cfg['mcpServers'] })
    if ($cfg['projects'] -is [System.Collections.IDictionary]) {
        foreach ($proj in @($cfg['projects'].Keys)) {
            $entry = $cfg['projects'][$proj]
            if ($entry -is [System.Collections.IDictionary]) {
                $scopes += @{ Label = " (project $proj)"; Servers = $entry['mcpServers'] }
            }
        }
    }
    $removed = @()
    foreach ($scope in $scopes) {
        if (-not ($scope.Servers -is [System.Collections.IDictionary])) { continue }
        foreach ($n in $Names) {
            if ($scope.Servers.Contains($n)) {
                $scope.Servers.Remove($n)
                $removed += "$n$($scope.Label)"
            }
        }
    }
    if ($removed.Count -gt 0) { Write-JsonConfig $ConfigPath $cfg }
    return $removed
}

# Remove settings.json hook entries that still run a dropped tool (e.g. its
# binary was deleted, so its own uninstaller can't run). Returns the commands.
function Remove-DroppedHooks([string]$SettingsPath) {
    $s = Read-JsonConfig $SettingsPath
    if ($null -eq $s -or -not ($s['hooks'] -is [System.Collections.IDictionary])) { return @() }
    $removed = @()
    foreach ($ev in @($s['hooks'].Keys)) {
        $kept = @()
        foreach ($matcher in @($s['hooks'][$ev])) {
            if (-not ($matcher -is [System.Collections.IDictionary]) -or -not $matcher.Contains('hooks')) { $kept += ,$matcher; continue }
            $inner = @()
            foreach ($h in @($matcher['hooks'])) {
                if (($h -is [System.Collections.IDictionary]) -and $h.Contains('command') -and "$($h['command'])" -match $DROPPED_HOOK_PATTERN) {
                    $removed += "$($ev): $($h['command'])"
                } else {
                    $inner += ,$h
                }
            }
            if ($inner.Count -gt 0) { $matcher['hooks'] = [object[]]$inner; $kept += ,$matcher }
        }
        if ($kept.Count -gt 0) { $s['hooks'][$ev] = [object[]]$kept } else { $s['hooks'].Remove($ev) }
    }
    if ($removed.Count -gt 0) { Write-JsonConfig $SettingsPath $s }
    return $removed
}

# ============================================================================
# HEADER
# ============================================================================
$_modeLabel = if ($ClaudeDesktop) { "Claude Desktop Token Optimizer - Setup" } else { "Claude Code Token Optimizer - Setup" }
Write-Host ""
Write-Host "======================================================" -ForegroundColor Magenta
Write-Host "  $_modeLabel" -ForegroundColor Magenta
Write-Host "======================================================" -ForegroundColor Magenta
Write-Host "  Context-Mode    - shell/tool output sandboxing   (MCP + hooks, Node 22.5+)"
Write-Host "  SigMap          - code navigation, signatures    (MCP, prebuilt binary)"
Write-Host "  Caveman         - terse responses                (hooks)"
Write-Host "  ast-grep        - structural code search         (CLI, npm)"
Write-Host ""

# ============================================================================
# STEP 1 -- Git
# ============================================================================
Write-Step "Locating Git"
if (-not (Test-Command git)) {
    Write-Host ""
    Write-Host "  ERROR: git not found on PATH." -ForegroundColor Red
    Write-Host "  Install Git for Windows: https://git-scm.com/download/win" -ForegroundColor Yellow
    Write-Host "  Then open a new terminal and re-run this script." -ForegroundColor Yellow
    exit 1
}
Write-Ok "$(git --version)"
if ($GIT_BIN) {
    Add-ToUserPath $GIT_BIN
    Write-Ok "Git bash on PATH: $GIT_BIN"
} else {
    Write-Warn "Could not locate Git bin dir. Hook scripts that need bash may not fire."
}

# ============================================================================
# STEP 2 -- Node.js
# ============================================================================
Write-Step "Checking Node.js"
if (-not (Test-Command node)) {
    Write-Host ""
    Write-Host "  ERROR: node not found on PATH." -ForegroundColor Red
    Write-Host "  Install Node.js >= 18: https://nodejs.org" -ForegroundColor Yellow
    Write-Host "  Then open a new terminal and re-run this script." -ForegroundColor Yellow
    exit 1
}
$nodeVer = (node --version).TrimStart("v").Split(".")[0] -as [int]
if ($nodeVer -lt 18) {
    Write-Host "  ERROR: Node.js $(node --version) is too old -- Caveman requires >= 18." -ForegroundColor Red
    Write-Host "  Download a newer version from https://nodejs.org" -ForegroundColor Yellow
    exit 1
}
Write-Ok "Node.js $(node --version)"
$nodePath = (Get-Command node).Source

# ============================================================================
# STEP 3 -- PowerShell execution policy
# ============================================================================
Write-Step "Setting PowerShell execution policy"
try {
    $policy = Get-ExecutionPolicy -Scope CurrentUser
    if ($policy -in @("Restricted", "AllSigned")) {
        try {
            Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned -Force
            Write-Ok "ExecutionPolicy set to RemoteSigned"
        } catch {
            Write-Warn "Could not set ExecutionPolicy (Group Policy may restrict this): $_"
            Write-Warn "Scripts may need -ExecutionPolicy Bypass flag when run manually."
        }
    } else {
        Write-Skip "Already '$policy' -- no change needed"
    }
} catch {
    Write-Warn "Get-ExecutionPolicy unavailable (security module blocked by Group Policy) -- skipping."
}

# ============================================================================
# STEP 4 -- Backup settings.json and ~/.claude.json (first run only)
# ============================================================================
Write-Step "Backing up config"
if ($ClaudeDesktop) {
    Backup-Config $DESKTOP_CONFIG
} else {
    Backup-Config (Join-Path $CLAUDE_DIR "settings.json")
    Backup-Config $USER_CONFIG
}

# ============================================================================
# STEP 5 -- Unwire tools dropped from the stack
# ============================================================================
Write-Step "Unwiring tools dropped from the stack (RTK, tokf, LeanCTX, codebase-memory, Repomix MCP)"
if ($ClaudeDesktop) {
    Write-Skip "No hooks in Claude Desktop -- only MCP entries are checked"
} else {
    foreach ($entry in $DROPPED_HOOK_UNINSTALLS.GetEnumerator()) {
        $tool = $entry.Key
        if (-not (Test-Command $tool)) { Write-Skip "$tool not installed"; continue }
        $toolArgs = $entry.Value
        Write-Info "Removing $tool hooks: $tool $($toolArgs -join ' ')"
        try {
            # Empty stdin: an uninstaller that asks for confirmation gets EOF
            # instead of waiting forever for an answer.
            $null | & $tool @toolArgs
            if ($LASTEXITCODE -and $LASTEXITCODE -ne 0) { throw "exit code $LASTEXITCODE" }
            Write-Ok "$tool uninstaller ran (binary left in place)"
        } catch {
            Write-Warn "$tool uninstall failed: $_ -- remove its hooks from settings.json by hand"
        }
    }
}
if (-not $ClaudeDesktop) {
    # Hooks left behind when a tool's binary is gone, or its uninstaller missed them.
    $leftHooks = @(Remove-DroppedHooks (Join-Path $CLAUDE_DIR "settings.json"))
    if ($leftHooks.Count -gt 0) {
        Write-Ok "Removed $($leftHooks.Count) leftover hook(s) from settings.json"
        $leftHooks | ForEach-Object { Write-Info "  $_" }
    }
}
$mcpConfig = if ($ClaudeDesktop) { $DESKTOP_CONFIG } else { $USER_CONFIG }
$removedMcp = @(Remove-McpServers $mcpConfig $DROPPED_MCP_SERVERS)
if ($removedMcp.Count -gt 0) {
    Write-Ok "Removed MCP servers: $($removedMcp -join ', ')"
} else {
    Write-Skip "No dropped MCP servers registered"
}
# ============================================================================
# STEP 6 -- Clone / update repos
# ============================================================================
Write-Step "Cloning repositories"
if ($SkipClone) {
    Write-Skip "-SkipClone set -- assuming repos are already present"
} else {
    foreach ($entry in $REPOS.GetEnumerator()) {
        $name   = $entry.Key
        $url    = $entry.Value
        $target = Join-Path $SCRIPT_DIR $name
        if (Test-Path (Join-Path $target ".git")) {
            Write-Info "$name already cloned -- pulling latest..."
            Invoke-Tool "git pull ($name)" {
                Push-Location $target
                try { git pull --ff-only }
                finally { Pop-Location }
            } -ErrorHint "Run 'git pull' manually in $target, or delete the folder and re-run."
        } else {
            Write-Info "Cloning $name ..."
            Invoke-Tool "git clone ($name)" {
                git clone $url $target
            } -ErrorHint "Check your internet connection and that $url is accessible."
        }
        Write-Ok "$name ready"
    }
}

$missing = @(@($CAVEMAN_DIR) | Where-Object { -not (Test-Path $_) })
if ($missing.Count -gt 0) {
    Write-Host ""
    Write-Host "  ERROR: Expected repo directories not found:" -ForegroundColor Red
    $missing | ForEach-Object { Write-Host "    $_" -ForegroundColor Red }
    Write-Host "  Re-run without -SkipClone, or clone the repos manually." -ForegroundColor Yellow
    exit 1
}

# ============================================================================
# STEP 7 -- Install Caveman
# ============================================================================
Write-Step "Installing Caveman"

if ($ClaudeDesktop) {
    Write-Skip "Caveman hooks skipped -- Claude Desktop has no hook system"
    Write-Info "Activate Caveman by saying 'caveman mode' in Claude Desktop chat."
} else {

$cavemanOk = $false

# --- Primary path: Node.js installer ---
# installer/install.js (bin/install.js in older checkouts). No --with-hooks: by
# default it wires standalone settings.json hooks only if the plugin install
# fails, because the plugin brings the same hooks and both would fire.
$cavemanScript = @("installer\install.js", "bin\install.js") |
    Where-Object { Test-Path (Join-Path $CAVEMAN_DIR $_) } | Select-Object -First 1
$nodeResult = -1
if ($cavemanScript) {
    Write-Info "Trying node $cavemanScript --only claude (caveman)..."
    Push-Location $CAVEMAN_DIR
    try { $nodeResult = Invoke-Native { node $cavemanScript --only claude } } finally { Pop-Location }
} else {
    Write-Warn "No Caveman installer found in $CAVEMAN_DIR"
}

if ($nodeResult -eq 0) {
    $cavemanOk = $true
    Write-Ok "Caveman installed (node installer)"
} else {
    # --- Fallback: PowerShell-native install ---
    Write-Warn "node installer failed (exit $nodeResult) -- likely corporate Job Object restriction blocking Node.js subprocess spawning."
    Write-Info "Falling back to PowerShell-native Caveman install..."

    $fallbackOk = $true
    $hooksDir  = Join-Path $CLAUDE_DIR "hooks"
    $srcHooks  = Join-Path $CAVEMAN_DIR "src\hooks"
    $settingsFile = Join-Path $CLAUDE_DIR "settings.json"
    $nodeCmd   = Get-Command node -ErrorAction SilentlyContinue
    $nodePath  = if ($nodeCmd) { $nodeCmd.Source } else { $null }

    # 1. Register the Claude Code plugin first: it brings the hooks itself. An
    #    installed but turned-off plugin runs nothing, so what counts is whether
    #    it is enabled.
    Write-Info "  Registering Caveman plugin in Claude Code..."
    $null = Invoke-Native { claude plugin marketplace add JuliusBrussee/caveman } -Quiet
    $code = Invoke-Native { claude plugin install caveman@caveman }
    # Whether the plugin is enabled decides, not the exit code: a re-run whose
    # install fails (network, marketplace) must not wire hooks next to an
    # already-enabled plugin.
    $pluginOk = Test-PluginEnabled 'caveman'
    if ($pluginOk -and $code -ne 0) {
        Write-Warn "    plugin install exited $code, but the caveman plugin is enabled -- it runs the hooks"
    } elseif ($pluginOk) {
        Write-Info "    plugin registered and enabled -- it runs the hooks"
    } elseif ($code -eq 0) {
        Write-Warn "    plugin installed but not enabled -- wiring standalone hooks instead"
    } else {
        Write-Warn "    plugin registration failed (exit code $code) -- wiring standalone hooks instead"
    }

    # 2. Copy hook files. With the plugin only the statusline script is ours;
    #    without it, every hook script and helper (the set changes upstream),
    #    but not upstream's install/uninstall scripts, docs or checksums.
    Write-Info "  Creating hooks directory: $hooksDir"
    New-Item -ItemType Directory -Force $hooksDir | Out-Null
    # The standalone hooks are CommonJS. Under someone else's hooks\package.json
    # with {"type":"module"} Node loads them as ESM and every one throws, so
    # wire none (upstream refuses this case too).
    $standaloneBlocked = $false
    $hooksPkg = Join-Path $hooksDir "package.json"
    if (-not $pluginOk -and (Test-Path $hooksPkg)) {
        # Node refuses an unparseable package.json too, so that blocks as well.
        $pkg = Read-JsonConfig $hooksPkg
        $isObject = ($pkg -is [System.Collections.IDictionary]) -and (Test-StrictJson (Get-Content $hooksPkg -Raw))
        $isModule = $isObject -and $pkg.Contains('type') -and "$($pkg['type'])" -eq 'module'
        if (-not $isObject -or $isModule) {
            $why = if ($isModule) { "sets `"type`": `"module`"" } else { "is not a valid JSON object" }
            Write-Warn "    $hooksPkg $why -- Caveman's CommonJS hooks would fail there, so they are NOT wired. Install the caveman plugin (claude plugin install caveman@caveman), or move that package.json and your ES-module hooks into a subfolder, then re-run."
            $standaloneBlocked = $true
            $fallbackOk = $false
        }
    }
    $hookFiles = @(if ($pluginOk -or $standaloneBlocked) { "caveman-statusline.ps1" } else {
        Get-ChildItem $srcHooks -File -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -notmatch '^(install|uninstall)\.|^README|^checksums' } | ForEach-Object Name
    })
    if (-not $pluginOk -and -not $standaloneBlocked -and $hookFiles -notcontains "caveman-activate.js") {
        Write-Warn "    caveman-activate.js not found in $srcHooks"
        $fallbackOk = $false
    }
    Write-Info "  Copying hook files..."
    foreach ($f in $hookFiles) {
        $src  = Join-Path $srcHooks $f
        $dest = Join-Path $hooksDir $f
        if (-not (Test-Path $src)) { Write-Warn "    missing source: $src -- skipping"; continue }
        # hooks\package.json sets the module system for EVERY .js hook in that
        # directory: never replace someone else's (e.g. {"type":"module"}).
        if ($f -eq "package.json" -and (Test-Path $dest) -and
            (((Get-Content $dest -Raw) -replace '\s', '') -ne ((Get-Content $src -Raw) -replace '\s', ''))) {
            Write-Warn "    kept the existing $dest (not Caveman's); Caveman's hooks need {`"type`":`"commonjs`"} -- check them if they fail"
            continue
        }
        Copy-Item $src $dest -Force
        Write-Info "    copied: $f"
    }

    # 3. settings.json: standalone hooks only without the plugin (both would fire), plus the statusline
    Write-Info "  Updating $settingsFile..."
    $settings = Read-JsonConfig $settingsFile
    $settingsReadable = $null -ne $settings
    $hadHooks = $settingsReadable -and $settings.Contains('hooks')
    if (-not $settingsReadable) {
        # Never replace an unreadable settings.json: it holds the user's permissions, env, plugins.
        Write-Warn "  settings.json can't be parsed -- hooks NOT wired. Fix the file and re-run."
        $settings = [ordered]@{}
        $fallbackOk = $false
    }
    if (-not $settings.Contains('hooks') -or $null -eq $settings['hooks']) { $settings['hooks'] = [ordered]@{} }
    if (-not ($settings['hooks'] -is [System.Collections.IDictionary])) {
        Write-Warn "  settings.json 'hooks' is not an object -- hooks NOT wired. Fix the file and re-run."
        $settingsReadable = $false
        $fallbackOk = $false
        $settings['hooks'] = [ordered]@{}
    }

    # The events upstream's plugin wires. Standalone copies go once the plugin
    # runs them; without the plugin they are wired here.
    $cavemanHooks = @(
        @{ Event = 'SessionStart';     Script = 'caveman-activate.js';     Arg = '';           Like = '*caveman-activate*';     Status = 'Loading caveman mode...' },
        @{ Event = 'SubagentStart';    Script = 'caveman-activate.js';     Arg = ' --subagent'; Like = '*caveman-activate*';     Status = 'Loading caveman mode for subagent...' },
        @{ Event = 'UserPromptSubmit'; Script = 'caveman-mode-tracker.js'; Arg = '';           Like = '*caveman-mode-tracker*'; Status = 'Tracking caveman mode...' },
        @{ Event = 'SessionEnd';       Script = 'caveman-stats.js';        Arg = ' --record';  Like = '*caveman-stats*';        Status = 'Recording caveman stats...' }
    )
    $nodeExe = if ($nodePath) { "`"$nodePath`"" } else { "node" }
    if ($pluginOk -or $standaloneBlocked) {
        # With the plugin they would fire twice; under an ESM package.json they throw.
        $dupes = 0
        foreach ($ch in $cavemanHooks) { $dupes += Remove-CommandHooks $settings['hooks'] $ch.Event $ch.Like }
        if ($dupes -gt 0) {
            $reason = if ($pluginOk) { "the plugin runs them now" } else { "they cannot run under that package.json" }
            Write-Info "    removed $dupes standalone caveman hook(s): $reason"
        }
    } elseif (-not $standaloneBlocked) {
        foreach ($ch in $cavemanHooks) {
            if (Test-HookPresent $settings['hooks'] $ch.Event $ch.Like) { Write-Info "    $($ch.Event) hook already present -- skipped"; continue }
            $hookPath = Join-Path $hooksDir $ch.Script
            Add-CommandHook $settings['hooks'] $ch.Event "$nodeExe `"$hookPath`"$($ch.Arg)" $ch.Status
            Write-Info "    added $($ch.Event) hook"
        }
    }

    # StatusLine
    $psExe = if (Test-Command pwsh) { 'pwsh' } else { 'powershell' }
    $slPath = Join-Path $hooksDir 'caveman-statusline.ps1'
    $slCmd = "$psExe -NoProfile -ExecutionPolicy Bypass -File `"$slPath`""
    if (-not (Test-Path $slPath)) {
        Write-Warn "    caveman-statusline.ps1 not in $hooksDir -- statusLine not set"
    } elseif (-not $settings.Contains('statusLine')) {
        $settings['statusLine'] = [ordered]@{ type = 'command'; command = $slCmd }
        Write-Info "    statusLine badge configured"
    } else {
        Write-Info "    existing statusLine detected -- skipped (add caveman badge manually if needed)"
    }

    # Write settings.json (without an empty "hooks" object we only added for the checks above)
    if (-not $hadHooks -and $settings['hooks'].Count -eq 0) { $settings.Remove('hooks') }
    try {
        if ($settingsReadable) {
            Write-JsonConfig $settingsFile $settings
            Write-Info "    settings.json updated"
        }
    } catch {
        Write-Warn "    failed to write settings.json: $_"
        $fallbackOk = $false
    }

    if ($fallbackOk) {
        $cavemanOk = $true
        Write-Ok "Caveman installed (PowerShell fallback)"
    } elseif (-not $settingsReadable -or $standaloneBlocked) {
        Write-Warn "Caveman hooks NOT wired (see the warning above) -- continuing with the other tools; re-run after fixing it"
    } else {
        Write-Host ""
        Write-Host "  FAILED: Caveman install failed (both node and PowerShell paths)." -ForegroundColor Red
        Write-Host "  Fix the issues above and re-run with -SkipClone." -ForegroundColor Yellow
        Write-Host ""
        exit 1
    }
}
} # end Claude Code-only Caveman install


# ============================================================================
# STEP 8 -- Install SigMap (prebuilt binary, no MSVC needed)
# ============================================================================
Write-Step "Installing SigMap (smart file selection, 97% reduction)"
$sigmapDir = Join-Path $env:USERPROFILE ".local\bin"
$sigmapBin = Join-Path $sigmapDir "sigmap.exe"
if (-not (Test-Path $sigmapBin)) {
    New-Item -ItemType Directory -Force $sigmapDir | Out-Null
    Write-Info "Downloading sigmap Windows binary..."
    try {
        Invoke-WebRequest "https://github.com/manojmallick/sigmap/releases/latest/download/sigmap-win32-x64.exe" `
            -OutFile $sigmapBin -UseBasicParsing
        Write-Ok "SigMap binary downloaded to $sigmapBin"
    } catch {
        Write-Warn "SigMap binary download failed: $_"
        Write-Warn "Falling back to npx sigmap (requires Node.js on each run)"
        # A partial download would count as installed on the next run.
        Remove-Item $sigmapBin -Force -ErrorAction SilentlyContinue
        $sigmapBin = $null
    }
} else {
    Write-Skip "sigmap.exe already present at $sigmapBin"
}

if ($sigmapBin -and (Test-Path $sigmapBin)) {
    Add-ToUserPath $sigmapDir
    $sigmapBinFwd = $sigmapBin -replace '\\', '/'
    if ($ClaudeDesktop) {
        Write-Info "Registering SigMap MCP in Claude Desktop config..."
        Add-DesktopMcpServer "sigmap" $sigmapBinFwd @("--mcp")
    } else {
        Write-Info "Registering SigMap MCP server..."
        try { claude mcp remove sigmap 2>&1 | Out-Null } catch {}
        Add-UserMcpServer "sigmap" $sigmapBinFwd @("--mcp")
    }
    Write-Ok "SigMap installed"
} else {
    # npx is npx.cmd on Windows, which only cmd.exe can start; written straight
    # into the config because `claude mcp add` mis-parses --mcp.
    $npxArgs = @("/c", "npx", "-y", "sigmap", "--mcp")
    Write-Info "Registering SigMap MCP server via npx fallback..."
    if ($ClaudeDesktop) {
        Add-DesktopMcpServer "sigmap" "cmd" $npxArgs
    } else {
        try { claude mcp remove sigmap 2>&1 | Out-Null } catch {}
        Add-UserMcpServer "sigmap" "cmd" $npxArgs
    }
}

# ============================================================================
# STEP 9 -- Install Context-Mode (Claude Code plugin: MCP + hooks; Desktop: MCP only; Node 22.5+)
# ============================================================================
Write-Step "Installing Context-Mode (tool output sandboxing, 98% reduction)"
$ctxNodeVer = (node --version).TrimStart("v")
$ctxMajor   = ($ctxNodeVer.Split("."))[0] -as [int]
$ctxMinor   = ($ctxNodeVer.Split("."))[1] -as [int]
$ctxNodeOk  = ($ctxMajor -gt 22) -or ($ctxMajor -eq 22 -and $ctxMinor -ge 5)

if (-not $ctxNodeOk) {
    Write-Warn "Context-Mode requires Node.js 22.5+ (current: v$ctxNodeVer) -- skipping."
    Write-Warn "Upgrade Node.js to 22.5 LTS or later, then re-run with -SkipClone."
} elseif (-not $ClaudeDesktop -and (Test-PluginEnabled "context-mode")) {
    # The plugin brings the MCP server AND the hooks that sandbox shell output.
    Write-Skip "Context-Mode plugin already enabled (MCP + hooks)"
    Remove-DuplicateCtxMcp
} elseif (-not $ClaudeDesktop -and (Install-CtxModePlugin)) {
    Write-Ok "Context-Mode installed as a Claude Code plugin (MCP + hooks)"
    Remove-DuplicateCtxMcp
} else {
    # Claude Desktop, or the plugin install failed: MCP server only, no hooks.
    Invoke-Tool "npm install -g context-mode" {
        npm install -g context-mode
    } -ErrorHint "npm install failed. Check network or try: npm install -g context-mode --force"

    # Use node + start.mjs so claude can spawn it directly without the .ps1 shim
    Write-Info "Registering Context-Mode MCP server..."
    $ctxStartMjs = Join-Path (npm prefix -g).Trim() "node_modules\context-mode\start.mjs"
    if ($ClaudeDesktop) {
        Add-DesktopMcpServer "context-mode" $nodePath @($ctxStartMjs)
    } else {
        Add-UserMcpServer "context-mode" $nodePath @($ctxStartMjs)
        Write-Warn "Context-Mode runs as an MCP server only: without the plugin's hooks, shell"
        Write-Warn "output is not sandboxed automatically. Install the plugin later with:"
        Write-Warn "  claude plugin marketplace add $CTX_MODE_MARKETPLACE; claude plugin install $CTX_MODE_PLUGIN"
    }
    Write-Ok "Context-Mode installed"
}

# ============================================================================
# STEP 10 -- Install ast-grep (prebuilt binary from npm, no compiler needed)
# ============================================================================
Write-Step "Installing ast-grep (structural code search CLI)"
if (Test-Command ast-grep) {
    Write-Skip "Already installed: $(ast-grep --version)"
} else {
    Invoke-Tool "npm install -g @ast-grep/cli" {
        npm install -g @ast-grep/cli
    } -ErrorHint "npm install failed. Check network / npm registry access: npm --version"
    Write-Ok "ast-grep installed -- commands: sg, ast-grep  (e.g. sg run --pattern 'foo($A)' ./src)"
}

# ============================================================================
# VERIFICATION
# ============================================================================
Write-Host ""
Write-Host "======================================================" -ForegroundColor Magenta
Write-Host "  Verification" -ForegroundColor Magenta
Write-Host "======================================================" -ForegroundColor Magenta

# npm global bin holds the ast-grep shims
$NPM_BIN = (npm prefix -g 2>$null).Trim()
if ($NPM_BIN -and (Test-Path $NPM_BIN)) { $env:PATH = "$NPM_BIN;$env:PATH" }

$checks = [ordered]@{
    "Caveman" = {
        if ($ClaudeDesktop) {
            "available -- say 'caveman mode' in Claude Desktop chat to activate"
        } else {
            $flag = Join-Path $CLAUDE_DIR ".caveman-active"
            if (Test-Path $flag) {
                "installed, mode: $(Get-Content $flag)"
            } else {
                "installed (mode activates on next Claude Code launch)"
            }
        }
    }
    "SigMap" = {
        $bin = Join-Path $env:USERPROFILE ".local\bin\sigmap.exe"
        if (Test-Path $bin) { "binary present at $bin" } else { $null }
    }
    "CtxMode" = {
        # Plugin installs have no global npm package; check the plugin first.
        if (-not $ClaudeDesktop -and (Test-PluginEnabled "context-mode")) { return "enabled as Claude Code plugin" }
        $mjs = Join-Path (npm prefix -g).Trim() "node_modules\context-mode\start.mjs"
        if (Test-Path $mjs) { "MCP entry point present at $mjs" } else { $null }
    }
    "AstGrep" = {
        $v = ast-grep --version 2>$null
        if ($LASTEXITCODE -eq 0) { $v } else { $null }
    }
}

$allOk = $true
foreach ($entry in $checks.GetEnumerator()) {
    $result = try { & $entry.Value } catch { $null }
    if ($result) {
        Write-Host ("  {0,-12} {1}" -f "$($entry.Key):", $result) -ForegroundColor Green
    } elseif ($entry.Key -eq "CtxMode" -and -not $ctxNodeOk) {
        Write-Host ("  {0,-12} {1}" -f "$($entry.Key):", "SKIPPED -- needs Node.js 22.5+") -ForegroundColor Yellow
    } else {
        $allOk = $false
        Write-Host ("  {0,-12} {1}" -f "$($entry.Key):", "NOT FOUND -- check errors above") -ForegroundColor Red
    }
}

Write-Host ""
if ($allOk) {
    Write-Host "  All tools installed successfully." -ForegroundColor Green
    if ($ClaudeDesktop) {
        Write-Host "  Restart Claude Desktop to load the new MCP servers." -ForegroundColor Green
        Write-Host "  Caveman: say 'caveman mode' in Claude Desktop chat." -ForegroundColor Green
    } else {
        Write-Host "  Restart Claude Code to activate all hooks." -ForegroundColor Green
    }
} else {
    Write-Host "  One or more tools failed. Review the errors above." -ForegroundColor Red
    Write-Host "  Fix the issue and re-run -- completed steps will be skipped." -ForegroundColor Yellow
}
Write-Host ""
