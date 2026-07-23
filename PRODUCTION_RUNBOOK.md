# Production runbook

Start the bot with `powershell -ExecutionPolicy Bypass -File .\run_bot.ps1` so an unexpected crash restarts automatically. For true 24/7 operation, run the same command on an always-on host or Windows Task Scheduler with **Run whether user is logged on or not**.

Before an event:

1. `/admin preflight tournament_id:<id>`
2. `/team validate tournament_id:<id>`
3. `/commissioner dashboard tournament_id:<id> publish:true`
4. `/commissioner backup`
5. Test registration, check-in, schedule, live scoring, scoreboard review, and replacement offers in a staff-only rehearsal.

During an event, use the Commissioner Dashboard for pending work and backups. Logs rotate under `logs/`. Database backups are integrity-checked and stored under `backups/`.

Never run two bot processes against the same database. Stop the existing process before upgrading. Keep `.env`, database files, backups, logs, and `.venv` out of shared ZIP files.
