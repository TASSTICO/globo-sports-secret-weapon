$ErrorActionPreference = "Continue"
$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $python)) {
    $python = "python"
}

Set-Location -LiteralPath $PSScriptRoot
while ($true) {
    & $python "bot.py"
    $exitCode = $LASTEXITCODE
    Write-Host "Bot stopped with exit code $exitCode. Restarting in 10 seconds..."
    Start-Sleep -Seconds 10
}
