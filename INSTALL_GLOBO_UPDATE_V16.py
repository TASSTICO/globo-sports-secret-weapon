from __future__ import annotations

from datetime import datetime
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import tkinter as tk
from tkinter import filedialog, messagebox
from zipfile import ZipFile


def database_integrity(path: Path) -> str:
    connection = sqlite3.connect(path)
    try:
        return connection.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        connection.close()


def main() -> int:
    installer = Path(__file__).resolve()
    update_zip = installer.with_name("Globo_Sports_Complete_Operations_Upgrade_v16.zip")
    if not update_zip.exists():
        print(f"ERROR: Update ZIP not found beside installer:\n{update_zip}")
        input("Press Enter to close...")
        return 1

    root = tk.Tk()
    root.withdraw()
    messagebox.showinfo(
        "Globo Sports Update",
        "First stop the bot with Ctrl+C.\n\nThen select the folder containing bot.py and globo_sports.db.",
    )
    selected = filedialog.askdirectory(title="Select your active Globo Sports bot folder")
    root.destroy()
    if not selected:
        print("Cancelled. Nothing was changed.")
        return 0

    bot_folder = Path(selected).resolve()
    required = [
        bot_folder / "bot.py",
        bot_folder / "database.py",
        bot_folder / "cogs" / "replacements.py",
        bot_folder / "cogs" / "checkin.py",
        bot_folder / "globo_sports.db",
    ]
    missing = [path.name for path in required if not path.exists()]
    if missing:
        print("ERROR: That is not the active bot folder.")
        print("Missing:", ", ".join(missing))
        input("Press Enter to close...")
        return 1

    before = database_integrity(bot_folder / "globo_sports.db")
    if before != "ok":
        print(f"ERROR: Database integrity is {before!r}. No files were changed.")
        input("Press Enter to close...")
        return 1

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = bot_folder / f"before-public-claim-update-{stamp}"
    backup.mkdir()
    shutil.copy2(bot_folder / "database.py", backup / "database.py")
    shutil.copy2(bot_folder / "bot.py", backup / "bot.py")
    shutil.copy2(bot_folder / "cogs" / "replacements.py", backup / "replacements.py")
    shutil.copy2(bot_folder / "cogs" / "checkin.py", backup / "checkin.py")
    shutil.copy2(bot_folder / "cogs" / "registration.py", backup / "registration.py")
    shutil.copy2(bot_folder / "cogs" / "vision.py", backup / "vision.py")
    shutil.copy2(bot_folder / "cogs" / "brackets.py", backup / "brackets.py")
    shutil.copy2(bot_folder / "cogs" / "commissioner.py", backup / "commissioner.py")
    requirements = bot_folder / "requirements.txt"
    if requirements.exists():
        shutil.copy2(requirements, backup / "requirements.txt")

    with tempfile.TemporaryDirectory() as temporary:
        temp = Path(temporary)
        with ZipFile(update_zip) as archive:
            archive.extract("bot.py", temp)
            archive.extract("database.py", temp)
            archive.extract("cogs/replacements.py", temp)
            archive.extract("cogs/checkin.py", temp)
            archive.extract("cogs/registration.py", temp)
            archive.extract("cogs/vision.py", temp)
            archive.extract("cogs/brackets.py", temp)
            archive.extract("cogs/commissioner.py", temp)
            archive.extract("cogs/stat_scanner.py", temp)
            archive.extract("cogs/operations.py", temp)
            archive.extract("cogs/playercard_onboarding.py", temp)
            archive.extract("assets/playercard_template.png", temp)
            archive.extract("requirements.txt", temp)
        shutil.copy2(temp / "bot.py", bot_folder / "bot.py")
        shutil.copy2(temp / "database.py", bot_folder / "database.py")
        shutil.copy2(temp / "cogs" / "replacements.py", bot_folder / "cogs" / "replacements.py")
        shutil.copy2(temp / "cogs" / "checkin.py", bot_folder / "cogs" / "checkin.py")
        shutil.copy2(temp / "cogs" / "registration.py", bot_folder / "cogs" / "registration.py")
        shutil.copy2(temp / "cogs" / "vision.py", bot_folder / "cogs" / "vision.py")
        shutil.copy2(temp / "cogs" / "brackets.py", bot_folder / "cogs" / "brackets.py")
        shutil.copy2(temp / "cogs" / "commissioner.py", bot_folder / "cogs" / "commissioner.py")
        shutil.copy2(temp / "cogs" / "stat_scanner.py", bot_folder / "cogs" / "stat_scanner.py")
        shutil.copy2(temp / "cogs" / "operations.py", bot_folder / "cogs" / "operations.py")
        (bot_folder / "assets").mkdir(exist_ok=True)
        shutil.copy2(temp / "cogs" / "playercard_onboarding.py", bot_folder / "cogs" / "playercard_onboarding.py")
        shutil.copy2(temp / "assets" / "playercard_template.png", bot_folder / "assets" / "playercard_template.png")
        shutil.copy2(temp / "requirements.txt", bot_folder / "requirements.txt")

    after = database_integrity(bot_folder / "globo_sports.db")
    if after != "ok":
        shutil.copy2(backup / "database.py", bot_folder / "database.py")
        shutil.copy2(backup / "bot.py", bot_folder / "bot.py")
        shutil.copy2(backup / "replacements.py", bot_folder / "cogs" / "replacements.py")
        shutil.copy2(backup / "checkin.py", bot_folder / "cogs" / "checkin.py")
        shutil.copy2(backup / "registration.py", bot_folder / "cogs" / "registration.py")
        shutil.copy2(backup / "vision.py", bot_folder / "cogs" / "vision.py")
        shutil.copy2(backup / "brackets.py", bot_folder / "cogs" / "brackets.py")
        shutil.copy2(backup / "commissioner.py", bot_folder / "cogs" / "commissioner.py")
        print("ERROR: Post-install database check failed. Python files were restored.")
        input("Press Enter to close...")
        return 1

    print("\nSUCCESS: Complete Globo Sports operations upgrade installed.")
    print(f"Bot folder: {bot_folder}")
    print(f"Backup folder: {backup}")
    print("Database integrity: ok")
    print("\nNext run: python -m pip install -r requirements.txt")
    print("Then start the bot with: python bot.py")
    input("\nPress Enter after reading this...")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


