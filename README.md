# Vagas-bot

A bot that runs 24/7 on my PC, watches 8 job boards for **IT internships** (Rio de Janeiro or remote,
posted in the last 24 hours) and sends me an e-mail as soon as a new one shows up, with a match score
and which version of my résumé to send.

I built it because good internship postings fill up in the first few hours, and checking 8 sites by hand
every day doesn't work.

## What it does

```
every ~3 min:  fetch sources ──► filter ──► dedupe (SQLite) ──► score ──► e-mail (Gmail SMTP)
```

| Step | How |
|---|---|
| **Fetch** | Gupy (JSON API), LinkedIn (public guest search), Vagas.com, InfoJobs, Remotar (API), GitHub job repos, Mais Empregos, Casa do Dev |
| **Filter** | Title must say internship + an IT keyword; location must be RJ or remote; posted in the last 24 h |
| **Dedupe** | Every job is stored in `vagas.db` (SQLite), so each one is sent only once |
| **Score** | 0-100 based on keywords from three résumé profiles (Support, DevOps, Data) + bonus for remote or nearby cities |
| **Notify** | One HTML e-mail per round, sorted by score |

## Usage

```bash
pip install -r requirements.txt
cp config.env.example config.env && chmod 600 config.env   # fill in the Gmail app password

python3 bot.py --dry-run      # one round, prints to the terminal, sends nothing
python3 bot.py --test-email   # checks the SMTP setup
python3 bot.py                # runs forever

# as a service that survives reboots
cp vagas-bot.service ~/.config/systemd/user/
systemctl --user enable --now vagas-bot
loginctl enable-linger "$USER"
```

## Problems I hit (and how they were solved)

Fetching pages was the easy part. Most of the work was making the alerts **trustworthy**: every fix below
started from a wrong or missing alert that I noticed in my inbox.

### 1. LinkedIn blocked most requests (HTTP 429)
- **Symptom:** on the first day, LinkedIn jobs almost never showed up. The log had 2 successful rounds out of 17.
- **Cause:** LinkedIn's public search answers `429 Too Many Requests` to about 1 in 3 requests, and my code
  treated a single 429 as "this source is down" and skipped all of LinkedIn for that round.
- **Fix:** each search is retried up to 4 times with a growing random wait (8-15 s, then double, triple...).
  The searches rotate, 6 per round, every 4 minutes, and LinkedIn only counts as failed if *all* 6 fail.
- **Lesson:** handle errors per request, not per source, and be polite to the server (random delays, fewer requests).

### 2. Old jobs arriving as "posted today"
- **Symptom:** I got alerts for jobs that, when opened, had been online for weeks.
- **Cause:** Vagas.com shows "today" in the listing when a company **renews** an old posting.
- **Fix:** for Vagas.com, the bot opens the job page once and reads the real `datePosted` from the page's
  JSON-LD (structured data). If it is older than 24 h, the job is skipped. The result is cached so each page is opened only once.
- **Lesson:** the listing page and the detail page can disagree. Trust the most specific source.

### 3. On-site jobs labeled as remote
- **Symptom:** an alert said "Remote" for an internship that was on-site in Recife (another state).
- **Cause:** jobs from LinkedIn's "remote" search were all marked as remote without checking, and LinkedIn's
  filter sometimes returns on-site jobs.
- **Fix:** if a LinkedIn job came from the remote search and neither the title nor the location says remote, the bot
  opens the job page and only keeps it as remote if the description says *remoto*, *home office* or *100% online*
  (and not *híbrido*). Otherwise it is dropped, unless it is in Rio de Janeiro.
- **Lesson:** a filter you don't control is a hint, not a fact.

### 4. Non-IT jobs passing the IT filter
- **Symptom:** alerts for "Estágio em Desenvolvimento de Embalagens" (packaging), "Redes Sociais" (social media)
  and "Estágio Administrativo (foco em dados)" (an office job).
- **Cause:** the filter looked for IT words in the title, and *desenvolvimento*, *redes* and *dados* also appear in other fields.
- **Fix:** three layers of regex: an IT keyword list, a deny-list of other areas (marketing, legal, HR, packaging,
  administrative...) and a "strong IT" list. A title from another area only passes if it also has a strong IT term
  (*TI*, *software*, *desenvolvedor*...); *dados* or *BI* alone is not enough. Generic titles like "Estágio" are
  decided by the job description instead.
- **Lesson:** every keyword filter has false positives. Keep real examples and test new rules against them.

### 5. Sites that block scripts
- **Symptom:** Indeed answered `403 Forbidden` to every request.
- **Decision:** Indeed is not used. I didn't try to bypass the block.

### 6. A source breaking silently
- **Problem:** if a site changes its layout, the bot would just find 0 jobs, which looks the same as "no new jobs".
- **Fix:** errors are counted per source, and after 10 failures in a row the bot sends me an e-mail saying which
  source is failing. The other sources keep working.

## How it was built

I built this with an AI coding assistant (Claude Code). I defined what I needed (which sites, which filters,
what counts as IT for me), tested it against real postings every day, and reported each wrong result.
Each bug fix listed above started from a bad alert I noticed. I read and run the code, and I keep it running
on my machine.

## Stack

Python 3 · requests · BeautifulSoup · SQLite · smtplib (Gmail app password) · systemd user service
