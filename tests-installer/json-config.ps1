param([string]$Installer, [string]$Verifier, [string]$Work)
Set-StrictMode -Version Latest; $ErrorActionPreference = "Stop"
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Installer, [ref]$null, [ref]$null)
foreach ($f in $ast.FindAll({ $args[0] -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $false)) {
    . ([scriptblock]::Create($f.Extent.Text))
}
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
'{"mcpServers":{"context-mode":{}},"projects":{"C:/p1":{"mcpServers":{"old":{},"keep":{}}},"C:/p2":{"allowedTools":[]},"C:/p3":null}}' | Set-Content $USER_CONFIG
$removed = @(Remove-McpServers $USER_CONFIG @("context-mode", "old"))
$j = Get-Content $USER_CONFIG -Raw | ConvertFrom-Json
$r.project_removed = ($removed -join ';') -eq 'context-mode;old (project C:/p1)'
$r.project_kept = ($j.projects.'C:/p1'.mcpServers.PSObject.Properties.Name -join ',') -eq 'keep'

$r.GetEnumerator() | ForEach-Object { "{0}={1}" -f $_.Name, $_.Value }
