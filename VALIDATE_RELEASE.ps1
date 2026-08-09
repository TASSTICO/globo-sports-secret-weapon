$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $ProjectRoot

$Python = $env:GLOBO_BOT_PYTHON
if (-not $Python) {
    $LocalPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
    if (Test-Path -LiteralPath $LocalPython) {
        $Python = $LocalPython
    }
}
if (-not $Python -or -not (Test-Path -LiteralPath $Python)) {
    throw "Set GLOBO_BOT_PYTHON to the verified project Python runtime."
}

Write-Host "1/6 Compiling runtime source..."
& $Python -m compileall -q -x "(\.venv|\.deps|backups|audit-evidence)" .
if ($LASTEXITCODE -ne 0) { throw "Python compilation failed." }

Write-Host "2/6 Checking UTF-8 presentation text..."
$RuntimeFiles = @("bot.py") + (Get-ChildItem -LiteralPath "cogs" -Filter "*.py" | ForEach-Object FullName)
& $Python "tools\repair_utf8_mojibake.py" @RuntimeFiles
if ($LASTEXITCODE -ne 0) { throw "Repairable mojibake remains in runtime source." }

Write-Host "3/6 Running the complete regression suite..."
$env:DISCORD_TOKEN = "release-validation-placeholder"
if (-not $env:GUILD_ID) { $env:GUILD_ID = "1513600555690234030" }
& $Python -m unittest discover -s tests -v
if ($LASTEXITCODE -ne 0) { throw "Regression tests failed." }

Write-Host "4/6 Importing every configured cog without connecting to Discord..."
& $Python -c "import importlib,bot; [importlib.import_module(x) for x in bot.EXTENSIONS]; print('Imported cogs:', len(bot.EXTENSIONS))"
if ($LASTEXITCODE -ne 0) { throw "A cog import failed." }

$DatabasePath = $env:DATABASE_PATH
if (-not $DatabasePath) {
    throw "Set DATABASE_PATH to the production database before release validation."
}

Write-Host "5/6 Checking the production database read-only..."
& $Python -c "import sqlite3,sys; p=sys.argv[1]; c=sqlite3.connect(f'file:{p}?mode=ro',uri=True); q=c.execute('PRAGMA quick_check').fetchone()[0]; f=c.execute('PRAGMA foreign_key_check').fetchall(); c.close(); print('quick_check:',q,'foreign_keys:',len(f)); raise SystemExit(0 if q=='ok' and not f else 1)" $DatabasePath
if ($LASTEXITCODE -ne 0) { throw "Production database integrity failed." }

Write-Host "6/6 Rehearsing the pending migration on a disposable backup..."
& $Python "tools\rehearse_migration56.py" $DatabasePath
if ($LASTEXITCODE -ne 0) { throw "Migration rehearsal failed." }

Write-Host ""
Write-Host "PASS: release compilation, text, tests, imports, database and migration rehearsal succeeded."
