# Upgrade the current event safely

This release contains code only. It intentionally does not contain `.env`, `globo_sports.db`, WAL/SHM files, backups, logs, or a virtual environment.

The recovered current-event snapshot was migrated in isolation before release. Counts remained unchanged: 1 tournament, 6 teams, 30 roster players, 1 panel, 15 matches, 0 check-ins, and 33 player profiles. SQLite integrity passed and foreign-key violations were zero.

## Upgrade procedure

1. Keep the current bot running until a quiet maintenance window.
2. Run `/commissioner backup` and confirm success.
3. Stop the bot with `Ctrl+C`. Confirm no Python bot process remains.
4. Make a normal File Explorer copy of the entire working bot folder.
5. Extract this upgrade into a new folder.
6. Copy the existing `.env` and the **main** `globo_sports.db` into the new folder. Do not copy live WAL/SHM files.
7. Copy the existing `.venv` or create a new one and run `python -m pip install -r requirements.txt`.
8. Start once with `python bot.py`. Startup creates a verified backup before migration 3.
9. Run `/admin preflight tournament_id:1`, `/team validate tournament_id:1`, `/event list`, and `/team list tournament_id:1`.
10. Test the existing check-in button. Use `/checkin refresh tournament_id:1` only if necessary.
11. For crash restart protection, stop the manual process and run `powershell -ExecutionPolicy Bypass -File .\run_bot.ps1`.

Never run the old and upgraded bots simultaneously against the same Discord application or database.

## New production commands

- `/admin preflight`
- `/team add`
- `/team validate`
- `/team sync-headquarters`
- `/bracket generate`
- `/bracket report`
- `/bracket view`
- `/commissioner dashboard publish:true`

Existing commands and data remain supported.
