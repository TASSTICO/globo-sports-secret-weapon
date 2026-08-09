# Globo Sports Dev Team Roadmap — Release Record

Date: August 9, 2026

## Player promise

1. Create one permanent Player Card.
2. Join an event or issue/receive a ladder challenge.
3. Follow one next-action prompt at a time.
4. Play and upload screenshots.
5. Let the bot prepare the record while staff approves competitive consequences.

## Completed release phases

### Canonical production and data safety

- One Git-backed canonical source branch: `agent/roadmap-completion`.
- Source, runtime, database, schema and revision print at startup.
- `.env`, lock and log paths are source-anchored.
- The production SQLite database remains external and is never copied over by deployment.
- Migration 56 adds the 8-team snake draft without replacing existing competition data.
- Migration rehearsal upgrades a verified backup and checks integrity and foreign keys.
- Shared serialized transactions protect draft, event, replacement and projection writes.
- Online SQLite backups are verified before consequential commissioner operations.

### Ladder journey

- Public Challenge Center is reduced to Start Challenge, My Next Step and My Live Card.
- Defender responds and supplies times; challenger locks kickoff before squads open.
- Captains pick squads only after kickoff is known.
- Challenger teammates must be lower-ranked or unranked; defender teammates have no rank ceiling.
- Teammate consent, replacement, expiry, Clubhouse support, check-in and no-show paths are persisted.
- Accepted teammates are not asked to reconfirm when another slot changes.
- Two or three unique screenshots form one Best-of-3 evidence package.
- Captains, accepted starters and staff can submit evidence once kickoff is locked.
- Approval, reversal, rank movement, role reconciliation, statistics and recap are idempotent.

### Event operating system

- Snake draft truth is fixed at 8 teams × 5 rostered players = 40 league spots.
- Signups are unlimited; undrafted players become the substitute pool after the draft.
- Linked legacy Player Cards count as valid while metadata is backfilled.
- Signup buttons repair stale event references and captain applications repair the player-pool row.
- The public signup tracker shows all members across safe embed fields with a full-list control.
- Screenshot intake has duplicate hashes, bounded concurrency, unknown-player review and immutable ledgers.
- Live Match Center is empty when no match is live and reuses its canonical board.
- Event Calendar recovers its canonical message instead of reposting on restart.

### Player identity and rewards

- Career, ladder, Top 25, trophies and badges use persistent database records.
- Badge unlocks are idempotent, reversible and privately explain the exact earned reason.
- Rare-or-higher public announcements remain separate from private receipts.
- Fill-ins and replacements remain eligible for approved statistics and badge evaluation.
- Existing published Player Cards remain eligible even before structured metadata is backfilled.

### Reliability and scale controls

- Discord poll edits are debounced and one voter owns one active vote.
- Screenshot work is bounded with a semaphore and duplicate content hashes.
- Reconnect-safe publishers recover stored messages and skip unnecessary new posts.
- Launcher uses exponential restart backoff and a crash-loop circuit breaker.
- 123 automated tests cover transactions, migrations, draft signup, six-player rehearsal,
  evidence, badges, role movement, archives, presentation and workflow release gates.
- Runtime source has a permanent no-mojibake regression check.

## Final operating rule

Normal players use buttons and screenshots. Staff handle only exceptions and approve
consequential results. Historical evidence is preserved; public competition surfaces stay
clean and current.
