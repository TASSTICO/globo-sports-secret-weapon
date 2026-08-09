$ErrorActionPreference = "Continue"
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUTF8 = "1"

$pythonCandidates = @(
    (Join-Path $PSScriptRoot ".venv\Scripts\python.exe")
)
if ($env:GLOBO_BOT_PYTHON) {
    $pythonCandidates += $env:GLOBO_BOT_PYTHON
}

$python = $pythonCandidates |
    Where-Object { $_ -and (Test-Path -LiteralPath $_) } |
    Select-Object -First 1

if (-not $python) {
    Write-Error (
        "No Globo Sports Python environment was found. Create .venv in this " +
        "folder or set GLOBO_BOT_PYTHON to an explicit python.exe path."
    )
    exit 1
}

Set-Location -LiteralPath $PSScriptRoot

$databasePath = "globo_sports.db"
$envFile = Join-Path $PSScriptRoot ".env"
if (Test-Path -LiteralPath $envFile) {
    $databaseLine = Get-Content -LiteralPath $envFile |
        Where-Object { $_ -match '^DATABASE_PATH=' } |
        Select-Object -Last 1
    if ($databaseLine) {
        $databasePath = ($databaseLine -split '=', 2)[1].Trim()
    }
}
if (-not [System.IO.Path]::IsPathRooted($databasePath)) {
    $databasePath = [System.IO.Path]::GetFullPath(
        (Join-Path $PSScriptRoot $databasePath)
    )
}

Write-Host "============================================================"
Write-Host "GLOBO SPORTS LAUNCHER"
Write-Host "Source:   $PSScriptRoot"
Write-Host "Database: $databasePath"
Write-Host "Python:   $python"
Write-Host "============================================================"

$failures = 0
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

    $failures += 1
    if ($failures -ge 5) {
        Write-Error "The bot failed five consecutive times. Crash-loop protection stopped restarts."
        exit $exitCode
    }

    $delay = [Math]::Min(60, 5 * [Math]::Pow(2, $failures - 1))
    Write-Host "Bot stopped with exit code $exitCode. Restarting in $delay seconds..."
    Start-Sleep -Seconds $delay
}
