# Globo Sports Secret Weapon 4.0 — Start Here

This folder is the canonical full build. It already contains the recovered current-event database.

## Put it in the right place

1. Stop every copy of the bot with `Ctrl+C`.
2. Extract the ZIP to a new folder on your Desktop. Do not merge it into an older bot folder.
3. Open the extracted `Globo_Sports_Secret_Weapon_4.0_CANONICAL` folder in VS Code.
4. In VS Code, choose **Terminal > New Terminal**.

## First-time setup

Run these commands one line at a time. Do not type the `PS C:\...>` prompt.

```powershell
py -m venv .venv
Set-ExecutionPolicy -Scope Process -ExecutionPolicy RemoteSigned
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
code .env
```

In `.env`, put your bot token after `DISCORD_TOKEN=`. Never paste the token into a Python file or Discord chat. If a token was ever exposed, reset it in the Discord Developer Portal.

## Start the bot

```powershell
.\run_bot.ps1
```

Leave the terminal open while the bot is running. Closing VS Code or the terminal stops the bot.

## First checks in Discord

Run `/admin health`, `/admin modules`, `/admin preflight`, and `/commissioner dashboard`.

The included database snapshot contains 1 tournament, 6 teams, 30 roster players, 15 matches, and 33 player profiles. Existing Discord panels should normally continue working when their saved message and channel IDs still exist. Repost a panel only if Discord reports that the old message was deleted or cannot be found.

Before an official event, follow `PRODUCTION_RUNBOOK.md` and complete one private rehearsal.
