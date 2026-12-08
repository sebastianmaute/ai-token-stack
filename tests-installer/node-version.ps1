param([string]$Installer, [string]$Verifier, [string]$Work)
Set-StrictMode -Version Latest; $ErrorActionPreference = "Stop"
function Get-ScriptAst([string]$Path) {
    [System.Management.Automation.Language.Parser]::ParseFile($Path, [ref]$null, [ref]$null)
}
function Get-FunctionText($Ast, [string]$Name) {
    $Ast.Find({ $args[0] -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $args[0].Name -eq $Name }, $false).Extent.Text
}
function Get-MinNodeText($Ast) {
    @($Ast.FindAll({ $args[0] -is [System.Management.Automation.Language.AssignmentStatementAst] -and
                     $args[0].Left.Extent.Text -eq '$MIN_NODE' }, $false) | ForEach-Object { $_.Right.Extent.Text })
}
$iast = Get-ScriptAst $Installer
$vast = Get-ScriptAst $Verifier
$r = [ordered]@{}
# installer and verifier share the minimum and the parser, so they can't disagree
$iMin = @(Get-MinNodeText $iast); $vMin = @(Get-MinNodeText $vast)
$r.min_defined_once_each = ($iMin.Count -eq 1) -and ($vMin.Count -eq 1)
$r.min_same = ($iMin -join '|') -eq ($vMin -join '|')
$r.parser_same = (Get-FunctionText $iast 'Get-NodeVersion') -eq (Get-FunctionText $vast 'Get-NodeVersion')
. ([scriptblock]::Create((Get-FunctionText $iast 'Get-NodeVersion')))
$MIN_NODE = Invoke-Expression ($iMin[0])
$r.min_is_22_5 = ($MIN_NODE -eq [version]'22.5')
# parsing and numeric comparison
$ok  = @('v22.5.0', 'v22.10.0', 'v24.1.0', 'v23.0.0', "v24.1.0`r`n", '22.5.1')
$old = @('v22.4.1', 'v18.20.0', 'v20.19.0', 'v9.11.2')
$bad = @('', '   ', 'garbage', 'node: command not found', 'vX.Y')
$r.accepted = -not @($ok | Where-Object { $v = Get-NodeVersion $_; $null -eq $v -or $v -lt $MIN_NODE }).Count
$r.too_old  = -not @($old | Where-Object { $v = Get-NodeVersion $_; $null -eq $v -or $v -ge $MIN_NODE }).Count
$r.unparsed = -not @($bad | Where-Object { $null -ne (Get-NodeVersion $_) }).Count
$r.numeric  = (Get-NodeVersion 'v22.10.0') -gt (Get-NodeVersion 'v22.9.0')
$r.GetEnumerator() | ForEach-Object { "{0}={1}" -f $_.Key, $_.Value }
