import csv
import io
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

from competition import ranking as rk
from competition.analytics import analyze, build_history
from competition.cash import cash_report, reconstruct_cash
from competition.cli import import_cash, import_ranking, import_transactions, main as cli_main, status
from competition.report import collect, generate, render_html
from competition.risk_view import build_risk_rows
from competition.trades import analyze_trades
from config import Config, ConfigError
from database import Database
from models import StockEntry
from tests.helpers import tmpdb
from tests.test_core import GOOD
from tests.test_transactions import HDR, rows as txn_rows

D = Decimal
HEADER = "UserName,Value,Rank,PctReturn,SharpeRatio,CreateDate,TradesMade,UserID,Alpha,Beta,IsActive"


def csv_text(lines, header=HEADER):
    return header + "\r\n" + "\r\n".join(lines) + "\r\n"


def store(db, day, accounts, **kw):
    """accounts: [(username, value, rank, pct, trades)] -> one stored snapshot."""
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(HEADER.split(","))
    for u, v, r, p, t in accounts:
        w.writerow([u, f"${v:,.2f}", r, p, 1.5, f"{day[5:7]}/{day[8:10]}/{day[:4]} - 17:00", t, sum(map(ord, u)) * 7 + 100, 0.1, 1.0, True])
    text = buf.getvalue()
    parsed = rk.parse_text(text)
    dates, _, _ = rk.resolve_dates(parsed, override=date.fromisoformat(day), filename="x.csv", today=date(2026, 11, 3))
    return db.ranking_add(rk.to_db_rows(parsed, dates, source_file=f"{day}.csv", sha1="s" + day))


SCENARIO = {  # four consecutive trading days; hand-checked expectations are in the tests below
    "2026-10-20": [("A", 1060000, 1, 6.0, 10), ("Shisa26", 1040000, 2, 4.0, 5), ("B", 1030000, 3, 3.0, 8), ("C", 1000000, 4, 0.0, 3), ("D", 990000, 5, -1.0, 2)],
    "2026-10-21": [("A", 1070000, 1, 7.0, 11), ("Shisa26", 1045000, 2, 4.5, 6), ("B", 1044000, 3, 4.4, 9), ("C", 1010000, 4, 1.0, 4), ("D", 985000, 5, -1.5, 2)],
    "2026-10-22": [("A", 1075000, 1, 7.5, 12), ("B", 1052000, 2, 5.2, 10), ("Shisa26", 1046000, 3, 4.6, 6), ("C", 1020000, 4, 2.0, 5), ("D", 980000, 5, -2.0, 3)],
    "2026-10-23": [("A", 1078000, 1, 7.8, 12), ("B", 1060000, 2, 6.0, 11), ("Shisa26", 1050000, 3, 5.0, 7), ("C", 1040000, 4, 4.0, 7), ("D", 975000, 5, -2.5, 3)],
}


def scenario_db():
    db, _ = tmpdb()
    for day, accts in SCENARIO.items():
        store(db, day, accts)
    return db


def cfg_for(db_path, report_dir, **comp):
    c = Config.load(GOOD, use_dotenv=False)
    return replace(c, db_path=db_path, competition=replace(c.competition, report_dir=report_dir, **comp))


class RankingParsing(unittest.TestCase):
    def test_listed_columns_are_mapped_and_originals_preserved(self):
        p = rk.parse_text(csv_text(['Shisa26,"$1,050,000.50",3,5.25,1.234,11/03/2026 - 17:00,12,101,0.5,1.1,True',
                                    "Other,\"$990,000.00\",5,-1.0,,11/03/2026 - 17:00,3,102,,,False"]))
        self.assertEqual(set(p.columns), {"username", "value", "rank", "pct_return", "sharpe", "created", "trades", "user_id", "alpha", "beta", "active"})
        a, b = p.records
        self.assertEqual((a["username"], a["value"], a["rank"], a["pct_return"], a["sharpe"], a["trades_made"], a["user_id"], a["is_active"]),
                         ("Shisa26", D("1050000.50"), 3, D("5.25"), D("1.234"), 12, "101", True))
        self.assertEqual((b["sharpe"], b["alpha"], b["is_active"]), (None, None, False))  # missing stays missing
        self.assertEqual(json.loads(a["raw"])["Value"], "$1,050,000.50")  # the original cell text is kept verbatim
        self.assertEqual(p.unmapped, [])

    def test_unknown_columns_are_preserved_not_dropped(self):
        p = rk.parse_text(csv_text(["Shisa26,100,1,Texas"], header="UserName,Value,Rank,State"))
        self.assertEqual(p.unmapped, ["State"])
        self.assertEqual(json.loads(p.records[0]["raw"])["State"], "Texas")

    def test_bad_files_fail_clearly(self):
        for text in ("Foo,Bar\n1,2\n", "UserName,Value\n", ""):
            with self.assertRaises(rk.RankingParseError):
                rk.parse_text(text)

    def test_issues_for_unusable_rows(self):
        p = rk.parse_text(csv_text(["Shisa26,100,1", ",50,2", "NoValue,abc,3"], header="UserName,Value,Rank"))
        self.assertEqual(len(p.records), 2)
        self.assertEqual(len(p.issues), 2)

    def test_snapshot_date_resolution_is_never_a_silent_guess(self):
        today = date(2026, 11, 3)
        one = rk.parse_text(csv_text(["A,100,1,11/02/2026 - 17:00", "B,90,2,11/02/2026 - 17:05"], header="UserName,Value,Rank,CreateDate"))
        self.assertEqual(rk.resolve_dates(one, override=None, filename="x.csv", today=today)[0], [date(2026, 11, 2)] * 2)
        self.assertEqual(rk.resolve_dates(one, override=date(2026, 10, 25), filename="x.csv", today=today)[1], "--date override")
        creation = rk.parse_text(csv_text(["A,100,1,01/05/2019 - 10:00", "B,90,2,03/09/2021 - 11:00"], header="UserName,Value,Rank,CreateDate"))
        d, how, w = rk.resolve_dates(creation, override=None, filename="Ranking_2026-10-30.csv", today=today)
        self.assertEqual((d[0], how), (date(2026, 10, 30), "date in the file name"))  # per-user dates look like account creation: ignored, with a warning
        self.assertTrue(any("ACCOUNT creation" in x for x in w))
        d, how, w = rk.resolve_dates(creation, override=None, filename="export.csv", today=today)
        self.assertEqual((d[0], "assumed" in how), (today, True))
        history = rk.parse_text(csv_text(["A,100,1,10/20/2026 - 17:00", "A,101,1,10/21/2026 - 17:00", "B,90,2,10/20/2026 - 17:00", "B,91,2,10/21/2026 - 17:00"], header="UserName,Value,Rank,CreateDate"))
        d, how, _ = rk.resolve_dates(history, override=None, filename="h.csv", today=today)
        self.assertEqual((sorted(set(d)), "history" in how), ([date(2026, 10, 20), date(2026, 10, 21)], True))  # a real multi-day export

    def test_rank_is_derived_only_when_missing_and_marked(self):
        p = rk.parse_text(csv_text(["A,50", "B,100", "C,75"], header="UserName,Value"))
        rows = rk.to_db_rows(p, [date(2026, 10, 20)] * 3, source_file="f", sha1="x")
        self.assertEqual({r["username"]: (r["rank"], r["rank_derived"]) for r in rows}, {"B": (1, True), "C": (2, True), "A": (3, True)})
        given = rk.to_db_rows(rk.parse_text(csv_text(["A,50,2", "B,100,1"], header="UserName,Value,Rank")), [date(2026, 10, 20)] * 2, source_file="f", sha1="x")
        self.assertEqual([r["rank_derived"] for r in given], [False, False])

    def test_xlsx_export_is_read_when_openpyxl_is_available(self):
        try:
            import openpyxl
        except ImportError:
            self.skipTest("openpyxl not installed")
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(HEADER.split(","))
        ws.append(["Shisa26", 1050000.5, 3, 5.25, 1.2, datetime(2026, 11, 3, 17, 0), 12, 101, 0.5, 1.1, True])
        path = Path(tempfile.mkdtemp()) / "Ranking_2026-11-03.xlsx"
        wb.save(path)
        parsed, _ = rk.parse_file(path)
        r = parsed.records[0]
        self.assertEqual((r["username"], r["value"], r["rank"], r["created_dt"].date().isoformat()), ("Shisa26", D("1050000.5"), 3, "2026-11-03"))


class Storage(unittest.TestCase):
    def test_idempotent_import_and_changes_are_kept_as_new_captures(self):
        db, _ = tmpdb()
        first = store(db, "2026-10-20", SCENARIO["2026-10-20"])
        again = store(db, "2026-10-20", SCENARIO["2026-10-20"])
        self.assertEqual((first["new"], again["new"], again["duplicate"]), (5, 0, 5))
        changed = [("A", 1061000, 1, 6.1, 10)] + SCENARIO["2026-10-20"][1:]
        self.assertEqual(store(db, "2026-10-20", changed)["new"], 1)  # same day, new figure: kept, nothing overwritten
        self.assertEqual(len(db.ranking_rows()), 6)
        h = build_history(db.ranking_rows())
        a = next(r for r in h["2026-10-20"].values() if r["username"] == "A")
        self.assertEqual(a["value"], "1061000.00")  # analytics uses the latest capture of the day

    def test_persistence_across_restart(self):
        db, path = tmpdb()
        store(db, "2026-10-20", SCENARIO["2026-10-20"])
        db.close()
        self.assertEqual(len(Database(path).ranking_rows()), 5)


class Analytics(unittest.TestCase):
    def setUp(self):
        self.A = analyze(scenario_db().ranking_rows(), "Shisa26", "2026-10-20")
        self.by = {c.username: c for c in self.A.everyone}

    def test_our_position_and_movement(self):
        us, A = self.A.us, self.A
        self.assertEqual((us.rank, us.value, A.latest_date, A.first_date, A.prev_date, len(A.dates)), (3, D("1050000.00"), "2026-10-23", "2026-10-20", "2026-10-22", 4))
        self.assertEqual((us.rank_change_1d, us.rank_change_since_start), (0, -1))  # started 2nd, now 3rd: lost one place
        self.assertEqual((us.value_change_1d, us.value_change_since_start), (D(4000), D(10000)))
        self.assertAlmostEqual(float(us.value_change_1d_pct), 4000 / 1046000 * 100, places=6)
        self.assertAlmostEqual(us.growth_per_snapshot_pct, ((1050000 / 1040000) ** (1 / 3) - 1) * 100, places=6)
        self.assertEqual((A.first_place.username, A.first_place.value - us.value), ("A", D(28000)))  # distance from first place
        self.assertEqual([c.username for c in A.top3], ["A", "B", "Shisa26"])

    def test_rank_change_direction_positive_means_moved_up(self):
        db, _ = tmpdb()
        for day in ("2026-10-21", "2026-10-22"):  # between these two days B moved 3rd -> 2nd and we moved 2nd -> 3rd
            store(db, day, SCENARIO[day])
        A = analyze(db.ranking_rows(), "Shisa26")
        by = {c.username: c for c in A.everyone}
        self.assertEqual((by["B"].rank_prev, by["B"].rank, by["B"].rank_change_1d), (3, 2, 1))  # +1 = gained a place
        self.assertEqual((A.us.rank_prev, A.us.rank, A.us.rank_change_1d, A.us.rank_change_since_start), (2, 3, -1, -1))  # -1 = lost a place
        self.assertEqual(by["A"].rank_change_1d, 0)

    def test_gaps_and_overtake_requirements(self):
        a, b, c, d = (self.by[x] for x in "ABCD")
        self.assertEqual((a.status, a.gap_value, a.we_need_to_pass, c.status, c.gap_value, c.gain_needed_to_overtake), ("ahead", D(28000), D(28000), "behind", D(-10000), D(10000)))
        self.assertAlmostEqual(float(a.we_need_to_pass_pct), 28000 / 1050000 * 100, places=6)
        self.assertAlmostEqual(float(c.gain_needed_to_overtake_pct), 10000 / 1040000 * 100, places=6)  # THEY need this % gain on their own value
        self.assertEqual((a.we_need_to_pass if c.we_need_to_pass == 0 else None), D(28000))  # behind competitors: we need nothing to pass them
        self.assertEqual((b.gap_change_1d, c.gap_change_1d, d.gap_change_1d, a.gap_change_1d), (D(4000), D(16000), D(-9000), D(-1000)))

    def test_closing_rate_projection_and_threat_levels(self):
        c, d = self.by["C"], self.by["D"]
        self.assertEqual((c.gap_change_per_snapshot, c.snapshots_to_overtake, c.threat_level), (D(10000), D(1), "HIGH"))
        self.assertEqual((d.snapshots_to_overtake, d.threat_level), (None, "LOW"))  # falling away: no projection
        self.assertEqual([t.username for t in self.A.threats], ["C", "D"])
        self.assertEqual([t.username for t in self.A.approaching], ["C"])
        self.assertEqual((self.by["A"].threat_level, self.by["B"].threat_level), ("AHEAD", "AHEAD"))

    def test_lists_ahead_behind_gaining_losing_movers(self):
        A = self.A
        self.assertEqual(([c.username for c in A.ahead], [c.username for c in A.behind]), (["A", "B"], ["C", "D"]))
        self.assertEqual(([c.username for c in A.gaining], [c.username for c in A.losing]), (["C", "B"], ["D", "A"]))
        self.assertEqual(A.biggest_gainers[0].username, "C")
        self.assertEqual(A.biggest_losers[0].username, "D")

    def test_trades_sharpe_alpha_beta_and_return_changes(self):
        c = self.by["C"]
        self.assertEqual((c.trades_made, c.trades_change_1d, c.pct_return, c.pct_return_change_1d), (7, 2, D(4), D(2)))
        self.assertEqual((c.sharpe, c.alpha, c.beta), (D("1.5"), D("0.1"), D(1)))

    def test_single_snapshot_invents_nothing(self):
        db, _ = tmpdb()
        store(db, "2026-10-23", SCENARIO["2026-10-23"])
        A = analyze(db.ranking_rows(), "Shisa26")
        c = {x.username: x for x in A.everyone}["C"]
        self.assertEqual((c.rank_change_1d, c.value_change_1d, c.gap_change_1d, c.snapshots_to_overtake, c.growth_per_snapshot_pct), (None,) * 5)
        self.assertEqual(c.gap_value, D(-10000))  # what CAN be computed still is
        self.assertTrue(any("only one snapshot" in n for n in A.notes))

    def test_missing_us_empty_db_and_start_date_filter(self):
        A = analyze(scenario_db().ranking_rows(), "Nobody")
        self.assertIsNone(A.us)
        self.assertTrue(any("not in the latest snapshot" in n for n in A.notes))
        self.assertEqual(len(analyze([], "Shisa26").everyone), 0)
        self.assertEqual(analyze(scenario_db().ranking_rows(), "Shisa26", "2026-10-22").dates, ["2026-10-22", "2026-10-23"])

    def test_us_name_match_is_case_insensitive(self):
        self.assertEqual(analyze(scenario_db().ranking_rows(), "shisa26").us.rank, 3)


class Cash(unittest.TestCase):
    START = date(2026, 10, 20)

    def values(self, *days, v=1_000_000):
        return {d: D(v) for d in days}

    def test_daily_versus_average_and_exact_boundaries(self):
        vals = self.values("2026-10-20", "2026-10-21")
        ok = cash_report(vals, {"2026-10-20": D(50000), "2026-10-21": D(150000)}, None, None, start=self.START, end=None)
        self.assertEqual((ok.average_pct, ok.latest.pct, ok.status, ok.within_limit), (D(10), D(15), "WARNING", True))  # latest day is 15% but the AVERAGE is exactly 10%: still within the limit, flagged as approaching
        over = cash_report(vals, {"2026-10-20": D(50000), "2026-10-21": D("150001")}, None, None, start=self.START, end=None)
        self.assertEqual((over.status, over.within_limit), ("VIOLATION", False))
        for avg, status, within in ((D("7.99"), "COMPLIANT", True), (D("8"), "WARNING", True), (D("9.99"), "WARNING", True), (D("10"), "WARNING", True), (D("10.01"), "VIOLATION", False)):
            r = cash_report(self.values("2026-10-20"), {"2026-10-20": avg * 10000}, None, None, start=self.START, end=None)
            self.assertEqual((r.average_pct, r.status, r.within_limit), (avg, status, within), avg)

    def test_available_cash_and_headroom(self):
        r = cash_report(self.values("2026-10-20"), {"2026-10-20": D(60000)}, None, None, start=self.START, end=None)
        self.assertEqual((r.cash_available_to_invest, r.headroom_now), (D(60000), D(40000)))  # 10% of 1,000,000 - 60,000
        r2 = cash_report(self.values("2026-10-20"), {"2026-10-20": D(130000)}, None, None, start=self.START, end=None)
        self.assertEqual(r2.headroom_now, D(-30000))  # negative = above the limit today

    def test_missing_days_are_not_interpolated(self):
        r = cash_report(self.values("2026-10-20", "2026-10-22"), {"2026-10-20": D(50000), "2026-10-22": D(50000)}, None, None, start=self.START, end=None)
        self.assertEqual((r.days_computed, r.days_expected, r.missing_dates), (2, 3, ["2026-10-21"]))
        r = cash_report(self.values("2026-10-20", "2026-10-21"), {"2026-10-20": D(50000)}, None, None, start=self.START, end=None)
        self.assertEqual((r.days_computed, r.average_pct), (1, D(5)))  # a day without cash data is skipped, never assumed

    def test_projection_of_allowed_future_cash(self):
        r = cash_report(self.values("2026-10-20", "2026-10-21", "2026-10-22"), {d: D(50000) for d in ("2026-10-20", "2026-10-21", "2026-10-22")}, None, None,
                        start=self.START, end=date(2026, 10, 30))
        self.assertEqual((r.days_total, r.days_future, r.allowed_future_avg_pct, r.allowed_cash_now, r.achievable), (9, 6, D("12.5"), D(125000), True))  # (10*9 - 15) / 6
        hopeless = cash_report(self.values("2026-10-20", "2026-10-21", "2026-10-22"), {d: D(990000) for d in ("2026-10-20", "2026-10-21", "2026-10-22")}, None, None,
                               start=self.START, end=date(2026, 10, 30))
        self.assertEqual((hopeless.achievable, hopeless.allowed_cash_now), (False, None))
        self.assertIsNone(cash_report(self.values("2026-10-20"), {"2026-10-20": D(50000)}, None, None, start=self.START, end=None).allowed_future_avg_pct)

    def test_reconstruction_from_transactions_needs_a_starting_cash(self):
        t = txn_rows("2026-10-20,MU,Buy,50,100,5\n2026-10-22,MU,Sell,20,110,2\n")
        self.assertEqual([(d.isoformat(), b) for d, b in reconstruct_cash(t, D(100000))], [("2026-10-20", D(94995)), ("2026-10-22", D(97193))])
        vals = {"2026-10-20": D(100000), "2026-10-21": D(100000), "2026-10-22": D(100000)}
        db, _ = tmpdb()
        db.txn_save(t)
        r = cash_report(vals, {}, db.txn_list(), D(100000), start=self.START, end=None)
        self.assertEqual([(x.date, x.cash, x.cash_source) for x in r.days], [("2026-10-20", D(94995), "reconstructed"), ("2026-10-21", D(94995), "reconstructed"), ("2026-10-22", D(97193), "reconstructed")])
        self.assertTrue(any("assumes no dividends" in a for a in r.assumptions))
        none = cash_report(vals, {}, db.txn_list(), None, start=self.START, end=None)
        self.assertEqual((none.status, none.average_pct), ("UNKNOWN", None))
        self.assertTrue(any("STARTING_CASH" in a for a in none.assumptions))  # never assumes a balance
        mixed = cash_report(vals, {"2026-10-21": D(7)}, db.txn_list(), D(100000), start=self.START, end=None)
        self.assertEqual([x.cash_source for x in mixed.days], ["reconstructed", "imported", "reconstructed"])  # imported data wins on its dates

    def test_no_ranking_value_means_no_percentage(self):
        r = cash_report({}, {"2026-10-20": D(1)}, None, None, start=self.START, end=None)
        self.assertEqual((r.status, r.average_pct), ("UNKNOWN", None))


class Trades(unittest.TestCase):
    BASE = "2026-10-20,MU,Buy,10,100,0\n2026-10-21,MU,Buy,10,120,0\n2026-10-22,MU,Sell,5,130,1\n"

    def test_partial_sale_average_vs_fifo_and_holding_period(self):
        avg = analyze_trades(txn_rows(self.BASE), "average", True)
        (s,) = avg.sells
        self.assertEqual((s.cost, s.pnl, s.holding_days), (D(550), D(99), D(2)))
        self.assertAlmostEqual(float(s.pct), 99 / 550 * 100, places=6)
        fifo = analyze_trades(txn_rows(self.BASE), "fifo", True)
        self.assertEqual((fifo.sells[0].cost, fifo.sells[0].pnl), (D(500), D(149)))  # oldest lot sold first
        self.assertEqual((avg.net, avg.win_rate, avg.wins, avg.losses), (D(99), D(100), 1, 0))

    def test_win_loss_statistics_best_worst_and_holding_average(self):
        t = txn_rows("2026-10-20,AAA,Buy,10,100,0\n2026-10-20,BBB,Buy,10,100,0\n2026-10-20,CCC,Buy,10,100,0\n2026-10-20,DDD,Buy,20,50,0\n"
                     "2026-10-22,AAA,Sell,10,120,0\n2026-10-23,BBB,Sell,10,90,0\n2026-10-24,CCC,Sell,10,100,0\n2026-10-26,DDD,Sell,20,45,0\n")
        A = analyze_trades(t)
        self.assertEqual((A.total_profit, A.total_loss, A.net), (D(200), D(-200), D(0)))
        self.assertEqual((A.wins, A.losses, A.breakeven, A.win_rate), (1, 2, 1, D(25)))  # break-even counts in the denominator
        self.assertEqual((A.avg_win, A.avg_loss), (D(200), D(-100)))
        self.assertEqual((A.best_by_pnl[0].ticker, A.worst_by_pnl[0].ticker), ("AAA", "BBB"))  # BBB/DDD tie at -100 (pct -10 vs -10): stable order
        self.assertEqual({k: v for k, v in A.by_ticker.items()}, {"AAA": D(200), "BBB": D(-100), "CCC": D(0), "DDD": D(-100)})
        # qty-weighted holding: AAA 2d x10, BBB 3d x10, CCC 4d x10, DDD 6d x20 -> (20+30+40+120)/50 = 4.2
        self.assertEqual(A.avg_holding_days, D("4.2"))
        self.assertEqual((A.n_trades, A.active_days), (8, 5))

    def test_cash_impact_and_frequency(self):
        A = analyze_trades(txn_rows("2026-10-20,MU,Buy,10,100,2\n2026-10-21,MU,Sell,10,110,3\n"))
        self.assertEqual([r.cash_impact for r in A.rows], [D(-1002), D(1097)])
        self.assertEqual((A.net_cash_flow, A.n_trades, A.active_days, A.trades_per_active_day), (D(95), 2, 2, D(1)))
        self.assertEqual(A.trades_per_week, D(14))  # 2 trades over 1 day span x 7

    def test_sale_across_lots_closure_reopen_and_anomalies(self):
        t = txn_rows("2026-10-20,MU,Buy,10,100,0\n2026-10-21,MU,Buy,10,200,0\n2026-10-22,MU,Sell,15,210,0\n2026-10-23,MU,Sell,5,220,0\n2026-10-24,MU,Buy,5,300,0\n2026-10-25,MU,Sell,5,330,0\n")
        A = analyze_trades(t, "fifo")
        # FIFO: sell 15@210 = 10 from the 100-lot (+1100) and 5 from the 200-lot (+50); sell 5@220 from the 200-lot (+100); re-buy 5@300, sell 5@330 (+150)
        self.assertEqual([r.pnl for r in A.sells], [D(1150), D(100), D(150)])
        over = analyze_trades(txn_rows("2026-10-20,MU,Buy,5,100,0\n2026-10-21,MU,Sell,8,110,0\n"))
        self.assertEqual((len(over.sells), over.sells[0].quantity), (1, D(8)))
        self.assertTrue(over.anomalies and "only" in over.anomalies[0])
        self.assertEqual(over.rows[1].cash_impact, D(880))  # the cash really came in
        shorts = analyze_trades(txn_rows("2026-10-20,XYZ,Sell Short,10,50,0\n"))
        self.assertEqual((shorts.n_trades, bool(shorts.anomalies)), (0, True))

    def test_no_sells_and_no_trades(self):
        A = analyze_trades(txn_rows("2026-10-20,MU,Buy,10,100,0\n"))
        self.assertEqual((A.win_rate, A.avg_win, A.avg_loss, A.avg_holding_days, A.net, A.n_trades), (None, None, None, None, D(0), 1))
        E = analyze_trades([])
        self.assertEqual((E.n_trades, E.trades_per_week, E.win_rate), (0, None, None))


class RiskDashboard(unittest.TestCase):
    def build(self):
        db, _ = tmpdb()
        entries = [StockEntry("MU", "Micron", 10.0, 100.0, sector="Technology"), StockEntry("JNJ", "Johnson & Johnson", 5.0, 100.0, sector="Healthcare"),
                   StockEntry("NEE", "NextEra", 5.0, 100.0, sector="Utilities"), StockEntry("WMT", "Walmart", 5.0, 100.0, sector="Consumer Staples"),
                   StockEntry("ZZZ", "Mystery", 5.0, 100.0), StockEntry("NOC", "No Cost", 5.0, None, sector="Energy")]
        db.risk_apply_positions(entries, meta={})
        for tk, ret in (("MU", "9"), ("JNJ", "4.5"), ("NEE", "-5.5"), ("WMT", "30"), ("ZZZ", "1")):
            db.risk_commit(f"default:{tk}", {"status": "ok", "last_return": ret, "last_price": str(100 + float(ret)), "last_price_ts": "2026-11-03T15:00:00+00:00"})
        db.apply_import([], [StockEntry("AMD", "Advanced Micro Devices", sector="Technology"), StockEntry("PG", "Procter & Gamble")], allow_empty=True)
        db.save_profile("AMD", {"industry": "Semiconductors"})
        return db

    def test_both_strategies_are_evaluated_with_their_own_thresholds(self):
        R = build_risk_rows(self.build())
        agg = {r["ticker"]: r for r in R["aggressive"]}
        con = {r["ticker"]: r for r in R["conservative"]}
        self.assertEqual(set(agg), {"MU", "NOC"})
        self.assertEqual(set(con), {"JNJ", "NEE"})
        mu, jnj, nee = agg["MU"], con["JNJ"], con["NEE"]
        self.assertEqual((mu["classification"], mu["status"], mu["take_profit_assess"], mu["take_profit_sell"], mu["stop_loss_assess"], mu["stop_loss_sell"]),
                         ("Aggressive", "ASSESSMENT - take profit", "+8% to +11%", "+11% or higher", "-6% to -8%", "-8% or worse"))
        self.assertEqual((jnj["status"], jnj["take_profit_assess"], jnj["take_profit_sell"], jnj["stop_loss_assess"], jnj["stop_loss_sell"]),
                         ("ASSESSMENT - take profit", "+4% to +7%", "+7% or higher", "-2% to -5%", "-5% or worse"))
        self.assertEqual((nee["status"], nee["sector"]), ("SELL TRIGGER - stop loss", "Utilities"))  # -5.5% is beyond the CONSERVATIVE -5% (would only be an assessment if aggressive)
        self.assertIn("review", nee["action"].lower())
        self.assertEqual(D(mu["unrealized_pnl"]), D(90))  # (109 - 100) x 10 shares

    def test_unclassified_and_missing_entry_price_are_flagged_not_assigned(self):
        R = build_risk_rows(self.build())
        un = {r["ticker"]: r for r in R["unclassified"]}
        self.assertEqual(set(un), {"WMT", "ZZZ"})  # Consumer Staples is not in the configured lists: review, not a guess
        self.assertTrue(all(r["status"] == "UNCLASSIFIED" and "Review needed" in r["action"] for r in un.values()))
        noc = next(r for r in R["aggressive"] if r["ticker"] == "NOC")
        self.assertEqual(noc["status"], "NO ENTRY PRICE")

    def test_considered_stocks_get_a_classification_only(self):
        R = build_risk_rows(self.build())
        c = {r["ticker"]: r for r in R["considered"]}
        self.assertEqual((c["AMD"]["classification"], c["AMD"]["take_profit_sell"]), ("Aggressive", "+11% or higher"))
        self.assertEqual(c["PG"]["classification"], "Unclassified")
        self.assertNotIn("entry_price", c["AMD"])


class Reports(unittest.TestCase):
    def build(self, extra_name=None):
        db = scenario_db()
        if extra_name:
            store(db, "2026-10-23", [(extra_name, 900000, 6, 1.0, 1)])
        db.txn_save(txn_rows("2026-10-20,MU,Buy,10,100,0\n2026-10-22,MU,Sell,5,130,1\n"))
        db.cash_set([(d, D(50000)) for d in SCENARIO], "test")
        db.risk_apply_positions([StockEntry("MU", "Micron", 5.0, 100.0, sector="Technology")])
        db.risk_commit("default:MU", {"status": "ok", "last_return": "9", "last_price": "109", "last_price_ts": "2026-11-03T15:00:00+00:00"})
        d = tempfile.mkdtemp()
        cfg = cfg_for(str(Path(d) / "t.db"), str(Path(d) / "reports"), end_date="2026-10-30")
        return db, cfg, Path(d)

    def test_dashboard_has_every_section_and_both_cash_figures(self):
        db, cfg, _ = self.build()
        page = render_html(collect(db, cfg))
        for needle in ("1. Our competition position", "2. Competitor intelligence", "3. Cash rule (10/90)", "4. Trading performance", "5. Risk management",
                       "Data &amp; limitations", "Current cash % (daily)", "Average cash % (rule metric)", "Biggest threats", "Aggressive holdings", "Historical leaderboard"):
            self.assertIn(needle, page)
        self.assertIn("COMPLIANT", page)  # 50,000 on ~1,0xx,xxx is ~4.8%
        self.assertNotIn(">None<", page)
        self.assertIn("<svg", page)

    def test_untrusted_competitor_names_cannot_inject_html_or_formulas(self):
        evil, formula = "<script>alert(1)</script>", "=HYPERLINK(\"http://x\",\"y\")"
        db, cfg, d = self.build(evil)
        store(db, "2026-10-23", [(formula, 800000, 7, 0.0, 0)])
        res = generate(db, cfg)
        page = res["dashboard"].read_text(encoding="utf-8")
        self.assertNotIn("<script", page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)
        with (res["dir"] / "competitor_metrics.csv").open(encoding="utf-8-sig") as fh:
            names = [r["username"] for r in csv.DictReader(fh)]
        self.assertIn("'" + formula, names)  # neutralised for spreadsheet programs
        self.assertNotIn(formula, names)

    def test_generate_writes_csvs_dashboard_and_workbook(self):
        db, cfg, _ = self.build()
        res = generate(db, cfg)
        names = {p.name for p in res["csv"]}
        for need in ("ranking_history.csv", "rank_pivot.csv", "value_pivot.csv", "competitor_metrics.csv", "cash_daily.csv", "trades.csv", "trade_summary.csv",
                     "risk_dashboard.csv", "transactions.csv", "limitations.csv"):
            self.assertIn(need, names)
        self.assertTrue(res["dashboard"].exists() and res["latest"].exists())
        with (res["dir"] / "ranking_history.csv").open(encoding="utf-8-sig") as fh:
            hist = list(csv.DictReader(fh))
        self.assertEqual(len(hist), 20)  # 5 accounts x 4 days, original figures
        self.assertEqual(next(r for r in hist if r["date"] == "2026-10-23" and r["username"] == "Shisa26")["value"], "1050000.00")
        with (res["dir"] / "cash_daily.csv").open(encoding="utf-8-sig") as fh:
            self.assertEqual(len(list(csv.DictReader(fh))), 4)
        try:
            import openpyxl
        except ImportError:
            self.assertIsNone(res["xlsx"])
        else:
            wb = openpyxl.load_workbook(res["xlsx"])
            self.assertIn("competitor_metrics", wb.sheetnames)

    def test_limitations_state_what_could_not_be_retrieved(self):
        db, cfg, _ = self.build()
        notes = " | ".join(collect(db, cfg).limitations)
        self.assertIn("individual competitor trades are private", notes)
        empty_db, _ = tmpdb()
        d = Path(tempfile.mkdtemp())
        notes2 = " | ".join(collect(empty_db, cfg_for(str(d / "t.db"), str(d / "r"))).limitations)
        self.assertIn("no ranking snapshots stored", notes2)
        self.assertIn("No StockTrak transactions are stored", notes2)
        page = render_html(collect(empty_db, cfg_for(str(d / "t.db"), str(d / "r"))))
        self.assertIn("is not in the stored rankings yet", page)  # an empty database still renders, without errors

    def test_history_gap_before_first_snapshot_is_reported_not_filled(self):
        db, _ = tmpdb()
        store(db, "2026-10-22", SCENARIO["2026-10-22"])
        d = Path(tempfile.mkdtemp())
        notes = " | ".join(collect(db, cfg_for(str(d / "t.db"), str(d / "r"))).limitations)
        self.assertIn("No ranking snapshot exists before 2026-10-22", notes)


class CliAndConfig(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.cfg = cfg_for(str(self.d / "bot.db"), str(self.d / "reports"))
        self.out = []

    def run_cli(self, *argv):
        return cli_main(list(argv), cfg=self.cfg, out=self.out.append)

    def test_import_ranking_cash_transactions_report_status(self):
        f = self.d / "Ranking_2026-10-23.csv"
        f.write_text(csv_text(['Shisa26,"$1,050,000.00",3,5.0,1.2,10/23/2026 - 17:00,7,1,0.1,1.0,True', 'A,"$1,078,000.00",1,7.8,1.9,10/23/2026 - 17:00,12,2,0.2,0.9,True']), encoding="utf-8")
        self.assertEqual(self.run_cli("import-ranking", str(f)), 0)
        self.assertTrue(any("2 new" in l for l in self.out))
        self.assertTrue((self.d / "competition" / "raw").glob("*.csv"))
        self.out.clear()
        self.run_cli("import-ranking", str(f))
        self.assertTrue(any("0 new, 2 already stored" in l for l in self.out))  # idempotent
        t = self.d / "TransactionHistory.csv"
        t.write_text("Symbol,TransactionType,CompanyName,Exchange,Quantity,FXRate,Currency,SecurityType,Price,Amount,CreateDate\r\nMU,Market - Buy,Micron,US,10,1.00,USD,Equities,$100.0000,-$1000.0000,10/20/2026 - 10:00\r\n")
        self.assertEqual(self.run_cli("import-transactions", str(t)), 0)
        c = self.d / "cash.csv"
        c.write_text("date,cash\n2026-10-23,52000\nbad,1\n")
        self.assertEqual(self.run_cli("import-cash", str(c)), 0)
        self.assertEqual(Database(self.cfg.db_path).cash_all()["2026-10-23"]["cash"], "52000")
        self.out.clear()
        self.assertEqual(self.run_cli("report"), 0)
        self.assertTrue((self.d / "reports" / "dashboard.html").exists())
        self.out.clear()
        self.run_cli("status")
        self.assertTrue(any("Shisa26: rank 3 of 2" in l or "rank 3" in l for l in self.out))

    def test_date_override_and_bad_files_fail_cleanly(self):
        f = self.d / "export.csv"
        f.write_text("UserName,Value\nShisa26,100\nA,200\n")
        self.assertEqual(self.run_cli("import-ranking", str(f), "--date", "2026-10-21"), 0)
        self.assertEqual(sorted({r["snapshot_date"] for r in Database(self.cfg.db_path).ranking_rows()}), ["2026-10-21"])
        bad = self.d / "bad.csv"
        bad.write_text("Foo,Bar\n1,2\n")
        self.assertEqual(self.run_cli("import-ranking", str(bad)), 1)

    def test_competition_config(self):
        c = Config.load({**GOOD, "COMPETITION_STARTING_CASH": "1000000", "COMPETITION_END_DATE": "2026-12-01", "CASH_WARN_PCT": "9"}, use_dotenv=False).competition
        self.assertEqual((c.us_name, c.start_date, c.end_date, c.starting_cash, c.cash_limit_pct, c.cash_warn_pct), ("Shisa26", "2026-10-20", "2026-12-01", D(1000000), D(10), D(9)))
        self.assertIsNone(Config.load(GOOD, use_dotenv=False).competition.starting_cash)  # never assumed
        for bad in ({"COMPETITION_START_DATE": "20-10-2026"}, {"CASH_WARN_PCT": "11"}, {"COMPETITION_STARTING_CASH": "abc"}):
            with self.assertRaises(ConfigError, msg=bad):
                Config.load({**GOOD, **bad}, use_dotenv=False)


if __name__ == "__main__":
    unittest.main()
