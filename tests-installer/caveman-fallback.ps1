param([string]$Installer, [string]$Verifier, [string]$Work)
# Runs the installer's PowerShell-native Caveman fallback (the else branch
# after the node installer) against a fake Caveman checkout and a fake
# `claude`, in a temp profile. Nothing real is installed or edited.
Set-StrictMode -Version Latest; $ErrorActionPreference = "Stop"
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Installer, [ref]$null, [ref]$null)
foreach ($f in $ast.FindAll({ $args[0] -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $false)) {
    . ([scriptblock]::Create($f.Extent.Text))
}
$ifAst = $ast.FindAll({ $args[0] -is [System.Management.Automation.Language.IfStatementAst] -and
        $args[0].Clauses[0].Item1.Extent.Text -eq '$nodeResult -eq 0' }, $true)[0]
$fallback = [scriptblock]::Create($ifAst.ElseClause.Extent.Text.Trim().TrimStart('{').TrimEnd('}'))
function Write-Host { }

# fake Caveman checkout: hook scripts, helpers, and files that must not be copied
$CAVEMAN_DIR = Join-Path $Work "caveman"
$src = Join-Path $CAVEMAN_DIR "src\hooks"
New-Item -ItemType Directory -Force $src | Out-Null
foreach ($n in "caveman-activate.js", "caveman-mode-tracker.js", "caveman-stats.js", "cavecrew-model-overrides.js",
               "caveman-config.js", "caveman-statusline.ps1", "install.ps1", "uninstall.sh", "README.md", "checksums.sha256") {
    Set-Content (Join-Path $src $n) "x"
}
Set-Content (Join-Path $src "package.json") '{ "type": "commonjs" }'
# fake claude: exit code of `plugin install` comes from FAKE_PLUGIN_EXIT
$bin = Join-Path $Work "bin"; New-Item -ItemType Directory -Force $bin | Out-Null
@'
@echo off
if "%2"=="install" exit /b %FAKE_PLUGIN_EXIT%
exit /b 0
'@ | Set-Content (Join-Path $bin "claude.cmd") -Encoding ASCII
$env:PATH = "$bin;$env:PATH"
$r = [ordered]@{}

# Runs the fallback in the profile $Work\$Name (its .claude dir). A settings.json
# with enabledPlugins.caveman@caveman=true stands for "the plugin is enabled".
function Invoke-Fallback([string]$Name, [string]$PluginExit, [string]$SettingsJson, [string]$HooksPackageJson) {
    $CLAUDE_DIR = Join-Path $Work "$Name\.claude"
    New-Item -ItemType Directory -Force (Join-Path $CLAUDE_DIR "hooks") | Out-Null
    if ($HooksPackageJson) { Set-Content (Join-Path $CLAUDE_DIR "hooks\package.json") $HooksPackageJson }
    $settingsPath = Join-Path $CLAUDE_DIR "settings.json"
    Set-Content $settingsPath $SettingsJson
    $env:FAKE_PLUGIN_EXIT = $PluginExit
    $nodeResult = 1
    $cavemanOk = $false
    . $fallback   # runs in this function's scope, like the installer's top level
    return [pscustomobject]@{ Settings = (Get-Content $settingsPath -Raw | ConvertFrom-Json); Ok = $cavemanOk
                              Hooks = (Join-Path $CLAUDE_DIR "hooks") }
}
function Test-NoCavemanHooks($s) {
    -not ($s.PSObject.Properties.Name -contains 'hooks') -or (($s.hooks | ConvertTo-Json -Depth 10) -notmatch 'caveman-')
}
# The real verifier's Caveman "hooks" and "files" lines for a profile.
$shell = (Get-Process -Id $PID).Path
function Get-VerifierCaveman([string]$Name) {
    $saved = $env:USERPROFILE
    try {
        $env:USERPROFILE = Join-Path $Work $Name
        $out = @(& $shell -NoProfile -ExecutionPolicy Bypass -File $Verifier 2>&1 | ForEach-Object { "$_" })
    } finally { $env:USERPROFILE = $saved }
    $hooks = @($out | Where-Object { $_ -match '^\s+hooks\s+\[' })[0]
    $files = @($out | Where-Object { $_ -match '^\s+files\s+\[' })[0]
    return [pscustomobject]@{ Hooks = "$hooks"; Files = "$files" }
}

# plugin installed and enabled: every standalone caveman hook goes, the rest stays;
# only the statusline script is copied; the verifier passes
$old = '{"model":"x","enabledPlugins":{"caveman@caveman":true},"hooks":{' +
       '"SessionStart":[{"hooks":[{"type":"command","command":"node C:/h/caveman-activate.js"},{"type":"command","command":"keep.sh"}]}],' +
       '"SubagentStart":[{"hooks":[{"type":"command","command":"node C:/h/caveman-activate.js --subagent"}]}],' +
       '"SessionEnd":[{"hooks":[{"type":"command","command":"node C:/h/caveman-stats.js --record"}]}]}}'
$res = Invoke-Fallback "plugin" "0" $old
$s = $res.Settings
$r.plugin_ok_installed = $res.Ok
$r.plugin_ok_no_standalone = (Test-NoCavemanHooks $s) -and ($s.hooks.SessionStart[0].hooks[0].command -eq 'keep.sh') -and ($s.model -eq 'x')
$r.plugin_ok_statusline = $s.statusLine.command -match 'caveman-statusline'
$r.plugin_ok_copies_statusline_only = (Test-Path (Join-Path $res.Hooks "caveman-statusline.ps1")) -and
    -not (Test-Path (Join-Path $res.Hooks "caveman-activate.js"))
$v = Get-VerifierCaveman "plugin"
$r.plugin_ok_verifier = ($v.Hooks -match '\[PASS\]') -and ($v.Files -match '\[PASS\]')

# install exits non-zero but the plugin is (already) enabled: still no standalone
# hooks, and no empty "hooks": {} written
$res = Invoke-Fallback "plugin-exit1" "1" '{"enabledPlugins":{"caveman@caveman":true}}'
$r.enabled_despite_exit1_no_standalone = $res.Ok -and (Test-NoCavemanHooks $res.Settings)
$r.no_empty_hooks_written = -not ($res.Settings.PSObject.Properties.Name -contains 'hooks')
$r.enabled_despite_exit1_verifier = (Get-VerifierCaveman "plugin-exit1").Hooks -match '\[PASS\]'

# installed but not enabled: like a failed install, standalone hooks are wired
$res = Invoke-Fallback "disabled" "0" '{"enabledPlugins":{"caveman@caveman":false}}'
$r.disabled_plugin_wires_hooks = $null -ne $res.Settings.hooks.SessionStart
$v = Get-VerifierCaveman "disabled"
$r.disabled_plugin_verifier = ($v.Hooks -match '\[PASS\]') -and ($v.Files -match '\[PASS\]')

# plugin fails: all four events wired once, next to existing ones; helpers copied,
# installers/docs/checksums not; the verifier passes
$res = Invoke-Fallback "fail" "1" '{"hooks":{"SessionStart":[{"hooks":[{"type":"prompt","prompt":"p"}]}]}}'
$s = $res.Settings
$r.plugin_fail_installed = $res.Ok
$r.plugin_fail_wires_hooks = ($s.hooks.SessionStart.Count -eq 2) -and ($s.hooks.SessionStart[1].hooks[0].command -match 'caveman-activate') -and
    ($s.hooks.SubagentStart[0].hooks[0].command -match 'caveman-activate\.js"? --subagent') -and
    ($s.hooks.UserPromptSubmit[0].hooks[0].command -match 'caveman-mode-tracker') -and
    ($s.hooks.SessionEnd[0].hooks[0].command -match 'caveman-stats\.js"? --record')
$r.copies_helpers = (Test-Path (Join-Path $res.Hooks "cavecrew-model-overrides.js")) -and (Test-Path (Join-Path $res.Hooks "caveman-config.js"))
$r.skips_installers = -not (@("install.ps1", "README.md", "uninstall.sh", "checksums.sha256") | Where-Object { Test-Path (Join-Path $res.Hooks $_) })
$v = Get-VerifierCaveman "fail"
$r.plugin_fail_verifier = ($v.Hooks -match '\[PASS\]') -and ($v.Files -match '\[PASS\]')

# re-run with the plugin failing again: nothing added twice
$again = Invoke-Fallback "fail" "1" ($s | ConvertTo-Json -Depth 10)
$r.rerun_idempotent = ($again.Settings.hooks.SessionStart.Count -eq 2) -and ($again.Settings.hooks.SessionEnd.Count -eq 1)

# plugin fails under someone else's {"type":"module"} hooks\package.json: it is
# kept and no CommonJS hooks are wired (they would throw); not reported as installed
$res = Invoke-Fallback "esm" "1" '{"hooks":{}}' '{"type":"module"}'
$r.esm_keeps_package_json = (Get-Content (Join-Path $res.Hooks "package.json") -Raw) -match 'module'
$r.esm_wires_nothing = (Test-NoCavemanHooks $res.Settings) -and -not $res.Ok -and
    -not (Test-Path (Join-Path $res.Hooks "caveman-activate.js"))
$v = Get-VerifierCaveman "esm"
$r.esm_verifier_explains = ($v.Hooks -match '\[FAIL\].*"module"') -and ($v.Files -match '\[SKIP\]')

# ESM package.json and standalone hooks from an earlier run: those are removed, the
# user's own hook stays
$stale = '{"hooks":{"SessionStart":[{"hooks":[{"type":"command","command":"node C:/h/caveman-activate.js"},{"type":"command","command":"keep.sh"}]}]}}'
$res = Invoke-Fallback "esmstale" "1" $stale '{"type":"module"}'
$r.esm_removes_stale_hooks = (Test-NoCavemanHooks $res.Settings) -and ($res.Settings.hooks.SessionStart[0].hooks[0].command -eq 'keep.sh')

# an unparseable hooks\package.json blocks too (Node rejects it)
$res = Invoke-Fallback "pkgbad" "1" '{}' '{"type":"module",}'
$r.invalid_package_json_blocks = (Test-NoCavemanHooks $res.Settings) -and -not $res.Ok
$r.invalid_package_json_verifier = (Get-VerifierCaveman "pkgbad").Hooks -match '\[FAIL\].*not a valid JSON object'

# an empty or non-object package.json too (Node can't load .js files next to it), in
# installer and verifier alike
foreach ($case in @(@{ Name = "pkgempty"; Json = " " }, @{ Name = "pkgarray"; Json = "[]" })) {
    $res = Invoke-Fallback $case.Name "1" '{}' $case.Json
    $r["$($case.Name)_blocks"] = (Test-NoCavemanHooks $res.Settings) -and -not $res.Ok -and
        ((Get-VerifierCaveman $case.Name).Hooks -match '\[FAIL\].*not a valid JSON object')
}

# no statusline script upstream: no statusLine pointing at a missing file
Rename-Item (Join-Path $src "caveman-statusline.ps1") "caveman-statusline.ps1.off"
try {
    $res = Invoke-Fallback "nostatus" "0" '{"enabledPlugins":{"caveman@caveman":true}}'
    $r.no_statusline_without_script = -not ($res.Settings.PSObject.Properties.Name -contains 'statusLine')
    $r.no_statusline_verifier = (Get-VerifierCaveman "nostatus").Hooks -match '\[PASS\]'
    $res = Invoke-Fallback "nostatus-noplugin" "1" '{}'
    $v = Get-VerifierCaveman "nostatus-noplugin"
    $r.no_statusline_standalone_verifier = $res.Ok -and ($v.Hooks -match '\[PASS\]') -and ($v.Files -match '\[PASS\]')
} finally { Rename-Item (Join-Path $src "caveman-statusline.ps1.off") "caveman-statusline.ps1" }

$r.GetEnumerator() | ForEach-Object { "{0}={1}" -f $_.Name, $_.Value }
