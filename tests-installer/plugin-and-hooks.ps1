param([string]$Installer, [string]$Verifier, [string]$Work)
Set-StrictMode -Version Latest; $ErrorActionPreference = "Stop"
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Installer, [ref]$null, [ref]$null)
foreach ($f in $ast.FindAll({ $args[0] -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $false)) {
    . ([scriptblock]::Create($f.Extent.Text))
}
foreach ($name in '$DROPPED_HOOK_PATTERN', '$CTX_MODE_PLUGIN', '$CTX_MODE_MARKETPLACE') {
    $a = $ast.FindAll({ $args[0] -is [System.Management.Automation.Language.AssignmentStatementAst] -and $args[0].Left.Extent.Text -eq $name }, $false)[0]
    . ([scriptblock]::Create($a.Extent.Text))
}
function Write-Host { }
$r = [ordered]@{}

# hook pattern: command position only
$hit  = @('rtk hook claude', 'tokf run', 'lean-ctx hook read', '"C:/Program Files/rtk/rtk.exe" hook',
          'C:\tools\tokf.exe run', 'bash ~/.claude/hooks/rtk-rewrite.sh', 'node "C:/Users/A B/.claude/hooks/lean-ctx-hook.js"',
          'powershell -NoProfile -File C:/x/tokf-hook.ps1', '"C:/Program Files/nodejs/node.exe" C:/h/rtk.js',
          'pwsh -NoProfile -ExecutionPolicy Bypass -File C:/x/rtk-hook.ps1', 'powershell -NoProfile -WindowStyle Hidden -File C:/h/rtk.ps1', 'powershell -exec bypass -File C:/h/rtk.ps1', 'bash -o pipefail ~/.claude/hooks/rtk-rewrite.sh', 'cmd /c rtk hook claude',
          'npx tokf run', 'npx -y lean-ctx hook', '/usr/bin/env rtk hook',
          'cmd.exe /d /c rtk hook', 'env FOO=1 tokf run', 'node --require ./x.js C:/h/rtk.js', 'bash -ex ~/.claude/hooks/rtk-rewrite.sh', 'bash -e ~/.claude/hooks/rtk-rewrite.sh', 'sh -eu --norc C:/h/tokf.sh', 'pwsh -ex Bypass -wd C:/x -File C:/h/rtk.ps1')
$miss = @('echo do not use rtk here', 'C:/x/mimir-rewrite.sh', 'node caveman-activate.js', 'push rtk', 'rtkx run', 'grep tokf log.txt',
          'node C:/hooks/notify.js --tool rtk', 'node C:/hooks/log.js lean-ctx', 'bash -c "echo rtk is gone"', 'bash -ex ~/my-wrapper.sh rtk git status', 'bash -ex ./mine.sh rtk', 'bash -ec "rtk hook"', 'node -w mine.js rtk', 'node -p rtk', 'pwsh -ex rtk -File C:/my/guard.ps1',
          'pwsh -NoProfile -File C:/my/guard.ps1 -Block tokf', 'powershell -Command "Write-Host tokf"',
          'sh ./audit.sh --ignore rtk.exe', 'node -e "require(''rtk'')"', 'node --require rtk ./mine.js',
          'node --loader rtk ./mine.js', 'node --env-file rtk ./mine.js', 'bash --rcfile rtk ./mine.sh',
          'pwsh -WorkingDirectory rtk -File C:/my/guard.ps1', 'pwsh -wd rtk -File C:/my/guard.ps1', 'bash -o rtk ./mine.sh', 'powershell -WindowStyle rtk -File C:/my/guard.ps1')
$r.pattern_hits = @($hit | Where-Object { $_ -notmatch $DROPPED_HOOK_PATTERN }).Count -eq 0
$r.pattern_misses = @($miss | Where-Object { $_ -match $DROPPED_HOOK_PATTERN }).Count -eq 0
if (-not $r.pattern_hits) { $hit | Where-Object { $_ -notmatch $DROPPED_HOOK_PATTERN } | ForEach-Object { "  missed: $_" } }
if (-not $r.pattern_misses) { $miss | Where-Object { $_ -match $DROPPED_HOOK_PATTERN } | ForEach-Object { "  false hit: $_" } }

# fake claude: prints to stdout and stderr; marketplace add fails, install exits $env:FAKE_INSTALL_EXIT
$bin = Join-Path $Work "bin"; New-Item -ItemType Directory -Force $bin | Out-Null
@'
@echo off
echo Installing %2 %3
echo Marketplace already installed 1>&2
if "%2"=="marketplace" exit /b 1
exit /b %FAKE_INSTALL_EXIT%
'@ | Set-Content (Join-Path $bin "claude.cmd") -Encoding ASCII
$env:PATH = "$bin;$env:PATH"
function Test-Command([string]$n) { $true }
$env:FAKE_INSTALL_EXIT = "1"
$res = @(Install-CtxModePlugin)
$r.failed_install_is_false = ($res.Count -eq 1) -and ($res[0] -eq $false)
$env:FAKE_INSTALL_EXIT = "0"
$res = @(Install-CtxModePlugin)
$r.ok_install_is_true = ($res.Count -eq 1) -and ($res[0] -eq $true)
$r.eap_restored = $ErrorActionPreference -eq "Stop"

# Caveman hook helpers on awkward shapes
$h = ConvertTo-Hashtable ('{"SessionStart":[{"hooks":[{"type":"prompt","prompt":"x"}]},{"matcher":"m"},null],"UserPromptSubmit":null}' | ConvertFrom-Json)
$r.present_tolerant = -not (Test-HookPresent $h 'SessionStart' '*caveman-activate*')
Add-CommandHook $h 'SessionStart' 'node caveman-activate.js' 'Loading'
Add-CommandHook $h 'UserPromptSubmit' 'node caveman-mode-tracker.js' 'Tracking'
Add-CommandHook $h 'Stop' 'node x.js' 'S'
$r.present_after_add = (Test-HookPresent $h 'SessionStart' '*caveman-activate*') -and (Test-HookPresent $h 'UserPromptSubmit' '*caveman-mode-tracker*')
$json = $h | ConvertTo-Json -Depth 10 | ConvertFrom-Json
$r.kept_existing = ($json.SessionStart.Count -eq 4) -and ($json.SessionStart[0].hooks[0].type -eq 'prompt')
# an event with exactly one existing entry (an if-expression would unroll it)
$one = ConvertTo-Hashtable ('{"SessionStart":[{"hooks":[{"type":"command","command":"a.sh"}]}]}' | ConvertFrom-Json)
Add-CommandHook $one 'SessionStart' 'node caveman-activate.js' 'Loading'
$r.add_to_single_entry = ($one['SessionStart'].Count -eq 2) -and ($one['SessionStart'][0]['hooks'][0]['command'] -eq 'a.sh')
$r.new_event_is_array = ($h['Stop'] -is [array]) -and ($h['Stop'].Count -eq 1) -and ($h['Stop'][0]['hooks'] -is [array])

# Remove-CommandHooks: only matching commands go; unrelated and odd entries stay
$h = ConvertTo-Hashtable ('{"SessionStart":[{"hooks":[{"type":"command","command":"node C:/h/caveman-activate.js"},{"type":"command","command":"keep.sh"}]},{"hooks":[]},"odd",{"hooks":[{"type":"command","command":"node caveman-activate.js"}]}],"Stop":[{"hooks":[{"type":"command","command":"node caveman-activate.js"}]}]}' | ConvertFrom-Json)
$n1 = Remove-CommandHooks $h 'SessionStart' '*caveman-activate*'
$n2 = Remove-CommandHooks $h 'Stop' '*caveman-activate*'
$n3 = Remove-CommandHooks $h 'Missing' '*x*'
$r.remove_hooks_counts = ($n1 -eq 2) -and ($n2 -eq 1) -and ($n3 -eq 0)
$r.remove_hooks_keeps_rest = ($h['SessionStart'].Count -eq 3) -and ($h['SessionStart'][0]['hooks'].Count -eq 1) -and ($h['SessionStart'][0]['hooks'][0]['command'] -eq 'keep.sh') -and ($h['SessionStart'][2] -eq 'odd') -and -not $h.Contains('Stop')

$r.GetEnumerator() | ForEach-Object { "{0}={1}" -f $_.Name, $_.Value }
