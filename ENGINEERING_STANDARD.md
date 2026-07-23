# Globo Sports Engineering Standard

This project uses AI-assisted development, but correctness, data preservation,
security, and staff control take priority over speed.

## 1. Plan before changing code

Every material change starts with:

- the intended player or staff outcome;
- the files, commands, database tables, and Discord panels affected;
- compatibility risks for the current event and existing data;
- a rollback plan;
- a proportional regression-test plan.

Large requests are divided into independently testable modules. Existing
working behavior is preserved unless a replacement is explicitly approved.

## 2. Keep the technical design controlled

- Python, discord.py, SQLite, and the existing cog architecture remain the
  default stack.
- Add a dependency only when the standard library and current dependencies
  cannot safely provide the capability.
- Keep cogs focused and keep shared policy in central helpers.
- Avoid duplicate commands, panels, tables, timers, and sources of truth.
- Prefer deterministic processing. AI extraction must remain reviewable.

## 3. Security and privacy are mandatory

- Never place Discord tokens, API keys, passwords, or webhook secrets in
  source code.
- Secrets belong in `.env` or the hosting environment.
- Staff-only actions use central permission checks.
- Public buttons must verify the acting user and the target record.
- User-facing previews are ephemeral when they contain private profile or
  operational information.
- Image/OCR results cannot become official statistics without the configured
  approval workflow.

## 4. Preserve data

- Back up the live SQLite database before migrations or releases.
- Verify `PRAGMA integrity_check` before and after installation.
- Use ordered, idempotent migrations recorded in `schema_migrations`.
- Never replace the live database with an empty generated database.
- Legacy records must be migrated or grandfathered, not silently discarded.
- Destructive Discord operations must identify the exact message or channel
  and provide a safe failure path.

## 5. Keep context current

When behavior changes, update the relevant:

- command inventory;
- database schema notes;
- production runbook;
- onboarding or staff instructions;
- regression tests.

Code comments should explain non-obvious policy and failure handling, not
repeat straightforward syntax.

## 6. Debug the cause, not the symptom

Before patching:

- confirm the exact live folder and database;
- identify the running process and loaded version;
- reproduce the failure;
- inspect logs and stored records;
- distinguish stale Discord UI, stale processes, incorrect ownership links,
  missing permissions, and actual code defects.

Do not stack speculative fixes. Verify each correction against the original
failure.

## 7. Version and release deliberately

- Every distributable update has a unique version.
- Release packages include only tested source and required assets.
- Installers create a timestamped backup and verify database integrity.
- A release is not complete until every Python file compiles, every cog loads,
  required commands register, migrations are repeatable, and regression tests
  pass.

## 8. Test by default

Minimum release gates:

1. Compile every Python file.
2. Load and unload every configured cog.
3. Verify the baseline and newly required slash commands.
4. Check for duplicate command registrations.
5. Run migrations twice against a legacy fixture.
6. Confirm legacy rows remain unchanged.
7. Create and restore an online database backup.
8. Run a source scan for embedded tokens and webhook secrets.
9. Perform targeted tests for the changed workflow.
10. Rehearse high-risk event operations privately before production use.

## 9. Use AI within clear boundaries

AI may:

- propose implementation plans;
- generate scoped code;
- classify or extract screenshot information;
- help analyze logs and test failures;
- draft documentation and staff workflows.

AI may not independently:

- publish official scores or statistics without configured approval;
- delete or reassign player data without exact ownership checks;
- bypass permissions;
- expose secrets;
- claim production readiness based only on generated code.

Staff approval remains the final authority for official match, card, roster,
disciplinary, and competition decisions.

