# offcampus-bot

Zero-dependency Python (stdlib only) companion for [`career-ops`](../career-ops) that:

1. **Collects off-campus job leads & hiring emails** (ToS-compliant — no unauthorized LinkedIn scraping/login):
   - **Paste / forward posts or URLs** directly into your Telegram bot (e.g. LinkedIn hiring posts, WhatsApp/Telegram off-campus groups, public career links)
   - **IMAP job-alert inbox** (reads LinkedIn, Naukri, Internshala, Wellfound, Indeed, Unstop, Cutshort, Instahyre, Google job alert emails)
   - **Public job-board APIs** (Remotive & Arbeitnow) + respectful email extraction from public career/contact pages
   - **`career-ops` bridge** (imports `data/scan-history.tsv`, `data/contacts.tsv`, reuses tailored PDFs from `data/pdf-index.tsv`, and sends URL-only roles back to `data/pipeline.md`)
   - **CSV batch import**
2. **Drafts concise, personalized job-request emails** using the **Gemini API** (free tier) with a clean customizable **template fallback**.
3. **Never sends a single email without your Telegram approval.** Every email lead triggers a Telegram message with inline buttons:
   - `✅ Approve & Send`
   - `❌ Reject`
   - `🔄 Redraft`
   - `📄 Full Mail`
   - `🔗 Open Apply Link` (when available)
4. **Sends approved emails via Gmail SMTP** (using an App Password) with your **resume PDF attached**, rate-limiting (`MAX_EMAILS_PER_DAY`), and duplicate/cooldown protection.

---

## Quick Setup (5 minutes)

### 1. Create your config files
From inside `offcampus-bot/`:
```powershell
Copy-Item .env.example .env
Copy-Item config.example.json config.json
```
Edit `config.json` with your real name, skills, links, target keywords, and `resume_path` (e.g. `./resume.pdf`).

### 2. Create your Telegram Bot
1. Open Telegram and message **`@BotFather`** → send `/newbot` → pick a name/username.
2. Copy the bot token into `TELEGRAM_BOT_TOKEN` in `.env`.
3. Open your new bot in Telegram and send **`hi`**.
4. Visit `https://api.telegram.org/bot<YOUR_TOKEN>/getUpdates` in a browser and copy `"chat":{"id": 123456789}` into `TELEGRAM_CHAT_ID` in `.env`.

### 3. Configure Gmail App Password (SMTP + optional IMAP)
1. Enable **2-Step Verification** on your Google Account.
2. Go to **Google Account → Security → App passwords** and create one for `offcampus-bot`.
3. In `.env`, set:
   ```ini
   SMTP_USER=your.email@gmail.com
   SMTP_APP_PASSWORD=xxxx xxxx xxxx xxxx
   IMAP_ENABLED=true
   ```
   *(Test SMTP safely anytime with `python bot.py sendtest` — it only emails yourself.)*

### 4. (Optional) Add your Gemini API key
Set `GEMINI_API_KEY` in `.env` (or it automatically reuses `../career-ops/.env` if already set there). Without a key, clean template drafts work automatically.

---

## Usage

### Run the Telegram bot listener (Accept/Reject buttons + paste-to-add)
```powershell
python bot.py serve
```
With automatic background scans every 60 minutes:
```powershell
python bot.py serve --auto-scan-minutes 60
```

Once running, in your Telegram chat you can:
- **Paste any hiring post** (even with obfuscated emails like `hiring [at] startup [dot] io`) — the bot extracts the email, drafts your application mail, and sends the **Approve & Send / Reject** card.
- `/scan` — scan IMAP alerts, Remotive, Arbeitnow, and `career-ops`
- `/pending` — resend unapproved lead cards
- `/stats` — check counts and daily send limit
- `/sendtest` — verify Gmail SMTP by emailing yourself

### CLI commands
```powershell
python bot.py stats
python bot.py scan --notify                 # Scan sources & push approval cards to Telegram
python bot.py scan --run-career-ops --notify
python bot.py import-csv sample_leads.csv --notify
python bot.py add "Hiring SDE Intern at Acme. Send CV to careers@acme.io" --notify
python bot.py queue
python bot.py approve 1                     # Sends (or DRY_RUN simulates) lead #1
python bot.py reject 2
```

---

## Safe Go-Live Checklist
- `DRY_RUN=true` is enabled by default so tapping **Approve & Send** only simulates sending until you're ready.
- Test with `python bot.py sendtest` to confirm your Gmail App Password works.
- Review a couple of drafted Telegram cards first, then set `DRY_RUN=false` in `.env` and restart `python bot.py serve`.
- Keep `MAX_EMAILS_PER_DAY` conservative (10–20/day) to protect your Gmail reputation and avoid spam flags.

## Notes on LinkedIn & Auto-Apply
- This tool intentionally does **not** log into LinkedIn, bypass anti-bot/CAPTCHA checks, or scrape private/gated pages. Instead, subscribe to LinkedIn/Naukri/Internshala job-alert emails (`IMAP_ENABLED=true`) or copy-paste posts directly into your Telegram bot.
- For roles with only an ATS/portal apply URL (no email), the bot sends a Telegram card with a one-tap **Open Apply Link** button and **Add to career-ops** button so you can review and finish the application safely with `career-ops`.

## Launchpad Radar v2 — India graduate discovery

The bot can now scan directly from public Greenhouse, Lever and Ashby job
board feeds without IMAP or a search API key. The starter watchlist covers 11
companies; edit `sources.ats_boards` in your existing `config.json` to add or
remove companies. A board may stop publishing, so the scan reports per-board
results/errors. It is not an exhaustive list of employers or an eligibility
verification service.

For Mritunjoy's 2027 graduate search, use `config.mritunjoy.example.json`
as a reference. **Do not overwrite your existing config or .env.** Merge
the `targeting`, `sources`, and `cv_tracks` settings you want; check candidate
details and paths to both real CV PDFs. To set up a new installation only,
copy the personalized example to `config.json` and fill in your details.

Optional sources (independent of IMAP):
- `JSEARCH_API_KEY`: OpenWeb Ninja's [JSearch](https://www.openwebninja.com/api/jsearch)
  direct API key. Searches India job listings; the provider may return portal
  or employer links. Access and pricing depend on your provider plan.
- `BRAVE_SEARCH_API_KEY`: [Brave Search API](https://brave.com/search/api/)
  access to indexed public hiring posts and individual Naukri/Indeed links.
  These are **discovery leads only**; open the original post and confirm
  the employer, posting date and eligibility yourself. Index coverage is incomplete.
- Without these keys the public ATS feeds still run. No LinkedIn password,
  browser session, anti-bot bypass or portal scraping is needed. Existing IMAP
  alerts remain optional. Daily query limits are persisted in SQLite by
  IST calendar date (defaults: 3 JSearch, 4 Brave requests); confirm your
  provider's quotas and costs before enabling.

Run a local, non-notifying scan first:

```powershell
python bot.py scan --no-imap --no-career-ops --no-ai
python bot.py top --limit 15
```

Once you've reviewed the output, `python bot.py serve --auto-scan-minutes 60`
runs periodic scans while the process stays up. Telegram `/top` lists ranked
open leads. Each new lead includes a heuristic fit score, experience/location
signals, matching skills and a suggested CV track. `targeting.minimum_fit_score`
filters automatic discovery (not manually pasted leads), and
`targeting.experience_years` and `include_internships` control early-career scoring.
Fit is **not a hiring or eligibility probability**: titles and experience wording
can be ambiguous, including 2027 graduation requirements. Existing rows are
preserved, but are not retroactively rescored.

Tracking parameters are removed for duplicate URL detection while job ID query
parameters are retained. ATS and indexed search results are URL-only by default;
the bot never automatically applies to them. Email drafts still require a
separate approval. SQLite schema migration is automatic; back up the existing
database before upgrading. A send claim rejects stale/duplicate approval buttons.
A lead left in `SENDING` after an interruption requires manual reconciliation
(check the sent mailbox; do not blindly resend). Keep `DRY_RUN=true` until
you have reviewed the configuration and attachments.

Run regression tests with `python -m unittest test_smoke test_radar -v`.
The application-assistant browser integration tests additionally need a
Playwright browser installation.
