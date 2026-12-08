# Behaviour tests for the installer and verifier helpers. Each test file loads
# the functions from the scripts (nothing is installed, no real config is read)
# and works on a temp directory, printing name=True/False per check.
# Run under both editions:
#   powershell -NoProfile -ExecutionPolicy Bypass -File tests-installer\run.ps1
#   pwsh       -NoProfile -ExecutionPolicy Bypass -File tests-installer\run.ps1
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
$installer = Join-Path $root "install-token-stack-claude.ps1"
$verifier  = Join-Path $root "verify-token-stack-claude.ps1"
$shell = (Get-Process -Id $PID).Path
$failed = 0
foreach ($test in Get-ChildItem $PSScriptRoot -Filter *.ps1 | Where-Object Name -ne "run.ps1") {
    $work = Join-Path ([System.IO.Path]::GetTempPath()) ("tokenstack-test-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory $work | Out-Null
    try {
        $out = & $shell -NoProfile -ExecutionPolicy Bypass -File $test.FullName $installer $verifier $work 2>&1
        $bad = @($out | Where-Object { "$_" -notmatch '=True$' })
        if ($LASTEXITCODE -ne 0 -or $bad.Count -gt 0 -or @($out).Count -eq 0) {
            $failed++
            Write-Host "[FAIL] $($test.Name)" -ForegroundColor Red
            $bad | ForEach-Object { Write-Host "       $_" }
        } else {
            Write-Host "[PASS] $($test.Name) ($(@($out).Count) checks)" -ForegroundColor Green
        }
    } finally {
        Remove-Item -Recurse -Force $work -ErrorAction SilentlyContinue
    }
}
Write-Host "PowerShell $($PSVersionTable.PSVersion): $failed failed"
exit $failed
