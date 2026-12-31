"""Regression tests for the scoring engine -- the only code here that produces numbers.

Run with: python3 -m unittest discover -s tests

The parser has had tests since the beginning; the FIFO matcher and the price lookup that
turn its output into a ranking had none, which is how a pre-window trade came to be
priced at the first close of the filing year for 23% of matched lots. These cover the
lookup's boundaries, the matching arithmetic, and the benchmark comparison.
"""

import json
import sys
import tempfile
import unittest
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import build_leaderboard  # noqa: E402

from build_leaderboard import (  # noqa: E402
    BENCHMARK_TICKER,
    PRICE_WINDOW_RUN_IN_DAYS,
    PriceBook,
    activity_metrics,
    collect_transactions,
    in_performance_window,
    price_window_start,
    score_member,
)
from house_disclosures import (  # noqa: E402
    performance_index_years,
    performance_window_start,
)


def series(points: dict[str, float]) -> pd.Series:
    """A close series from {"YYYY-MM-DD": close}."""
    index = pd.to_datetime(sorted(points))
    return pd.Series([points[d.strftime("%Y-%m-%d")] for d in index], index=index)


def price_book(**series_by_ticker: pd.Series) -> PriceBook:
    """A PriceBook over canned series, bypassing the network fetch in __init__."""
    book = PriceBook.__new__(PriceBook)
    book._closes = {PriceBook.yahoo_symbol(t): s for t, s in series_by_ticker.items()}
    return book


def txn(ticker: str, kind: str, date: str, midpoint: int) -> dict:
    """A parsed transaction. The disclosed amount is a range whose midpoint is the
    figure the scorer uses, so it is stated here as the range a filing would print."""
    low, high = midpoint // 2, midpoint + midpoint // 2
    return {
        "ticker": ticker,
        "type": kind,
        "txn_date": date,
        "amount": f"${low:,} - ${high:,}",
    }


class PriceLookup(unittest.TestCase):
    def setUp(self):
        self.prices = price_book(AAA=series({
            "2026-01-02": 100.0,
            "2026-01-05": 110.0,
            "2026-01-06": 120.0,
        }))

    def test_close_on_a_trading_day(self):
        self.assertEqual(self.prices.on("AAA", "01/05/2026"), 110.0)

    def test_non_trading_day_rolls_forward_to_the_next_close(self):
        # 01/03 and 01/04 are a weekend; the next close is the Monday.
        self.assertEqual(self.prices.on("AAA", "01/03/2026"), 110.0)

    def test_date_before_the_window_is_unpriced_rather_than_clamped(self):
        """The regression this suite exists for.

        searchsorted answers a pre-window date with position 0, so a 2025 trade used to
        come back priced at the first close of 2026 -- silently wrong rather than
        missing, and wrong in a consistent direction."""
        self.assertIsNone(self.prices.on("AAA", "02/07/2025"))
        self.assertNotEqual(self.prices.on("AAA", "02/07/2025"), 100.0)

    def test_date_after_the_window_is_unpriced(self):
        self.assertIsNone(self.prices.on("AAA", "01/07/2027"))

    def test_unknown_ticker_is_unpriced(self):
        self.assertIsNone(self.prices.on("ZZZ", "01/05/2026"))

    def test_unparseable_date_is_unpriced(self):
        self.assertIsNone(self.prices.on("AAA", "not a date"))

    def test_class_shares_use_the_yahoo_symbol(self):
        prices = price_book(**{"BRK-B": series({"2026-01-02": 400.0})})
        self.assertEqual(prices.on("BRK.B", "01/02/2026"), 400.0)
        self.assertIn("BRK.B", prices)

    def test_latest_is_the_final_close(self):
        self.assertEqual(self.prices.latest("AAA"), 120.0)


class PerformanceWindow(unittest.TestCase):
    """Scope is a trailing window on the TRANSACTION date. The archives are fetched by
    filing year and reach years further back than the window they are read for, so this
    filter is the only thing that makes "the last 3 years" mean what it says."""

    NOW = datetime(2026, 9, 14, 11, 30, tzinfo=timezone.utc)
    START = datetime(2023, 9, 14)
    END = datetime(2026, 9, 14)

    def test_window_starts_that_many_years_back_to_the_day(self):
        self.assertEqual(performance_window_start(self.NOW, 3), self.START)

    def test_leap_day_start_lands_in_a_non_leap_year(self):
        self.assertEqual(
            performance_window_start(datetime(2024, 2, 29, tzinfo=timezone.utc), 3),
            datetime(2021, 2, 28))

    def test_every_archive_that_can_hold_an_in_window_trade_is_read(self):
        # A trade from Oct 2023 was filed in 2023, so the 2023 archive is in scope even
        # though the window opens partway through it.
        self.assertEqual(performance_index_years(self.NOW, 3), [2026, 2025, 2024, 2023])

    def test_a_prior_year_trade_disclosed_late_is_still_scored(self):
        # The 45-day deadline alone puts December trades in the next year's archive.
        self.assertTrue(in_performance_window(
            txn("AAA", "Purchase", "12/20/2023", 10_000), self.START, self.END))

    def test_a_trade_older_than_the_window_is_dropped(self):
        self.assertFalse(in_performance_window(
            txn("AAA", "Purchase", "06/30/2023", 10_000), self.START, self.END))

    def test_a_misparsed_ancient_date_is_dropped_rather_than_priced(self):
        self.assertFalse(in_performance_window(
            txn("AAA", "Purchase", "01/01/1900", 10_000), self.START, self.END))

    def test_an_unreadable_date_is_dropped(self):
        self.assertFalse(in_performance_window(
            txn("AAA", "Purchase", "garbage", 10_000), self.START, self.END))

    def test_a_future_date_is_dropped(self):
        self.assertFalse(in_performance_window(
            txn("AAA", "Purchase", "01/04/2027", 10_000), self.START, self.END))


class PriceWindow(unittest.TestCase):
    WINDOW_START = datetime(2023, 9, 14)

    def test_opens_before_the_window_start_so_its_oldest_trade_prices(self):
        start = datetime.fromisoformat(price_window_start(
            [txn("AAA", "Purchase", "09/14/2023", 10_000)], self.WINDOW_START))
        self.assertLess(start, self.WINDOW_START)
        self.assertLessEqual((self.WINDOW_START - start).days, PRICE_WINDOW_RUN_IN_DAYS)

    def test_run_in_covers_a_trade_dated_on_a_non_trading_day(self):
        """on() rolls forward, so the window has to open strictly before the oldest
        trade -- otherwise a Saturday-dated trade is the one trade that falls off."""
        saturday = datetime(2025, 5, 17)
        start = datetime.fromisoformat(price_window_start(
            [txn("AAA", "Purchase", "05/17/2025", 10_000)], self.WINDOW_START))
        self.assertLess(start, saturday)
        self.assertLessEqual((saturday - start).days, PRICE_WINDOW_RUN_IN_DAYS + 1)

    def test_no_closes_are_fetched_before_the_oldest_trade_in_the_window(self):
        """Every trade being newer than the window start is the common case -- 3 years
        of closes for 700 tickers is the download, so it opens where the data starts."""
        start = datetime.fromisoformat(price_window_start(
            [txn("AAA", "Purchase", "03/04/2026", 10_000)], self.WINDOW_START))
        self.assertGreater(start, datetime(2026, 1, 1))

    def test_no_transactions_at_all_falls_back_to_the_window_start(self):
        start = datetime.fromisoformat(price_window_start([], self.WINDOW_START))
        self.assertLess(start, self.WINDOW_START)
        self.assertLessEqual((self.WINDOW_START - start).days, PRICE_WINDOW_RUN_IN_DAYS)


class Scoring(unittest.TestCase):
    """AAA doubles from 100 to 200 over the window; the benchmark rises 10%."""

    def setUp(self):
        self.prices = price_book(
            AAA=series({
                "2026-01-05": 100.0,
                "2026-03-02": 150.0,
                "2026-06-01": 200.0,
            }),
            **{BENCHMARK_TICKER: series({
                "2026-01-05": 400.0,
                "2026-03-02": 440.0,
                "2026-06-01": 480.0,
            })},
        )

    def test_realized_gain_is_matched_in_share_space(self):
        # $10k at 100 = 100 shares; sold for $15k at 150 = the same 100 shares.
        result = score_member([
            txn("AAA", "Purchase", "01/05/2026", 10_000),
            txn("AAA", "Sale", "03/02/2026", 15_000),
        ], self.prices)
        self.assertAlmostEqual(result["realized_gain_estimate"], 5_000.0)
        self.assertAlmostEqual(result["unrealized_gain_estimate"], 0.0)
        self.assertAlmostEqual(result["invested_total_estimate"], 10_000.0)
        self.assertAlmostEqual(result["return_pct_estimate"], 50.0)

    def test_unsold_shares_are_marked_to_the_latest_close(self):
        result = score_member(
            [txn("AAA", "Purchase", "01/05/2026", 10_000)], self.prices)
        self.assertAlmostEqual(result["unrealized_gain_estimate"], 10_000.0)
        self.assertAlmostEqual(result["realized_gain_estimate"], 0.0)

    def test_partial_sale_leaves_the_remainder_marked_to_market(self):
        # Buy 100 shares at 100; sell 50 of them at 150 ($7.5k), keep 50 to 200.
        result = score_member([
            txn("AAA", "Purchase", "01/05/2026", 10_000),
            txn("AAA", "Sale", "03/02/2026", 7_500),
        ], self.prices)
        self.assertAlmostEqual(result["realized_gain_estimate"], 2_500.0)
        self.assertAlmostEqual(result["unrealized_gain_estimate"], 5_000.0)
        self.assertEqual(result["priced_trades"], 2)

    def test_fifo_consumes_the_oldest_lot_first(self):
        # 100 shares at 100, then 100 at 150. Selling 100 shares at 200 must realize
        # against the 100 lot (+$10k), not the 150 lot (+$5k).
        result = score_member([
            txn("AAA", "Purchase", "01/05/2026", 10_000),
            txn("AAA", "Purchase", "03/02/2026", 15_000),
            txn("AAA", "Sale", "06/01/2026", 20_000),
        ], self.prices)
        self.assertAlmostEqual(result["realized_gain_estimate"], 10_000.0)

    def test_sale_exceeding_matched_buys_is_flagged_not_counted(self):
        """A position opened before the window has no cost basis we can see, so it must
        not become a gain of zero."""
        result = score_member(
            [txn("AAA", "Sale", "03/02/2026", 15_000)], self.prices)
        self.assertEqual(result["skipped_unknown_basis"], 1)
        self.assertAlmostEqual(result["realized_gain_estimate"], 0.0)
        self.assertAlmostEqual(result["invested_total_estimate"], 0.0)
        self.assertIsNone(result["return_pct_estimate"])

    def test_trade_before_the_price_window_is_unpriced_not_mispriced(self):
        """End to end: the pre-window buy must not open a lot at the window's first
        close, which is what produced a whole year of understated gains."""
        result = score_member([
            txn("AAA", "Purchase", "02/07/2025", 10_000),
            txn("AAA", "Purchase", "01/05/2026", 10_000),
        ], self.prices)
        self.assertEqual(result["unpriced_trades"], 1)
        self.assertEqual(result["priced_trades"], 1)
        self.assertAlmostEqual(result["invested_total_estimate"], 10_000.0)

    def test_delisted_ticker_is_unpriced_rather_than_dropped_silently(self):
        result = score_member(
            [txn("GONE", "Purchase", "01/05/2026", 10_000)], self.prices)
        self.assertEqual(result["unpriced_trades"], 1)
        self.assertEqual(result["total_trades"], 1)
        self.assertIsNone(result["return_pct_estimate"])


class Benchmark(unittest.TestCase):
    def setUp(self):
        self.prices = price_book(
            AAA=series({"2026-01-05": 100.0, "2026-03-02": 150.0, "2026-06-01": 200.0}),
            **{BENCHMARK_TICKER: series({
                "2026-01-05": 400.0,
                "2026-03-02": 440.0,   # +10% over the holding window
                "2026-06-01": 480.0,
            })},
        )

    def test_alpha_is_the_return_less_the_benchmark_over_the_same_window(self):
        result = score_member([
            txn("AAA", "Purchase", "01/05/2026", 10_000),
            txn("AAA", "Sale", "03/02/2026", 15_000),
        ], self.prices)
        self.assertAlmostEqual(result["return_pct_estimate"], 50.0)
        self.assertAlmostEqual(result["benchmark_return_pct_estimate"], 10.0)
        self.assertAlmostEqual(result["benchmark_gain_estimate"], 1_000.0)
        self.assertAlmostEqual(result["alpha_pct_estimate"], 40.0)

    def test_benchmark_runs_to_the_latest_close_for_an_unsold_lot(self):
        result = score_member(
            [txn("AAA", "Purchase", "01/05/2026", 10_000)], self.prices)
        # SPY 400 -> 480 is +20% against the position's +100%.
        self.assertAlmostEqual(result["benchmark_return_pct_estimate"], 20.0)
        self.assertAlmostEqual(result["alpha_pct_estimate"], 80.0)

    def test_matching_the_index_is_zero_alpha_not_a_win(self):
        """The point of the whole comparison: a member who tracked the index ranks at
        zero, however large the raw return."""
        prices = price_book(
            AAA=series({"2026-01-05": 100.0, "2026-03-02": 110.0}),
            **{BENCHMARK_TICKER: series({"2026-01-05": 400.0, "2026-03-02": 440.0})},
        )
        result = score_member([
            txn("AAA", "Purchase", "01/05/2026", 10_000),
            txn("AAA", "Sale", "03/02/2026", 11_000),
        ], prices)
        self.assertAlmostEqual(result["return_pct_estimate"], 10.0)
        self.assertAlmostEqual(result["alpha_pct_estimate"], 0.0)

    def test_alpha_is_absent_when_the_benchmark_did_not_price(self):
        prices = price_book(AAA=series({"2026-01-05": 100.0, "2026-03-02": 150.0}))
        result = score_member([
            txn("AAA", "Purchase", "01/05/2026", 10_000),
            txn("AAA", "Sale", "03/02/2026", 15_000),
        ], prices)
        self.assertAlmostEqual(result["return_pct_estimate"], 50.0)
        self.assertIsNone(result["benchmark_return_pct_estimate"])
        self.assertIsNone(result["alpha_pct_estimate"])

    def test_benchmark_basis_excludes_lots_it_could_not_price(self):
        """A lot outside the benchmark's own series must be left out of the index
        figure rather than diluting it towards zero."""
        prices = price_book(
            AAA=series({"2026-01-05": 100.0, "2026-03-02": 150.0, "2026-06-01": 200.0}),
            # Benchmark series starts late, so the January lot cannot be benchmarked.
            **{BENCHMARK_TICKER: series({"2026-03-02": 440.0, "2026-06-01": 484.0})},
        )
        result = score_member([
            txn("AAA", "Purchase", "01/05/2026", 10_000),
            txn("AAA", "Purchase", "03/02/2026", 15_000),
        ], prices)
        # Only the March lot ($15k) is benchmarked: SPY 440 -> 484 is +10%.
        self.assertAlmostEqual(result["benchmark_gain_estimate"], 1_500.0)
        self.assertAlmostEqual(result["benchmark_return_pct_estimate"], 10.0)
        self.assertAlmostEqual(result["invested_total_estimate"], 25_000.0)


class ActivityMetricsTest(unittest.TestCase):
    def test_counts_all_assets_and_both_directions(self):
        result = activity_metrics([
            {"type": "Sale", "asset_type": "GS", "amount": "$15,001 - $50,000"},
            {"type": "Purchase", "asset_type": "ST", "amount": "$1,001 - $15,000"},
        ])
        self.assertEqual(result["total_trades"], 2)
        self.assertEqual(result["traded_total_estimate"], 40501.0)


class CollectTransactionsTest(unittest.TestCase):
    ROWS = [{"Year": "2026", "DocID": "1", "Last": "Doe",
             "First": "Jane", "StateDst": "XX01"}]

    def test_unparseable_pdf_counts_as_failed(self):
        with mock.patch.object(build_leaderboard, "fetch_ptr_text", return_value="not a PTR"):
            by_member, parsed, failed, scanned = collect_transactions(self.ROWS, verbose=False)
        self.assertEqual(dict(by_member), {})
        self.assertEqual((parsed, failed, sum(scanned.values())), (0, 1, 0))

    def test_scanned_paper_filing_is_counted_per_member_not_as_a_failure(self):
        # A scan is a complete filing the parser cannot see; calling it a failure hid
        # that whole members (paper filers) were missing rather than partly misparsed.
        with mock.patch.object(build_leaderboard, "fetch_ptr_text", return_value="\f" * 4):
            by_member, parsed, failed, scanned = collect_transactions(self.ROWS, verbose=False)
        self.assertEqual((dict(by_member), parsed, failed), ({}, 0, 0))
        self.assertEqual(dict(scanned), {("doe", "XX01"): 1})


class LeaderboardOutputTest(unittest.TestCase):
    def test_every_filer_is_emitted_and_non_equity_volume_is_preserved(self):
        rows = [
            {"Year": "2026", "DocID": "1", "FilingType": "P", "FilingDate": "9/30/2026",
             "Last": "Seller", "First": "Sam", "StateDst": "XX01"},
            {"Year": "2026", "DocID": "3", "FilingType": "P", "FilingDate": "10/7/2026",
             "Last": "Seller", "First": "Sam", "StateDst": "XX01"},
            {"Year": "2026", "DocID": "2", "FilingType": "P",
             "Last": "Empty", "First": "Eve", "StateDst": "XX02"},
        ]
        sale = {
            "ticker": None, "asset": "Treasury", "asset_type": "GS",
            "type": "Sale", "txn_date": "01/05/2026",
            "amount": "$15,001 - $50,000",
        }
        parsed = {("seller", "XX01"): [sale]}
        prices = price_book(SPY=series({"2026-01-05": 400.0}))

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "leaderboard.json"
            argv = ["build_leaderboard.py"]
            with mock.patch.object(build_leaderboard, "OUTPUT_PATH", output), \
                    mock.patch.object(build_leaderboard, "record_success"), \
                    mock.patch.object(build_leaderboard, "fetch_index_years",
                                      return_value=rows), \
                    mock.patch.object(build_leaderboard, "collect_transactions",
                                      return_value=(parsed, 1, 1,
                                                    Counter({("empty", "XX02"): 3}))), \
                    mock.patch.object(build_leaderboard, "PriceBook",
                                      return_value=prices) as price_factory, \
                    mock.patch.object(sys, "argv", argv):
                build_leaderboard.main()

            payload = json.loads(output.read_text())

        members = {member["member"]: member for member in payload["members"]}
        self.assertEqual(set(members), {"Sam Seller", "Eve Empty"})
        self.assertEqual(members["Sam Seller"]["total_trades"], 1)
        self.assertEqual(members["Sam Seller"]["traded_total_estimate"], 32500.5)
        self.assertEqual(members["Eve Empty"]["total_trades"], 0)
        self.assertEqual(members["Eve Empty"]["scanned_filings"], 3)
        self.assertEqual(members["Sam Seller"]["scanned_filings"], 0)
        # The latest by date, not by index order or by string: "9/..." sorts after "10/...".
        self.assertEqual(members["Sam Seller"]["last_filed"], "2026-10-07")
        self.assertIsNone(members["Eve Empty"]["last_filed"])
        self.assertEqual(payload["totals"]["ptr_failures"], 1)
        self.assertEqual(payload["totals"]["scanned_ptrs"], 3)
        self.assertGreater(
            datetime.fromisoformat(price_factory.call_args.kwargs["end"]).date(),
            datetime.now(timezone.utc).date(),
        )

    def test_only_stock_is_scored_even_when_other_assets_print_a_ticker(self):
        rows = [{"Year": "2026", "DocID": "1", "FilingType": "P",
                 "Last": "Doe", "First": "Jane", "StateDst": "XX01"}]
        now = datetime.now(timezone.utc)
        bought, sold, latest = (now - timedelta(days=d) for d in (30, 20, 5))

        def row(asset_type, kind, day, amount=10_000):
            return dict(txn("AAA", kind, day.strftime("%m/%d/%Y"), amount),
                        asset="AAA Inc (AAA)", asset_type=asset_type)

        closes = {bought.strftime("%Y-%m-%d"): 100.0, sold.strftime("%Y-%m-%d"): 100.0,
                  latest.strftime("%Y-%m-%d"): 200.0}
        # The option sale must not close the stock lot, nor the option, fund and crypto
        # purchases open lots of their own. An untyped row with a ticker is still stock.
        parsed = {("doe", "XX01"): [
            row("ST", "Purchase", bought), row(None, "Purchase", bought),
            row("OP", "Purchase", bought), row("OP", "Sale", sold),
            row("OT", "Purchase", bought), row("CT", "Purchase", bought)]}
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "leaderboard.json"
            with mock.patch.multiple(
                    build_leaderboard, OUTPUT_PATH=output, record_success=mock.Mock(),
                    fetch_index_years=lambda *a: rows,
                    collect_transactions=lambda *a, **k: (parsed, 6, 0, Counter()),
                    PriceBook=lambda *a, **k: price_book(
                        AAA=series(closes), SPY=series(closes))), \
                    mock.patch.object(sys, "argv", ["build_leaderboard.py"]):
                build_leaderboard.main()
            payload = json.loads(output.read_text())
        member = payload["members"][0]
        self.assertEqual(member["invested_total_estimate"], 20_000.0)
        self.assertEqual(member["unrealized_gain_estimate"], 20_000.0)
        self.assertEqual(member["priced_trades"], 2)
        self.assertEqual(member["total_trades"], 6)
        self.assertEqual(payload["totals"]["tradeable_lines"], 2)


class PublishGuardTest(unittest.TestCase):
    """A failed Yahoo download used to overwrite a good board with an empty ranking."""

    DAY = datetime.now(timezone.utc) - timedelta(days=5)

    def build(self, priced, argv=(), previous_priced=20):
        """Run main() over 20 one-trade tickers of which `priced` have a close."""
        rows = [{"Year": "2026", "DocID": "1", "FilingType": "P",
                 "Last": "Doe", "First": "Jane", "StateDst": "XX01"}] * 2
        tickers = [f"T{chr(65 + i)}" for i in range(20)]
        trades = [dict(txn(t, "Purchase", self.DAY.strftime("%m/%d/%Y"), 10_000),
                       asset=t, asset_type="ST") for t in tickers]
        close = series({self.DAY.strftime("%Y-%m-%d"): 100.0})
        book = price_book(**{t: close for t in priced(tickers)})
        previous = json.dumps({"totals": {"tickers": 20, "tickers_priced": previous_priced}})
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "leaderboard.json"
            output.write_text(previous)
            error = None
            with mock.patch.multiple(
                    build_leaderboard, OUTPUT_PATH=output,
                    fetch_index_years=lambda *a: rows,
                    collect_transactions=lambda *a, **k: (
                        {("doe", "XX01"): trades}, 20, 0, Counter()),
                    PriceBook=lambda *a, **k: book), \
                    mock.patch.object(build_leaderboard, "record_success") as recorded, \
                    mock.patch.object(sys, "argv", ["build_leaderboard.py", *argv]):
                try:
                    build_leaderboard.main()
                except SystemExit as exc:
                    error = str(exc)
            return (output.read_text() != previous, error, recorded.called,
                    (Path(directory) / "leaderboard.sample.json").exists())

    def test_normal_build_publishes(self):
        self.assertEqual(self.build(lambda t: ["SPY", *t[:19]]), (True, None, True, False))

    def test_missing_benchmark_or_prices_keeps_the_previous_board(self):
        for name, priced in (("no SPY", lambda t: t), ("partial", lambda t: ["SPY", *t[:15]]),
                             ("nothing", lambda t: [])):
            with self.subTest(name):
                published, error, recorded, _ = self.build(priced)
                self.assertFalse(published)
                self.assertIn("Not writing", error)
                self.assertFalse(recorded)

    def test_force_publishes_even_without_a_benchmark(self):
        self.assertEqual(self.build(lambda t: t, ["--force"]), (True, None, True, False))

    def test_limit_writes_a_sample_and_leaves_the_board_alone(self):
        self.assertEqual(self.build(lambda t: ["SPY", *t], ["--limit", "1"]),
                         (False, None, False, True))


if __name__ == "__main__":
    unittest.main()
