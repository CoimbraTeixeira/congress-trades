"""Tests for who build_watchlist.py chooses to watch.

Run with: python3 -m unittest discover -s tests
"""

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import build_watchlist  # noqa: E402


def member(rank: int, days_since_filing: int | None = 10) -> dict:
    """The member at this rank on a board where alpha falls by one per place."""
    filed = None
    if days_since_filing is not None:
        filed = (datetime.now(timezone.utc)
                 - timedelta(days=days_since_filing)).date().isoformat()
    return {"member": f"M{rank}", "member_key": [f"m{rank}", "XX01"], "first": "",
            "last": f"M{rank}", "state_dist": "XX01", "ranked": True,
            "return_pct_estimate": 100.0 - rank, "alpha_pct_estimate": 100.0 - rank,
            "last_filed": filed}


class BuildWatchlistTest(unittest.TestCase):
    def build(self, members, watched=None, argv=()):
        with tempfile.TemporaryDirectory() as directory:
            board, out = Path(directory) / "board.json", Path(directory) / "watch.json"
            board.write_text(json.dumps({"generated_at": "x", "members": members}))
            if watched is not None:
                out.write_text(json.dumps(
                    {"members": [r if isinstance(r, dict) else {"member_key": [f"m{r}", "XX01"]}
                                 for r in watched]}))
            with mock.patch.multiple(build_watchlist, LEADERBOARD_PATH=board,
                                     WATCHLIST_PATH=out,
                                     record_success=mock.Mock()), \
                    mock.patch.object(sys, "argv", ["build_watchlist.py", *argv]):
                build_watchlist.main()
            return [int(m["last"][1:]) for m in json.loads(out.read_text())["members"]]

    def test_first_build_is_the_plain_top_ten(self):
        self.assertEqual(self.build([member(r) for r in range(1, 21)]), list(range(1, 11)))

    def test_watched_members_stay_through_rank_fifteen_only(self):
        # 12 and 15 slipped but stay; 16 is out; 11 was never watched, so does not join.
        self.assertEqual(self.build([member(r) for r in range(1, 21)], [1, 12, 15, 16]),
                         [*range(1, 11), 12, 15])

    def test_a_watched_member_keeps_their_place_across_a_district_change(self):
        members = [member(r) for r in range(1, 21)]
        members[11].update(member_key=["m12", "XX09"], first="Lloyd")
        old = {"member_key": ["m12", "XX01"], "first": "Lloyd"}
        self.assertIn(12, self.build(members, [old]))

    def test_inactive_members_free_their_slot_even_if_watched(self):
        members = [member(r) for r in range(1, 21)]
        members[0], members[1] = member(1, 400), member(2, None)
        self.assertEqual(self.build(members, [1, 2]), list(range(3, 13)))

    def test_thresholds_are_configurable(self):
        members = [member(r, 20) for r in range(1, 6)]
        self.assertEqual(self.build(members, [3, 4], ["--top", "2", "--keep-rank", "3"]),
                         [1, 2, 3])
        with self.assertRaises(SystemExit):
            self.build(members, argv=["--active-days", "10"])

    def test_leaderboard_from_an_older_build_is_refused(self):
        old = member(1)
        del old["last_filed"]
        with self.assertRaisesRegex(SystemExit, "Regenerate"):
            self.build([old])


if __name__ == "__main__":
    unittest.main()
