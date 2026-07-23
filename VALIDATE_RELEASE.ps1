$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $ProjectRoot

$VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$Python = if (Test-Path -LiteralPath $VenvPython) { $VenvPython } else { "python" }

Write-Host "1/3 Compiling every Python file..."
& $Python -m compileall -q -x "(\.venv|\.deps|backups)" .
if ($LASTEXITCODE -ne 0) { throw "Python compilation failed." }

Write-Host "2/3 Running the regression suite..."
& $Python -m unittest discover -s tests -v
if ($LASTEXITCODE -ne 0) { throw "Regression tests failed." }

Write-Host "3/3 Checking the live database without modifying it..."
& $Python -c "import sqlite3; c=sqlite3.connect('file:globo_sports.db?mode=ro', uri=True); result=c.execute('PRAGMA integrity_check').fetchone()[0]; c.close(); print('Database integrity:', result); raise SystemExit(0 if result == 'ok' else 1)"
if ($LASTEXITCODE -ne 0) { throw "Database integrity check failed." }

Write-Host ""
Write-Host "PASS: Compilation, regression tests, and database integrity succeeded."
