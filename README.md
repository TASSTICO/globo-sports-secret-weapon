# Globo Sports Secret Weapon 4.0

A Discord operations bot for Globo Sports events, teams, registration, check-in, schedules, live matches, screenshot review, standings, player careers, Top 25, drafts, awards, and commissioner workflows.

## Safe setup

1. Install Python 3.12 or newer.
2. Run `python -m pip install -r requirements.txt`.
3. Copy `.env.example` to `.env` locally. Never upload or commit `.env`.
4. Add a newly generated Discord bot token, guild ID, and optional OpenAI API key.
5. If you have an existing **main** `globo_sports.db`, place a copy beside `bot.py`. A `.db-wal` or `.db-shm` file alone is not a database.
6. Start with `python bot.py`.
7. Configure access roles with `/permissions configure`.

Startup automatically creates a consistent backup of an existing database before applying ordered migrations. Backups are written under `backups/` and excluded from source control.

## Major operations

- Guided events: `/event-wizard start`, `timing`, `review`, `commit`, `cancel`
- Replacements: `/replacement join`, `leave`, `list`, `offer`, `accept`, `decline`
- Live center: `/live post`, `start`, `score`, `status`
- Scoreboard review: `/live submit-scoreboard`, `/live review-scoreboard`
- Careers: `/career profile`, `record-match`, `add-alias`
- Team access: `/team my-team`, `/team create-headquarters`
- Commissioner health and backup: `/commissioner dashboard`, `/commissioner backup`

All original 81 commands remain registered. Run the offline regression suite with:

```powershell
python -m unittest discover -s tests -v
```

## Important data note

The canonical ZIP supplied for this improvement contained `globo_sports.db-wal` and `globo_sports.db-shm`, but not the main `globo_sports.db`. Those sidecars were not packaged into the clean build. Obtain a copy of the main production database before deployment if existing production records must be retained.
