GLOBO SPORTS BOT v10 — CLEAN REBUILD

Core workflow:
1. Create .env from .env.example.
2. Install requirements.
3. Run python bot.py.
4. /setup scan-roles
5. /settings set-channel and /settings set-role
6. /event create
7. /team create-six
8. /team add-five or /team add-names
9. /team captain
10. /team publish
11. /event open
12. /registration post
13. /checkin post
14. /match generate-round-robin
15. /match schedule
16. /match report
17. /match approve
18. /match standings
19. /stats set
20. /stats calculate-placement
21. /stats placement

Bulk roster commands:
- /team create-six
- /team add-five
- /team add-names
- /team link-five

Official placement scoring:
Goal +3
Assist +2
Interception +1
Save +1
Win +2
MVP +2

Placement tiers:
1st team #1–#5
2nd team #6–#10
3rd team #11–#15
4th team #16–#20
5th team #21–#25
6th team Unranked



SECRET WEAPON v11 CONSOLIDATED FEATURES

PLAYER INTELLIGENCE
/player register-card
/player lookup
/player search
/player eligibility

COMPETITION OPERATIONS
/event create/list/open/close
/team create/create-six/list/add-five/add-names/link-five/captain/remove/lock/publish
/registration post/report
/checkin post/report
/match generate-round-robin/schedule/report/approve/standings
/stats set/leaderboard/calculate-placement/placement
/top25 challenge/accept/complete

FRANCHISE SYSTEMS
/availability set/report
/trophy award/showcase
/draft start/pick/status
/commissioner dashboard/backup
/admin health/audit

This build intentionally does not scrape images with OCR. Player-card art is linked by URL, while Discord roles and the database are the operational source of truth.


V11.1 ROLE RECOGNITION FIX

This patch recognizes Globo's stylized role names, including:
- POSITION • GK / DEFENDER / MIDFIELDER / FORWARD
- PLAYSTYLE • SNIPER and the full Playstyle set
- EGO • FREE / RESTRICTED / WORLD / SELF
- PRIMARY STRENGTH • GOALKEEPING and the full Strength set

Commands:
- /setup scan-roles
- /setup diagnose-roles
- /setup map-role
- /setup role-report
- /player eligibility
- /player lookup

/player lookup now also reads the member's live Discord roles directly as
a fallback, so a profile can display roles even if role scanning has not yet
been run successfully.


V12 GLOBO VISION
- Watches the configured player-card channel.
- Visually reads card images with the OpenAI Responses API.
- Extracts Rematch name, Position, Playstyle, Ego, Primary Strength, and Rank.
- Compares card data to live Discord roles.
- Auto-links high-confidence matching cards.
- Sends uncertain or mismatched cards to a staff review channel.
- Scans historical player-card messages.
- Keeps all prior tournament, player, stats, ladder, draft, availability,
  trophy, commissioner, role, and profile systems.

.env:
OPENAI_API_KEY=your_key
OPENAI_VISION_MODEL=gpt-5.6

Commands:
/vision configure
/vision status
/vision scan-history


V12.1 GEMINI-LINK MIGRATION FIX
- Scans direct attachments, Discord embed images, thumbnails, and pasted URLs.
- Includes bot-authored and webhook-authored card posts.
- Resolves owners from mentions, human authors, stored Rematch names, or exact
  Discord username/display-name matches.
- Unresolved cards remain in the review queue instead of being discarded.
- /vision assign-owner manually links an unresolved Scan ID to a member.
- Existing 50+ Gemini-linked cards can be indexed with:
  /vision scan-history limit:500


V12.2 HOTFIX
- Fixed the /vision assign-owner command being loaded outside VisionCog.
- Resolves: NameError: name 'vision' is not defined.
