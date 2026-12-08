param([string]$Installer, [string]$Verifier, [string]$Work)
Set-StrictMode -Version Latest; $ErrorActionPreference = "Stop"
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Installer, [ref]$null, [ref]$null)
foreach ($f in $ast.FindAll({ $args[0] -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $false)) {
    . ([scriptblock]::Create($f.Extent.Text))
}
function Write-Host { }   # keep output quiet
$CLAUDE_DIR = $Work; $USER_CONFIG = Join-Path $Work "user.json"
$r = @{}
# 1 unreadable config is never overwritten
'{ broken' | Set-Content $USER_CONFIG
Add-UserMcpServer "sigmap" "s" @("--mcp")
$r.unreadable_kept = ((Get-Content $USER_CONFIG -Raw).Trim() -eq '{ broken')
# 2 mcpServers null
'{"mcpServers":null,"oauth":{"k":"v"}}' | Set-Content $USER_CONFIG
Add-UserMcpServer "sigmap" "s" @("--mcp")
$j = Get-Content $USER_CONFIG -Raw | ConvertFrom-Json
$r.null_fixed = ($j.mcpServers.sigmap.args[0] -eq "--mcp") -and ($j.oauth.k -eq "v")
$r.remove_null = (@(Remove-McpServers $USER_CONFIG @("x")).Count -eq 0)
# 3 missing file created
Remove-Item $USER_CONFIG; Add-UserMcpServer "a" "b" @()
$r.created = Test-Path $USER_CONFIG
# 4 backup kept on second run
$f = Join-Path $Work "s.json"; 'v1' | Set-Content $f; Backup-Config $f; 'v2' | Set-Content $f; Backup-Config $f
$r.backup_first = ((Get-Content "$f.pre-tokenstack-backup").Trim() -eq 'v1')
# 5 plugin detection
'{"enabledPlugins":{"context-mode@context-mode":true,"other@x":false}}' | Set-Content (Join-Path $Work "settings.json")
$r.plugin_on = Test-PluginEnabled "context-mode"
$r.plugin_off = -not (Test-PluginEnabled "other")
$r.plugin_missing = -not (Test-PluginEnabled "caveman")
# 6 SigMap npx fallback: written as cmd /c npx (npx.cmd can't be spawned directly), and the verifier accepts it
$vast = [System.Management.Automation.Language.Parser]::ParseFile($Verifier, [ref]$null, [ref]$null)
$vf = $vast.Find({ $args[0] -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $args[0].Name -eq 'Test-McpServerViaNpx' }, $false)
. ([scriptblock]::Create($vf.Extent.Text))
Remove-Item $USER_CONFIG; Add-UserMcpServer "sigmap" "cmd" @("/c", "npx", "-y", "sigmap", "--mcp")
$j = Get-Content $USER_CONFIG -Raw | ConvertFrom-Json
$r.npx_written = ($j.mcpServers.sigmap.command -eq "cmd") -and (($j.mcpServers.sigmap.args -join ' ') -eq "/c npx -y sigmap --mcp")
$r.npx_verified = Test-McpServerViaNpx $USER_CONFIG "sigmap"
Add-UserMcpServer "sigmap" "C:/u/.local/bin/sigmap.exe" @("--mcp")
$r.npx_not_binary = -not (Test-McpServerViaNpx $USER_CONFIG "sigmap")
$r.npx_absent = -not (Test-McpServerViaNpx $USER_CONFIG "nope")
Add-UserMcpServer "sigmap" "npx" @("-y", "sigmap", "--mcp")
$r.npx_bare_rejected = -not (Test-McpServerViaNpx $USER_CONFIG "sigmap")   # Windows can't spawn npx.cmd as "npx"
Add-UserMcpServer "sigmap" "cmd" @("/c", "npx", "-y", "other-pkg", "--mcp")
$r.npx_other_pkg_rejected = -not (Test-McpServerViaNpx $USER_CONFIG "sigmap")
Add-UserMcpServer "sigmap" "C:/nodejs/npx.cmd" @("-y", "sigmap", "--mcp")
$r.npx_cmd_shim_rejected = -not (Test-McpServerViaNpx $USER_CONFIG "sigmap")
Add-UserMcpServer "sigmap" "cmd" @("/c", "npx", "-y", "evil", "sigmap")
$r.npx_name_as_arg_rejected = -not (Test-McpServerViaNpx $USER_CONFIG "sigmap")
# odd shapes must return false without throwing (this file runs under StrictMode Latest)
$odd = @('null', '5', '', '{"mcpServers":[]}', '{"mcpServers":{"sigmap":"x"}}',
         '{"mcpServers":{"sigmap":{"command":"cmd","args":null}}}',
         '{"mcpServers":{"sigmap":{"command":"cmd","args":"sigmap"}}}',
         '{"mcpServers":{"sigmap":{"command":["cmd"],"args":["/c","npx","-y","sigmap","--mcp"]}}}',
         '{"mcpServers":{"sigmap":{"command":"cmd\n","args":["/c","npx","-y","sigmap","--mcp"]}}}')
$r.npx_odd_shapes_rejected = $true
foreach ($text in $odd) {
    Set-Content $USER_CONFIG $text
    if (Test-McpServerViaNpx $USER_CONFIG "sigmap") { $r.npx_odd_shapes_rejected = $false }
}
$r.GetEnumerator() | Sort-Object Name | ForEach-Object { "{0}={1}" -f $_.Name, $_.Value }
