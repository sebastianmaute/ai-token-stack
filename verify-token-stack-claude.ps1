#Requires -Version 5.1
<#
.SYNOPSIS
    Verifies the Claude Code token-optimization stack after restart.

.DESCRIPTION
    Run this script inside a Claude Code session after restarting Claude Code.

    HOW TO RUN:
      Open a terminal in Claude Code and run:
        .\verify-token-stack-claude.ps1

    WHAT TO EXPECT:
      Caveman         -- PASS
      SigMap          -- PASS
      Context-Mode    -- PASS  (FAIL if Node.js is older than 22.5)
      ast-grep        -- PASS

    CLAUDE DESKTOP MODE (-ClaudeDesktop):
      Hook-based checks (Caveman flag, settings.json hooks) are skipped.
      MCP checks look in %APPDATA%\Claude\claude_desktop_config.json.
#>

param(
    [switch]$ClaudeDesktop
)

$CLAUDE_DIR      = Join-Path $env:USERPROFILE ".claude"
$DESKTOP_CONFIG  = Join-Path $env:APPDATA "Claude\claude_desktop_config.json"
$USER_CONFIG     = Join-Path $env:USERPROFILE ".claude.json"
$MCP_CONFIG      = if ($ClaudeDesktop) { $DESKTOP_CONFIG } else { $USER_CONFIG }
$ErrorActionPreference = "Stop"

$SIGMAP_BIN  = Join-Path $env:USERPROFILE ".local\bin\sigmap.exe"
$LOCAL_BIN   = Join-Path $env:USERPROFILE ".local\bin"
if (Test-Path $LOCAL_BIN) { $env:PATH = "$LOCAL_BIN;$env:PATH" }
# Add npm global bin so context-mode / ast-grep shims are findable
$NPM_BIN = (npm prefix -g 2>$null).Trim()
if ($NPM_BIN -and (Test-Path $NPM_BIN)) { $env:PATH = "$NPM_BIN;$env:PATH" }

$script:pass  = 0
$script:fail  = 0
$script:skip  = 0

function Show-Result([string]$tool, [string]$status, [string]$detail, [string]$fix = "") {
    $color = switch ($status) {
        "PASS" { $script:pass++; "Green"  }
        "SKIP" { $script:skip++; "Yellow" }
        "FAIL" { $script:fail++; "Red"    }
    }
    Write-Host ("  {0,-8} {1,-6} {2}" -f "$tool", "[$status]", $detail) -ForegroundColor $color
    if ($fix) {
        Write-Host ("  {0,-8}        {1}" -f "", $fix) -ForegroundColor DarkGray
    }
}

# Names of the MCP servers registered in a JSON config, or @() if unreadable.
function Get-McpServerNames([string]$ConfigPath) {
    if (-not (Test-Path $ConfigPath)) { return @() }
    try { $cfg = Get-Content $ConfigPath -Raw | ConvertFrom-Json } catch { return @() }
    if (-not ($cfg.PSObject.Properties.Name -contains 'mcpServers')) { return @() }
    if ($null -eq $cfg.mcpServers) { return @() }
    return @($cfg.mcpServers.PSObject.Properties.Name)
}

# True if MCP server $Name is registered to start through npx (installer fallback).
function Test-McpServerViaNpx([string]$ConfigPath, [string]$Name) {
    if (-not (Test-Path $ConfigPath)) { return $false }
    try { $cfg = Get-Content $ConfigPath -Raw | ConvertFrom-Json } catch { return $false }
    $obj = [System.Management.Automation.PSCustomObject]
    if ($null -eq $cfg -or $cfg.GetType() -ne $obj) { return $false }
    if (-not ($cfg.PSObject.Properties.Name -contains 'mcpServers')) { return $false }
    $servers = $cfg.mcpServers
    if ($null -eq $servers -or $servers.GetType() -ne $obj) { return $false }
    $server = $servers.PSObject.Properties[$Name]
    if ($null -eq $server -or $null -eq $server.Value -or $server.Value.GetType() -ne $obj) { return $false }
    # Exactly the form the installer writes: cmd /c npx -y <name> --mcp. npx is npx.cmd
    # on Windows, which can't be spawned as a bare "npx" (Node refuses .cmd without a shell).
    $props = @($server.Value.PSObject.Properties.Name)
    if (-not ($props -contains 'command' -and $props -contains 'args')) { return $false }
    $expected = @('/c', 'npx', '-y', $Name, '--mcp')
    $actual = @($server.Value.args)
    if (-not ($server.Value.command -is [string] -and $server.Value.command -ceq 'cmd')) { return $false }
    if ($actual.Count -ne $expected.Count) { return $false }
    for ($i = 0; $i -lt $expected.Count; $i++) {
        if (-not ($actual[$i] -is [string] -and $actual[$i] -ceq $expected[$i])) { return $false }
    }
    return $true
}

# True if settings.json enables a plugin named <Name>@<marketplace>.
function Test-PluginEnabled([string]$Name) {
    $path = Join-Path $CLAUDE_DIR "settings.json"
    if (-not (Test-Path $path)) { return $false }
    try { $s = Get-Content $path -Raw | ConvertFrom-Json } catch { return $false }
    if (-not ($s.PSObject.Properties.Name -contains 'enabledPlugins')) { return $false }
    return [bool]@($s.enabledPlugins.PSObject.Properties | Where-Object { $_.Name -like "$Name@*" -and $_.Value -eq $true }).Count
}

# 22 is the oldest Node.js LTS line still supported; Context-Mode needs 22.5.
# Installer and verifier define the same minimum (tests-installer checks they match).
$MIN_NODE = [version]'22.5'

# "v22.5.0" -> [version]22.5; $null if the text isn't a Node version.
function Get-NodeVersion([string]$Text) {
    if ("$Text".Trim() -match '^v?(\d+)\.(\d+)') { return [version]"$($Matches[1]).$($Matches[2])" }
    return $null
}

# Node parses package.json strictly; PS 7's ConvertFrom-Json also accepts
# comments and trailing commas, so on PS 7 check with System.Text.Json too.
function Test-StrictJson([string]$Text) {
    if ($PSVersionTable.PSVersion.Major -lt 6) { return $true }
    try { ([System.Text.Json.JsonDocument]::Parse($Text)).Dispose(); return $true } catch { return $false }
}

# Every hook command in settings.json as {Event, Command}; entries of any
# other shape are ignored.
function Get-HookCommands([string]$SettingsPath) {
    if (-not (Test-Path $SettingsPath)) { return @() }
    try { $s = Get-Content $SettingsPath -Raw | ConvertFrom-Json } catch { return @() }
    $isObject = { param($o) $null -ne $o -and $o.GetType() -eq [System.Management.Automation.PSCustomObject] }
    if (-not (& $isObject $s) -or -not ($s.PSObject.Properties.Name -contains 'hooks') -or -not (& $isObject $s.hooks)) { return @() }
    $found = @()
    foreach ($ev in $s.hooks.PSObject.Properties) {
        foreach ($matcher in @($ev.Value)) {
            if (-not (& $isObject $matcher) -or -not ($matcher.PSObject.Properties.Name -contains 'hooks')) { continue }
            foreach ($h in @($matcher.hooks)) {
                if ((& $isObject $h) -and ($h.PSObject.Properties.Name -contains 'command')) {
                    $found += [pscustomobject]@{ Event = $ev.Name; Command = "$($h.command)" }
                }
            }
        }
    }
    return $found
}

$_verifyLabel = if ($ClaudeDesktop) { "Token Stack Verification -- Claude Desktop" } else { "Token Stack Verification -- Claude Code" }
Write-Host ""
Write-Host "======================================================" -ForegroundColor Magenta
Write-Host "  $_verifyLabel" -ForegroundColor Magenta
Write-Host "======================================================" -ForegroundColor Magenta
Write-Host ""
$mcpNames = Get-McpServerNames $MCP_CONFIG

# ============================================================================
# CHECK 1 -- Caveman
# Claude Code: SessionStart hook + flag file
# Claude Desktop: no hooks; user activates manually with "caveman mode"
# ============================================================================
Write-Host "  Caveman" -ForegroundColor Cyan
if ($ClaudeDesktop) {
    Show-Result "  mode" "PASS" "available -- say 'caveman mode' in Claude Desktop chat to activate"
    Show-Result "  hooks" "SKIP" "no hook system in Claude Desktop"
} else {
    $flagFile = Join-Path $CLAUDE_DIR ".caveman-active"
    if (Test-Path $flagFile) {
        $mode = Get-Content $flagFile -Raw
        Show-Result "  flag" "PASS" "active, mode: $($mode.Trim())"
    } else {
        Show-Result "  flag" "FAIL" ".caveman-active not found" `
            "Restart Claude Code completely (quit and relaunch, not just a new tab)."
    }

    # Caveman hooks: from the plugin, or standalone in settings.json -- not both
    $settingsFile = Join-Path $CLAUDE_DIR "settings.json"
    $cavemanPlugin = Test-PluginEnabled "caveman"
    $content = if (Test-Path $settingsFile) { Get-Content $settingsFile -Raw } else { "" }
    # Hook commands only (a permission entry naming a caveman script doesn't count).
    # The four events are the ones the plugin wires and the installer mirrors.
    $hookCmds = @(Get-HookCommands $settingsFile)
    # Without the plugin the hooks are CommonJS scripts in ~/.claude/hooks; a
    # package.json there with "type": "module" (or invalid JSON) breaks them all,
    # and re-running the installer cannot change that.
    $cavemanBlocked = $null
    $cavemanBlockedFix = "Install the caveman plugin (claude plugin install caveman@caveman), or move ~/.claude/hooks/package.json and your ES-module hooks into a subfolder, then re-run install-token-stack-claude.ps1 -SkipClone."
    $hooksPkg = Join-Path $CLAUDE_DIR "hooks\package.json"
    if (-not $cavemanPlugin -and (Test-Path $hooksPkg)) {
        $pkgText = Get-Content $hooksPkg -Raw
        $pkg = $null
        try { $pkg = $pkgText | ConvertFrom-Json } catch { }
        if ($null -eq $pkg -or $pkg.GetType() -ne [System.Management.Automation.PSCustomObject] -or -not (Test-StrictJson $pkgText)) {
            $cavemanBlocked = "$hooksPkg is not a valid JSON object"
        } elseif (($pkg.PSObject.Properties.Name -contains 'type') -and "$($pkg.type)" -eq 'module') {
            $cavemanBlocked = "$hooksPkg sets `"type`": `"module`""
        }
    }
    $standalone = @($hookCmds | Where-Object { $_.Command -match 'caveman-(activate|mode-tracker|stats)' })
    $cavemanEvents = @(
        @{ Event = 'SessionStart';     Pattern = 'caveman-activate' },
        @{ Event = 'SubagentStart';    Pattern = 'caveman-activate' },
        @{ Event = 'UserPromptSubmit'; Pattern = 'caveman-mode-tracker' },
        @{ Event = 'SessionEnd';       Pattern = 'caveman-stats' }
    )
    if ($cavemanPlugin) {
        if ($standalone.Count -gt 0) {
            Show-Result "  hooks" "FAIL" "caveman plugin enabled AND $($standalone.Count) standalone caveman hook(s) in settings.json ($(@($standalone | ForEach-Object Event | Select-Object -Unique) -join ', ')) -- each fires twice" `
                "Re-run install-token-stack-claude.ps1 -SkipClone, or remove those entries from settings.json hooks."
        } else {
            Show-Result "  hooks" "PASS" "provided by the caveman plugin"
        }
    } elseif ($cavemanBlocked) {
        Show-Result "  hooks" "FAIL" "standalone hooks can't run: $cavemanBlocked" $cavemanBlockedFix
    } elseif (Test-Path $settingsFile) {
        $missing = @($cavemanEvents | Where-Object {
            $want = $_
            -not @($hookCmds | Where-Object { $_.Event -eq $want.Event -and $_.Command -match $want.Pattern }).Count
        } | ForEach-Object { "$($_.Event) ($($_.Pattern))" })
        if ($missing.Count -eq 0) {
            Show-Result "  hooks" "PASS" "standalone caveman hooks wired in settings.json (4 events)"
        } else {
            Show-Result "  hooks" "FAIL" "Missing hooks: $($missing -join ', ')" `
                "Re-run install-token-stack-claude.ps1 -SkipClone"
        }
    } else {
        Show-Result "  hooks" "FAIL" "settings.json not found at $settingsFile" `
            "Launch Claude Code at least once to create the config dir."
    }

    # Caveman hook files on disk. With the plugin, the plugin holds its own hook
    # scripts; only a statusLine pointing at caveman-statusline.ps1 needs a file
    # here (upstream sets none when its plugin installs, the fallback may).
    $hookFiles = @(
        if (-not $cavemanPlugin -and -not $cavemanBlocked) { "caveman-activate.js", "caveman-mode-tracker.js", "caveman-stats.js" }
        if ($content -match 'caveman-statusline') { "caveman-statusline.ps1" }
    )
    $missingFiles = @($hookFiles | Where-Object { -not (Test-Path (Join-Path $CLAUDE_DIR "hooks\$_")) })
    if ($cavemanBlocked -and $missingFiles.Count -eq 0) {
        Show-Result "  files" "SKIP" "standalone hook scripts not installed (see hooks above)"
    } elseif ($hookFiles.Count -eq 0) {
        Show-Result "  files" "SKIP" "none needed: the plugin holds the hook scripts and no caveman statusLine is set"
    } elseif ($missingFiles.Count -eq 0) {
        Show-Result "  files" "PASS" "All hook files present in ~/.claude/hooks/"
    } else {
        Show-Result "  files" "FAIL" "Missing: $($missingFiles -join ', ')" `
            "Re-run install-token-stack-claude.ps1 -SkipClone"
    }
}

Write-Host ""

# ============================================================================
# CHECK 2 -- SigMap
# ============================================================================
Write-Host "  SigMap" -ForegroundColor Cyan
if (Test-Path $SIGMAP_BIN) {
    Show-Result "  binary" "PASS" "sigmap.exe present at $SIGMAP_BIN"
} elseif (Get-Command sigmap -ErrorAction SilentlyContinue) {
    Show-Result "  binary" "PASS" "sigmap on PATH"
} elseif (Test-McpServerViaNpx $MCP_CONFIG "sigmap") {
    Show-Result "  binary" "PASS" "no sigmap.exe; registered to start via npx (needs Node.js and the npm registry)"
} else {
    Show-Result "  binary" "FAIL" "sigmap not found" `
        "Re-run: .\install-token-stack-claude.ps1 -SkipClone"
}

if ($mcpNames -contains "sigmap") {
    Show-Result "  MCP" "PASS" "sigmap registered"
} else {
    Show-Result "  MCP" "FAIL" "sigmap not registered in $MCP_CONFIG" `
        "Re-run: .\install-token-stack-claude.ps1 -SkipClone"
}

Write-Host ""

# ============================================================================
# CHECK 3 -- Context-Mode
# ============================================================================
Write-Host "  Context-Mode" -ForegroundColor Cyan
# Checked on every path: the plugin's MCP server and hooks need Node too.
$ctxNodeText = try { "$(node --version 2>$null)".Trim() } catch { "" }
$ctxNodeVer  = Get-NodeVersion $ctxNodeText
if ($null -eq $ctxNodeVer) {
    Show-Result "  node" "FAIL" "Node.js not found on PATH -- the stack needs $MIN_NODE+" `
        "Install a current Node.js LTS, then re-run: .\install-token-stack-claude.ps1 -SkipClone"
} elseif ($ctxNodeVer -lt $MIN_NODE) {
    Show-Result "  node" "FAIL" "Node.js $ctxNodeText is too old -- the stack needs $MIN_NODE+" `
        "Install a current Node.js LTS, then re-run: .\install-token-stack-claude.ps1 -SkipClone"
} else {
    Show-Result "  node" "PASS" "Node.js $ctxNodeText"
}

$ctxPlugin = (-not $ClaudeDesktop) -and (Test-PluginEnabled "context-mode")
if ($ctxPlugin) {
    Show-Result "  plugin" "PASS" "context-mode enabled as Claude Code plugin (MCP + hooks)"
    if ($mcpNames -contains "context-mode") {
        Show-Result "  MCP" "FAIL" "context-mode is ALSO a user-scope MCP server: its tools load twice" `
            "Run: claude mcp remove --scope user context-mode  (or re-run the installer)"
    }
} elseif ($mcpNames -contains "context-mode") {
    Show-Result "  MCP" "PASS" "context-mode registered as MCP server"
    if (-not $ClaudeDesktop) {
        Show-Result "  hooks" "FAIL" "MCP only: shell output is not sandboxed automatically" `
            "Install the plugin: claude plugin marketplace add mksglu/context-mode; claude plugin install context-mode@context-mode"
    }
} else {
    Show-Result "  MCP" "FAIL" "context-mode not installed (no plugin, no MCP server in $MCP_CONFIG)" `
        "Re-run: .\install-token-stack-claude.ps1 -SkipClone"
}

Write-Host ""

# ============================================================================
# CHECK 4 -- ast-grep (CLI from npm @ast-grep/cli)
# ============================================================================
Write-Host "  ast-grep" -ForegroundColor Cyan
$sgVer = $null
if (Get-Command ast-grep -ErrorAction SilentlyContinue) { $sgVer = ast-grep --version 2>$null }
if ($sgVer) {
    Show-Result "  binary" "PASS" $sgVer
} else {
    Show-Result "  binary" "FAIL" "ast-grep not found" `
        "Re-run: .\install-token-stack-claude.ps1 -SkipClone  (or: npm install -g @ast-grep/cli)"
}

Write-Host ""

# ============================================================================
# SUMMARY
# ============================================================================
Write-Host "======================================================" -ForegroundColor Magenta
Write-Host ("  Results: {0} passed  {1} skipped  {2} failed" -f $script:pass, $script:skip, $script:fail) -ForegroundColor Magenta
Write-Host "======================================================" -ForegroundColor Magenta
Write-Host ""

if ($script:fail -eq 0) {
    Write-Host "  Stack active. Skipped items above need nothing unless noted." -ForegroundColor Green
    Write-Host ""
    if ($ClaudeDesktop) {
        Write-Host "  Quick test in Claude Desktop:" -ForegroundColor White
        Write-Host "    caveman mode       -- say in chat, response should be terse" -ForegroundColor DarkGray
        Write-Host "    /mcp or tools menu -- sigmap and context-mode should be connected" -ForegroundColor DarkGray
    } else {
        Write-Host "  Quick test inside Claude Code:" -ForegroundColor White
        Write-Host "    /caveman           -- response should be terse, no pleasantries" -ForegroundColor DarkGray
        Write-Host "    /mcp               -- sigmap and context-mode should be connected" -ForegroundColor DarkGray
        Write-Host "    /context-mode:ctx-stats -- context saved this session" -ForegroundColor DarkGray
        Write-Host "    sg run --help      -- ast-grep structural search" -ForegroundColor DarkGray
    }
} else {
    Write-Host "  Some checks failed -- review FAIL lines above for fixes." -ForegroundColor Red
}

Write-Host ""
