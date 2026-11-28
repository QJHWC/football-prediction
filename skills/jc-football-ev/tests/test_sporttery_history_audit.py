"""Arithmetic audit of the six per-strategy history figures.

The bug this guards against: a draft once quoted an "average return per hit" of
2077 for the 3.0 series when the correct figure is 2869.23. Both numbers were
derived from the same settled rows, so re-reading the summary could not tell
them apart. The audit re-derives the figures from the rows and requires three
identities to hold, which pins the figure down.

No network, no money movement, temporary directories only.
"""

import contextlib
import io
import json
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import sporttery_history_audit as audit  # noqa: E402
import sporttery_poster_history as history  # noqa: E402
sys.path.pop(0)

ANCHOR = date(2026, 11, 27)
REPO_ROOT = Path(__file__).resolve().parents[3]
REAL_RECORDS = REPO_ROOT / "data" / "local_sporttery" / "2026-11-27_history_records.json"


def row(result, *, date_text="11月26日", stake=1000, gross=1900,
        selection="005 2/3球", **extra):
    base = dict(date=date_text, selection_raw=selection, stake_raw=stake,
                gross_raw=gross, result_raw=result)
    base.update(extra)
    return base


def records_from(ledger, anchor=ANCHOR):
    return history.build_records(ledger, anchor)


def identities(report, scope=None):
    items = report["identities"]
    return [i for i in items if scope is None or i["scope"] == scope]


def named(report, ident):
    found = [i for i in report["identities"] if i["id"] == ident]
    assert found, f"identity {ident} missing"
    return found


def run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = audit.main(argv)
    return code, out.getvalue(), err.getvalue()


class ThreeRowLedger(unittest.TestCase):
    """1000 -> 1900 on one HIT, two MISSes: the whole arithmetic in miniature."""

    def setUp(self):
        self.records = records_from({"series": {"3.0": [
            row("中", date_text="11月24日", gross=1900),
            row("2", date_text="11月25日", gross=1500),
            row("1", date_text="11月26日", gross=2100),
        ]}})
        self.report = audit.audit(self.records)
        self.totals = self.report["totals"]

    def test_counts_and_money(self):
        self.assertEqual(self.totals["settled"], 3)
        self.assertEqual(self.totals["hit"], 1)
        self.assertEqual(self.totals["miss"], 2)
        self.assertEqual(self.totals["staked_yuan"], 3000)
        self.assertEqual(self.totals["gross_return_on_hits_yuan"], 1900)
        # 1900 - 3000
        self.assertEqual(self.totals["net_yuan"], -1100)
        self.assertAlmostEqual(self.totals["roi"], -1100 / 3000)

    def test_average_is_gross_per_hit_not_roi_times_stake(self):
        self.assertEqual(self.totals["average_gross_return_per_hit_yuan"], 1900)
        self.assertAlmostEqual(self.totals["average_multiple_per_hit"], 1.9)
        self.assertNotAlmostEqual(self.totals["roi"] * 1000, 1900)

    def test_every_identity_holds(self):
        self.assertTrue(self.report["consistent"])
        for item in self.report["identities"]:
            self.assertTrue(item["holds"], item)

    def test_series_scope_repeats_the_totals(self):
        self.assertEqual(self.report["by_series"]["3.0"]["net_yuan"], -1100)
        self.assertAlmostEqual(
            self.report["by_series"]["3.0"]["average_multiple_per_hit"], 1.9)


class ZeroHits(unittest.TestCase):
    def test_average_is_none_and_identity_holds_vacuously(self):
        records = records_from({"series": {"单关": [
            row("3", date_text="11月24日", gross=1800),
            row("1", date_text="11月25日", gross=1700),
        ]}})
        report = audit.audit(records)
        bucket = report["by_series"]["单关"]
        self.assertEqual(bucket["hit"], 0)
        self.assertIsNone(bucket["average_gross_return_per_hit_yuan"])
        self.assertIsNone(bucket["average_multiple_per_hit"])
        self.assertEqual(bucket["gross_return_on_hits_yuan"], 0)
        self.assertEqual(bucket["net_yuan"], -2000)
        average = [i for i in report["identities"]
                   if i["id"] == audit.ID_AVERAGE and i["scope"] == "单关"][0]
        # Deliberate choice: with no HIT there is no average, so the identity's
        # left side is taken as 0 and checked against a gross total of 0. It is
        # satisfied emptily rather than by dividing by zero or by skipping the
        # check altogether.
        self.assertTrue(average["holds"])
        self.assertEqual(average["left"], 0)
        self.assertEqual(average["right"], 0)
        self.assertTrue(report["consistent"])


class TamperedHIT(unittest.TestCase):
    """A HIT whose advertised gross was blanked out is a publishing risk."""

    def setUp(self):
        self.records = records_from({"series": {"3.0": [
            row("中", date_text="11月24日", gross=3700),
            row("2", date_text="11月25日", gross=2800),
        ]}})
        # Someone deletes the gross figure but leaves the row as a HIT.
        self.records[0]["advertised_gross_return_yuan"] = 0

    def test_identity_fails(self):
        report = audit.audit(self.records)
        self.assertFalse(report["consistent"])
        failed = [i for i in report["identities"] if not i["holds"]]
        self.assertTrue(failed)
        net = [i for i in report["identities"] if i["id"] == audit.ID_NET]
        self.assertTrue(all(not i["holds"] for i in net))

    def test_cli_exits_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "records.json"
            path.write_text(history.dumps(self.records), encoding="utf-8")
            code, out, _ = run_cli(["--records", str(path)])
        self.assertEqual(code, 1)
        self.assertIn("不得发布", out)


class OpenRowsExcluded(unittest.TestCase):
    def test_pending_and_unreadable_are_not_settled(self):
        records = records_from({"series": {"战鹰": [
            row("中", date_text="11月24日", gross=1600),
            row("1", date_text="11月25日", gross=1600),
            row("期待", date_text="11月26日", gross=1600),
            row("中", date_text="11月27日", gross=1600, occluded=True),
        ]}})
        report = audit.audit(records)
        bucket = report["by_series"]["战鹰"]
        self.assertEqual(bucket["settled"], 2)
        self.assertEqual(bucket["hit"], 1)
        self.assertEqual(bucket["miss"], 1)
        self.assertEqual(bucket["staked_yuan"], 2000)
        self.assertEqual(bucket["net_yuan"], -400)
        self.assertTrue(report["consistent"])

    def test_a_series_of_only_open_rows_is_empty_not_a_crash(self):
        records = records_from({"series": {"高进球": [
            row("期待", date_text="11月26日", gross=1800),
        ]}})
        report = audit.audit(records)
        bucket = report["by_series"]["高进球"]
        self.assertEqual(bucket["settled"], 0)
        self.assertIsNone(bucket["roi"])
        self.assertIsNone(bucket["average_gross_return_per_hit_yuan"])
        self.assertTrue(report["consistent"])
        self.assertTrue(report["warnings"])


class MarkdownWording(unittest.TestCase):
    def setUp(self):
        self.markdown = audit.render_markdown(audit.audit(records_from(
            {"series": {"3.0": [row("中", date_text="11月24日", gross=3700)]}})))

    def test_contains_the_two_required_warnings_verbatim(self):
        self.assertIn("不是该系列的平均 SP", self.markdown)
        self.assertIn("永远不要用 ROI × 1000 反推", self.markdown)

    def test_table_has_the_required_columns_and_total_row(self):
        for column in ("已结算", "命中", "投入", "命中返奖合计", "净额", "ROI",
                       "平均命中返奖", "平均倍数"):
            self.assertIn(column, self.markdown)
        self.assertIn("| 合计 |", self.markdown)
        self.assertIn("| 3.0 |", self.markdown)
        self.assertIn("✅", self.markdown)
        self.assertIn("## 口径", self.markdown)


class RealDataRegression(unittest.TestCase):
    """The frozen 2026-11-27 ledger; this is the figure that must never drift."""

    @classmethod
    def setUpClass(cls):
        if not REAL_RECORDS.exists():
            raise unittest.SkipTest(f"real ledger absent: {REAL_RECORDS}")
        cls.records = history.loads(REAL_RECORDS.read_text(encoding="utf-8"))
        cls.report = audit.audit(cls.records)

    def test_totals(self):
        totals = self.report["totals"]
        self.assertEqual(totals["settled"], 124)
        self.assertEqual(totals["hit"], 81)
        self.assertEqual(totals["miss"], 43)
        self.assertEqual(totals["staked_yuan"], 124000)
        self.assertEqual(totals["net_yuan"], 34500)
        self.assertTrue(self.report["consistent"])

    def test_series_3_0_average_is_2869_23_not_2077(self):
        bucket = self.report["by_series"]["3.0"]
        self.assertAlmostEqual(
            round(bucket["average_gross_return_per_hit_yuan"], 2), 2869.23, places=2)
        self.assertAlmostEqual(
            round(bucket["average_multiple_per_hit"], 4), 2.8692, places=4)
        self.assertNotAlmostEqual(
            round(bucket["average_gross_return_per_hit_yuan"]), 2077)

    def test_gross_per_hit_identity_holds_for_every_series(self):
        # avg * hit == gross == net + staked. This is the check that would have
        # rejected 2077: 2077 * 13 = 27001, not the 37300 the rows actually sum to.
        for name, bucket in self.report["by_series"].items():
            with self.subTest(series=name):
                expected = bucket["net_yuan"] + bucket["staked_yuan"]
                self.assertLess(
                    abs(bucket["average_gross_return_per_hit_yuan"] * bucket["hit"]
                        - expected), 1e-6)
        for item in self.report["identities"]:
            self.assertTrue(item["holds"], item)


class CommandLine(unittest.TestCase):
    def setUp(self):
        self.ledger = {"series": {
            "3.0": [row("中", date_text="11月24日", gross=1900),
                    row("1", date_text="11月25日", gross=1500)],
            "单关": [row("2", date_text="11月25日", gross=1700)],
        }}

    def test_records_with_md_writes_both_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            records_path = Path(tmp) / "records.json"
            records_path.write_text(history.dumps(records_from(self.ledger)),
                                    encoding="utf-8")
            md_path = Path(tmp) / "audit.md"
            json_path = Path(tmp) / "audit.json"
            code, out, _ = run_cli(["--records", str(records_path),
                                    "--md", str(md_path), "--out", str(json_path)])
            self.assertEqual(code, 0)
            self.assertTrue(md_path.exists())
            self.assertEqual(md_path.read_text(encoding="utf-8"), out)
            written = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertTrue(written["consistent"])

    def test_ledger_with_anchor_builds_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "ledger.json"
            ledger_path.write_text(json.dumps(self.ledger, ensure_ascii=False),
                                   encoding="utf-8")
            code, out, _ = run_cli(["--ledger", str(ledger_path),
                                    "--anchor", "2026-11-27"])
        self.assertEqual(code, 0)
        self.assertIn("| 合计 |", out)
        self.assertIn("3.0", out)

    def test_no_source_is_an_argparse_error(self):
        with self.assertRaises(SystemExit) as caught:
            with contextlib.redirect_stderr(io.StringIO()):
                audit.main([])
        self.assertEqual(caught.exception.code, 2)

    def test_both_sources_rejected(self):
        with self.assertRaises(SystemExit) as caught:
            with contextlib.redirect_stderr(io.StringIO()):
                audit.main(["--records", "a.json", "--ledger", "b.json"])
        self.assertEqual(caught.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
