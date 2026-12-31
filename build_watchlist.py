#!/usr/bin/env python3
"""Choose who to watch from leaderboard.json and write them to watchlist.json.

A member joins on reaching the top N and stays until they fall below --keep-rank. Ranks
around the cutoff swap places on a day's price moves, and every swap costs alerts: the
one who leaves goes unwatched and the one who returns has their older filings baselined
away. So the list holds between N and --keep-rank members.

Only members with a PTR in the last --active-days are considered. A strong record from
someone who has stopped filing (or left the House) can never produce an alert, and
would hold a slot until their trades aged out of the performance window.

Identity is carried through as the `member_key` build_leaderboard.py records -- the
normalized (surname, district) pair that survives the index spelling a filer's name
differently from one archive to the next -- so watchlist_monitor.py can match future
index rows directly, with no round-trip through a formatted display name.

Ranked on alpha by default rather than raw return: in a rising market the raw figure
promotes whoever held the most beta, which is the opposite of what a watchlist is for.
--rank-by return restores the old behaviour.
"""

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone

from house_disclosures import MemberKeys
from job_health import record_success
from monitor_common import LEADERBOARD_PATH, WATCHLIST_PATH, write_json

DEFAULT_ACTIVE_DAYS = 365
# How far past --top a watched member may slip before being dropped, unless --keep-rank.
KEEP_MARGIN = 5


def choose_members(ranked: list[dict], watched: set[tuple], top: int,
                   keep_rank: int) -> list[dict]:
    """The best `top`, plus anyone already watched who is still within `keep_rank`.
    `ranked` is best first, and so is the result."""
    return [m for rank, m in enumerate(ranked, start=1)
            if rank <= top or (rank <= keep_rank and tuple(m["member_key"]) in watched)]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--top", type=int, default=10, help="Rank at which a member joins the watchlist (default 10)")
    parser.add_argument("--keep-rank", type=int, default=None,
                        help=f"Rank a watched member may slip to before being dropped "
                             f"(default --top + {KEEP_MARGIN})")
    parser.add_argument("--active-days", type=int, default=DEFAULT_ACTIVE_DAYS,
                        help=f"Skip members with no PTR in this many days "
                             f"(default {DEFAULT_ACTIVE_DAYS})")
    parser.add_argument("--rank-by", choices=("alpha", "return"), default="alpha",
                        help="Rank by estimated alpha against the benchmark (default) "
                             "or by raw estimated return")
    args = parser.parse_args()
    keep_rank = args.top + KEEP_MARGIN if args.keep_rank is None else args.keep_rank
    if keep_rank < args.top:
        parser.error("--keep-rank cannot be better than --top")

    if not LEADERBOARD_PATH.exists():
        sys.exit(f"Missing {LEADERBOARD_PATH} -- run build_leaderboard.py first")
    leaderboard = json.loads(LEADERBOARD_PATH.read_text())

    ranked = [m for m in leaderboard["members"] if m.get("ranked")]
    if not ranked:
        sys.exit("No ranked members in the leaderboard -- nothing to watch. "
                 "Lower --min-invested/--min-trades in build_leaderboard.py.")
    missing = [m["member"] for m in ranked if not m.get("member_key") or "last_filed" not in m]
    if missing:
        sys.exit(f"Leaderboard entries lack identity keys or filing dates: {missing}. "
                 f"Regenerate leaderboard.json with the current build_leaderboard.py.")
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=args.active_days)).date().isoformat()
    active = [m for m in ranked if (m["last_filed"] or "") >= cutoff]
    if not active:
        sys.exit(f"No ranked member has filed in the last {args.active_days} days -- "
                 f"nothing to watch. Raise --active-days.")

    # A member whose lots the benchmark could not price has no alpha; rank them on raw
    # return rather than dropping them off the board entirely.
    def rank_key(m):
        if args.rank_by == "alpha" and m.get("alpha_pct_estimate") is not None:
            return m["alpha_pct_estimate"]
        return m["return_pct_estimate"]

    watched = set()
    if WATCHLIST_PATH.exists():
        # Resolved, so a member whose district number changed keeps their place.
        keys = MemberKeys(ranked)
        watched = {keys.find_key(tuple(m["member_key"]), m.get("first", ""))
                   for m in json.loads(WATCHLIST_PATH.read_text())["members"]
                   if m.get("member_key")}
    top = choose_members(sorted(active, key=rank_key, reverse=True), watched,
                         args.top, keep_rank)

    # Atomic: tomorrow's build reads this file back to know who is already watched.
    write_json(WATCHLIST_PATH, {
        "generated_at": now.isoformat(),
        "source_leaderboard_generated_at": leaderboard["generated_at"],
        "rank_by": args.rank_by,
        "benchmark_ticker": leaderboard.get("benchmark_ticker"),
        "members": [
            {
                "member": m["member"],
                "member_key": m["member_key"],
                "last": m["last"],
                "first": m["first"],
                "state_dist": m["state_dist"],
                "return_pct_estimate": m["return_pct_estimate"],
                "alpha_pct_estimate": m.get("alpha_pct_estimate"),
                "benchmark_return_pct_estimate": m.get("benchmark_return_pct_estimate"),
            }
            for m in top
        ],
    })
    print(f"Wrote {len(top)} member(s) to {WATCHLIST_PATH}, ranked by {args.rank_by} "
          f"(of {len(active)} active and {len(ranked)} ranked, {len(leaderboard['members'])} total)")
    record_success("build_watchlist")


if __name__ == "__main__":
    main()
