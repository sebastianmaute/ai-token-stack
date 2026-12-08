param([string]$Installer, [string]$Verifier, [string]$Work)
Set-StrictMode -Version Latest; $ErrorActionPreference = "Stop"
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Installer, [ref]$null, [ref]$null)
foreach ($f in $ast.FindAll({ $args[0] -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $false)) {
    . ([scriptblock]::Create($f.Extent.Text))
}
$pat = $ast.FindAll({ $args[0] -is [System.Management.Automation.Language.AssignmentStatementAst] -and $args[0].Left.Extent.Text -eq '$DROPPED_HOOK_PATTERN' }, $false)[0]
. ([scriptblock]::Create($pat.Extent.Text))
function Write-Host { }
$CLAUDE_DIR = $Work; $USER_CONFIG = Join-Path $Work "user.json"
$r = [ordered]@{}

# key order kept, no BOM, arrays intact
'{"zeta":1,"alpha":{"b":2,"a":[1]},"mcpServers":{"x":{"args":["--mcp"]}},"middle":true}' | Set-Content $USER_CONFIG
Add-UserMcpServer "sigmap" "s" @("--mcp")
$raw = Get-Content $USER_CONFIG -Raw
$bytes = [System.IO.File]::ReadAllBytes($USER_CONFIG)
$r.no_bom = -not ($bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB)
$r.order_kept = ($raw.IndexOf('"zeta"') -lt $raw.IndexOf('"alpha"')) -and ($raw.IndexOf('"alpha"') -lt $raw.IndexOf('"middle"')) -and ($raw.IndexOf('"b"') -lt $raw.IndexOf('"a"'))
$j = $raw | ConvertFrom-Json
$r.arrays_ok = ($j.alpha.a[0] -eq 1) -and ($j.mcpServers.x.args[0] -eq "--mcp") -and ($j.mcpServers.sigmap.args[0] -eq "--mcp")

# project-scope removal
'{"mcpServers":{"repomix":{}},"projects":{"C:/p1":{"mcpServers":{"lean-ctx":{},"keep":{}}},"C:/p2":{"allowedTools":[]},"C:/p3":null}}' | Set-Content $USER_CONFIG
$removed = @(Remove-McpServers $USER_CONFIG @("repomix", "lean-ctx"))
$j = Get-Content $USER_CONFIG -Raw | ConvertFrom-Json
$r.project_removed = ($removed -join ';') -eq 'repomix;lean-ctx (project C:/p1)'
$r.project_kept = ($j.projects.'C:/p1'.mcpServers.PSObject.Properties.Name -join ',') -eq 'keep'

# leftover hook removal
$settings = Join-Path $Work "settings.json"
@'
{"model":"x","hooks":{"PreToolUse":[{"matcher":"Bash","hooks":[{"type":"command","command":"rtk hook claude"},{"type":"command","command":"C:/x/mimir-rewrite.sh"}]},{"matcher":"Read","hooks":[{"type":"command","command":"lean-ctx hook read"}]}],"Stop":[{"hooks":[{"type":"command","command":"tokf run"}]}],"SessionStart":[{"hooks":[{"type":"command","command":"node caveman-activate.js"}]}]}}
'@ | Set-Content $settings
$gone = @(Remove-DroppedHooks $settings)
$s = Get-Content $settings -Raw | ConvertFrom-Json
$r.hooks_removed = $gone.Count -eq 3
$r.hooks_kept = ($s.hooks.PreToolUse.Count -eq 1) -and ($s.hooks.PreToolUse[0].hooks[0].command -eq "C:/x/mimir-rewrite.sh") -and ($s.hooks.PreToolUse[0].hooks -is [array]) -and (-not ($s.hooks.PSObject.Properties.Name -contains 'Stop')) -and ($s.hooks.SessionStart[0].hooks[0].command -eq "node caveman-activate.js") -and ($s.model -eq "x")
$r.hooks_second_run = @(Remove-DroppedHooks $settings).Count -eq 0

# verifier sees project-scope leftovers
$vast = [System.Management.Automation.Language.Parser]::ParseFile($Verifier, [ref]$null, [ref]$null)
$DROPPED_MCP_SERVERS = @("repomix", "lean-ctx")
. ([scriptblock]::Create(($vast.FindAll({ $args[0] -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $args[0].Name -eq 'Get-ProjectDroppedMcp' }, $false)[0]).Extent.Text))
'{"projects":{"C:/p1":{"mcpServers":{"lean-ctx":{}}},"C:/p2":{"mcpServers":null}}}' | Set-Content $USER_CONFIG
$r.verify_project = (@(Get-ProjectDroppedMcp $USER_CONFIG) -join ';') -eq 'lean-ctx (project C:/p1)'

$r.GetEnumerator() | ForEach-Object { "{0}={1}" -f $_.Name, $_.Value }
