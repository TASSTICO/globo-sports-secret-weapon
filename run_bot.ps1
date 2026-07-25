$ErrorActionPreference = "Continue"
$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $python)) {
    $python = "python"
}

Set-Location -LiteralPath $PSScriptRoot
while ($true) {
    & $python "bot.py"
    $exitCode = $LASTEXITCODE

    if ($exitCode -eq 73) {
        Write-Host "Globo Sports Bot is already running. This extra launcher will now close."
        break
    }

    if ($exitCode -eq 0) {
        Write-Host "Globo Sports Bot stopped normally."
        break
    }

    Write-Host "Bot stopped with exit code $exitCode. Restarting in 10 seconds..."
    Start-Sleep -Seconds 10
}
