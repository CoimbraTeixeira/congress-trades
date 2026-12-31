"""Notice when a scheduled job stops succeeding.

Each job stamps its last success here, and the two hourly monitors check every stamp
before doing their own work. Checking first, and from two separate jobs, is what lets a
job that crashes on every run still be reported: by itself at the start of the next run,
or by its sibling. The one thing this cannot see is a machine that is off or offline;
that is reported by the first run after it comes back.
"""

import json
import sys
from datetime import datetime, timedelta, timezone

import requests

from monitor_common import STATE_DIR, log, parse_iso, send_discord_message, write_json

HEALTH_DIR = STATE_DIR / "health"

# Hours without a success before a job is reported: a few missed polls for the hourly
# monitors, and one missed run plus slack for the daily jobs.
MAX_AGE_HOURS = {
    "congress_monitor": 6,
    "watchlist_monitor": 6,
    "daily_summary": 30,
    "build_leaderboard": 30,
    "build_watchlist": 30,
    "build_search_index": 30,
}


def record_success(job: str) -> None:
    write_json(HEALTH_DIR / f"{job}.json",
               {"last_success": datetime.now(timezone.utc).isoformat(), "reported": False})


def stale_jobs(now: datetime) -> dict[str, datetime]:
    """Overdue jobs not yet reported, with their last success. A job with no stamp has
    never run here (the search index is optional), so there is nothing to be late."""
    stale = {}
    for job, hours in MAX_AGE_HOURS.items():
        try:
            stamp = json.loads((HEALTH_DIR / f"{job}.json").read_text())
            last, reported = parse_iso(stamp["last_success"]), stamp["reported"]
        except FileNotFoundError:
            continue
        except (ValueError, KeyError, TypeError) as exc:
            # The next success rewrites it; alerts must not wait on a health file.
            print(f"Unreadable health stamp for {job}: {exc}", file=sys.stderr)
            continue
        if last and not reported and now - last > timedelta(hours=hours):
            stale[job] = last
    return stale


def report_stale_jobs(webhook_url: str) -> None:
    """Post one message naming every newly overdue job. Each is reported once per outage:
    its next success re-arms it."""
    now = datetime.now(timezone.utc)
    stale = stale_jobs(now)
    if not stale:
        return
    lines = ["⚠️ **congress-trades: scheduled jobs are overdue**"]
    lines += [f"`{job}` last succeeded {(now - last).total_seconds() / 3600:.0f}h ago "
              f"({last:%Y-%m-%d %H:%M} UTC)" for job, last in stale.items()]
    lines.append("_Alerts may be late or missing. If the machine was off, this clears "
                 "itself as each job runs; otherwise check the job's log._")
    try:
        send_discord_message(webhook_url, "\n".join(lines))
    except requests.RequestException as exc:
        print(f"Failed to report overdue jobs: {exc}", file=sys.stderr)
        return  # not marked, so the next run tries again
    for job, last in stale.items():
        write_json(HEALTH_DIR / f"{job}.json",
                   {"last_success": last.isoformat(), "reported": True})
    log(f"Reported overdue job(s): {', '.join(stale)}.")
