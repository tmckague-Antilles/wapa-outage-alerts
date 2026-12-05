# WAPA Outage Watch

Phone alerts when **WAPA Feeder 7A** (St. Thomas) goes down, plus a live page: 7A's status card, today's plan-vs-actual timeline, and the last 7 days with how WAPA's rotation usually plays out (how late it starts, how long past the window power returns, how often "if needed" windows happen). Times when no checks ran are shaded and left out of those averages.

- **Alerts** come through [ntfy](https://ntfy.sh) (the same app and channel as the appliance power alerts).
- **Live page:** https://tmckague-antilles.github.io/wapa-outage-alerts/ (add it to your home screen).
- **Data:** WAPA's public Web Outage Viewer (`http://outageviewer.viwapa.vi:7575/data/outageSummary` and `/outages`), the same feed behind WAPA's outage map, and WAPA's St. Thomas–St. John rotational outage schedule PDF (linked from viwapa.vi > Alerts). St. Croix is left out.

## What you get alerted about

| Alert | Priority | When |
|---|---|---|
| Rotation schedule posted / updated | normal | A WAPA alert email or the schedule PDF changes 7A's windows; lists them, marking "if needed" ones |
| Feeder 7A: scheduled outage at 8 PM | normal | 30 minutes before each 7A window (repo variable `HEADS_UP_MINUTES`, 0 = off) |
| Feeder 7A is DOWN | urgent | WAPA's map shows a whole-feeder record (`Feeder 07A`); says whether it matches the rotation schedule |
| Part of Feeder 7A is out | high | A switch or recloser on 7A is out (e.g. `REC-7A-1B-NSTR`, `TSW-7A-9C…`) |
| Feeder 7A is now fully DOWN | urgent | A partial outage grows into a whole-feeder one |
| Feeder 7A: WAPA estimate | normal | WAPA adds or changes a restoration time |
| Feeder 7A power is back | normal | 7A has been off the map for 2 checks in a row; includes how long it was out |
| Island-wide outage on St. Thomas | urgent | About 80%+ of St. Thomas–St. John customers out, even if 7A isn't listed by name |
| WAPA outage map is not updating / can't be reached | normal | WAPA's map is 45+ minutes old, or 3 checks in a row fail |

Outages WAPA lists only by transformer (`T-T-12345`) can't be tied to a feeder, so a single transformer failure on 7A won't trigger an alert. Rotating outages and feeder trips do.

To watch more feeders, set the repo variable `WATCH_FEEDERS` (Settings > Secrets and variables > Actions > Variables), e.g. `7A,10B`.

## Rotation schedule

**From WAPA's alert emails (fastest).** WAPA ALERT emails (`no-reply@viwapa.vi`) list the rotation as plain text, often hours before the website changes. `apps-script/Code.gs` runs every minute in the Gmail account that gets them, keeps the newest 5 in the repo variable `WAPA_EMAILS` (rotation text only: the footer, which has a personal unsubscribe link, is dropped), and starts a check. `email_schedule.py` reads them. The first window goes on the date the email names ("in effect on Thursday, December 3"); "UPDATE 12 AM" emails name none, so those go on the day whose start time is nearest the send time. A mid-day update replaces that day's windows from its first window on. "IF NEEDED" windows are marked as such.

Install the script: script.google.com > New project > paste `Code.gs` > Project Settings > Script Properties > `GITHUB_TOKEN` = a fine-grained token for this repo with **Actions** and **Variables** set to Read and write > run `setup()` once and allow access.

**From WAPA's PDF (backup).** WAPA replaces one PDF (`/docs/default-source/outage-schedule/sttstj-rotational-outage-schedule-doc.pdf`) whenever the schedule changes. `schedule.py` reads it by layout: each time-window heading starts a column and every "Feeder …" line under it belongs to that window. It skips text that is off the page or covered by a box drawn on top, since WAPA has edited old labels out that way. The PDF is downloaded only when the link on WAPA's Alerts page changes, or at most hourly with an If-Modified-Since check.

The schedule is a plan, not a report: WAPA uses it only when needed, and windows often run late. "DOWN" alerts always come from the live map; the schedule adds heads-ups and context. If WAPA changes the PDF's design and it can't be read, the page says so and map alerts carry on.

## How it runs

`check.py` runs on GitHub Actions. Each run reads WAPA's map (and the schedule every 5 minutes), sends any alerts, saves its state (which feeders are already out, 14 days of history) in the Actions cache, and publishes a fresh `status.json` as the single commit on the `status` branch. The page reads it through GitHub's contents API, which isn't cached, every 2 minutes, and falls back to the raw file if rate-limited. `site/` goes to GitHub Pages only when it changes: deploying Pages every 2 minutes made it stop updating.

GitHub's own schedule (every 10 min) is only a backup, because it often runs hours late. The real trigger is a **cron-job.org** job every 2 minutes:

- URL: `https://api.github.com/repos/tmckague-Antilles/wapa-outage-alerts/actions/workflows/check.yml/dispatches`
- Method: `POST`, body `{"ref":"main"}`
- Headers: `Authorization: Bearer <fine-grained token with Actions: Read and write on this repo>`, `Accept: application/vnd.github+json`, `X-GitHub-Api-Version: 2022-11-28`

Secrets and variables:
- `NTFY_TOPIC` (secret): the ntfy channel name
- `WATCH_FEEDERS` (variable, optional): defaults to `7A`

## Test locally

```bash
pip install -r requirements.txt   # PyMuPDF, for the schedule PDF
DRY_RUN=1 STATE_FILE=/tmp/wapa/state.json SITE_DIR=/tmp/wapa/site python3 check.py
```

`DRY_RUN=1` prints alerts instead of sending them. `FIXTURE=file.json` (with `summary` and `outages` keys) replays saved data.

Feeder areas in `site/places.json` are typed from WAPA's St. Thomas / St. John feeder listing (June 2024). Not an official WAPA service.
