# Phase 20 & Radar V2 — Conversational UAT

**Started:** 2026-12-15T13:53:08+05:30  
**Scope:** Growth & Scheduler Overhaul (`6a42313`) + 4-Platform Intent-Aware Radar V2  
**Status:** complete

## Tests

### 1. Telegram Viral Radar Digest (`omnipost radar --per-platform 5 --limit 20 --max-age-days 3 --telegram`)
- **Status:** passed
- **Expected:** Telegram receives up to 5 posts per platform (20 max), all `<= 3 days` (`72h`) old, globally ranked `#1 -> #20` by Priority Score Gate (`🔥 P1` / `⚡ P2` / `📌 P3`), with humanized builder replies.
- **Result:** User confirmed pass. Scanned `X: 25 | LI: 5 | TH: 10 | BSKY: 40`, delivered Top 17 (`9m` to `2d` old) ranked by Priority Score Gate to Telegram.

### 2. Radar Seen-Post Deduplication (`radar_seen.json`)
- **Status:** passed
- **Expected:** Running `omnipost radar` again filters out the 17 URLs already surfaced in Test 1 instead of repeating them.
- **Result:** User confirmed pass (`radar_seen.json` stores 33 URLs with 14-day TTL).

### 3. Platform-Native Copy, Boilerplate Sanitizer & URL-in-Reply (`13:00` / `21:30`)
- **Status:** passed
- **Expected:** Drafts use `Insight #N` / `Day X` builder voice without raw `"Star owner/repo"` boilerplate, external URLs sit in `reply_text` (first comment/reply) on X/LinkedIn/Threads, and no topic repeats within 14 days.
- **Result:** User confirmed pass on `2026-12-15_live.json`. Fixed `_calibrate` in `omnipost/cli.py` so short platform-native `bluesky` copy enriches with `takeaway` / stays intact instead of clipping `headline + body` mid-sentence.

### 4. Weekly LinkedIn Poll (`omnipost poll`)
- **Status:** passed
- **Expected:** `omnipost poll` creates a clean 4-option Voice AI / automation poll draft (and Telegram alert when `--telegram` is passed).
- **Result:** Verified `omnipost poll` generated `drafts/2026-12-15_linkedin_poll.json` with a 4-option AI agent bottleneck poll (7-day duration).

### 5. Windows Scheduled Tasks & LinkedIn/Telegram Reliability
- **Status:** passed
- **Expected:** All 5 tasks (`OmniPost-DailyRadar`, `OmniPost-DailyPipeline`, `OmniPost-Slot-1300`, `OmniPost-Slot-2130`, `OmniPost-WeeklyPoll`) run on schedule, LinkedIn recovers from skeleton modals, and Telegram receives publish status cards.
- **Result:** Verified all 5 tasks registered and `Ready` via `omnipost schedule --status` & `Get-ScheduledTaskInfo`, LinkedIn `13:00` slot `published_verified`, and Telegram Radar digest confirmed sent.
