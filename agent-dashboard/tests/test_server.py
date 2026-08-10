"""Offline unit tests for the dashboard server's core logic.

Imports server.py as a module and redirects all its data-file paths to a
temp dir, so tests touch NO real accounts/theses/ledger and need NO network
(FX and Jarvis calls are stubbed). Run: python3 -m unittest -v
"""
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
DASH = HERE.parent

# import server.py without running its __main__ (server never starts)
spec = importlib.util.spec_from_file_location("dash_server", DASH / "server.py")
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)


class Base(unittest.TestCase):
    """Redirect every data path into a fresh temp dir per test."""
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        pf = self.tmp / "portfolio"
        pf.mkdir(parents=True)
        (self.tmp / "theses").mkdir()
        (self.tmp / "analysis").mkdir()
        (self.tmp / "agents").mkdir()
        server.PORTFOLIO_DIR = pf
        server.ACCOUNTS_FILE = pf / "accounts.json"
        server.ALERTS_FILE = pf / "alerts.json"
        server.APPROVALS_FILE = pf / "approvals.json"
        server.THESES_DIR = self.tmp / "theses"
        server.ANALYSIS_DIR = self.tmp / "analysis"
        server.AGENT_DIR = self.tmp / "agents"
        server.MODELS_FILE = self.tmp / "models.json"
        server.market_cache = {}
        # never hit the network or Jarvis in unit tests
        server.fx_rate = lambda frm, to: (1.0 if frm == to else self.FX.get((frm, to)))
        server.jarvis_up = lambda: True
        server.ask_jarvis_async = lambda *a, **k: None
        self.FX = {("SGD", "USD"): 0.78, ("HKD", "USD"): 0.13}

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_thesis(self, name, extra=""):
        (server.THESES_DIR / name).write_text(
            "---\nticker: TEST\ndirection: buy\nentry: 10.00\n"
            "stop-loss: 9.00\nbroker: alpaca\napproved: pending\n"
            + extra + "---\nbody\n")


class TestFees(Base):
    def test_flat_fee(self):
        server.save_accounts({"alpaca": {"fee_model": {"type": "flat", "per_trade": 0.99}}})
        self.assertEqual(server.estimate_fee("alpaca", 5000), 0.99)

    def test_pct_fee_above_min(self):
        server.save_accounts({"saxo": {"fee_model": {"type": "pct", "pct": 0.001, "min": 5}}})
        self.assertEqual(server.estimate_fee("saxo", 100000), 100.0)  # 0.1%

    def test_pct_fee_hits_min(self):
        server.save_accounts({"saxo": {"fee_model": {"type": "pct", "pct": 0.0008, "min": 5}}})
        self.assertEqual(server.estimate_fee("saxo", 1000), 5.0)  # floor


class TestCurrency(Base):
    def test_ticker_currency_suffixes(self):
        cases = {"D05.SI": "SGD", "0700.HK": "HKD", "7203.T": "JPY",
                 "SHEL.L": "GBp", "BHP.AX": "AUD", "SAP.DE": "EUR",
                 "MC.PA": "EUR", "TCS.NS": "INR", "AAPL": "USD", "NVDA": "USD"}
        for sym, cur in cases.items():
            self.assertEqual(server.ticker_currency(sym), cur, sym)


class TestExecuteFill(Base):
    def setUp(self):
        super().setUp()
        server.save_accounts({
            "alpaca": {"currency": "USD", "cash": 100000.0, "fees_paid": 0.0,
                       "fee_model": {"type": "flat", "per_trade": 0.0}},
            "saxo": {"currency": "USD", "cash": 100000.0, "fees_paid": 0.0,
                     "fee_model": {"type": "pct", "pct": 0.0008, "min": 5.0}},
        })

    def test_usd_buy_debits_cash(self):
        body, code = server.execute_fill(
            {"broker": "alpaca", "ticker": "AAPL", "side": "buy",
             "qty": 10, "price": 100})
        self.assertEqual(code, 200)
        self.assertEqual(body["cash"], 99000.0)   # 10*100, no fee

    def test_foreign_buy_uses_fx_and_fee(self):
        body, code = server.execute_fill(
            {"broker": "saxo", "ticker": "D05.SI", "side": "buy",
             "qty": 10, "price": 75})  # 750 SGD * 0.78 = 585 + $5 fee
        self.assertEqual(code, 200)
        self.assertAlmostEqual(body["notional_base"], 585.0, places=2)
        self.assertEqual(body["fee"], 5.0)
        self.assertAlmostEqual(body["cash"], 100000 - 585 - 5, places=2)

    def test_sell_credits_cash(self):
        server.execute_fill({"broker": "alpaca", "ticker": "AAPL",
                             "side": "buy", "qty": 10, "price": 100})
        body, _ = server.execute_fill({"broker": "alpaca", "ticker": "AAPL",
                                       "side": "sell", "qty": 10, "price": 110})
        self.assertEqual(body["cash"], 99000 + 1100)  # sold 10@110

    def test_insufficient_cash_rejected(self):
        body, code = server.execute_fill(
            {"broker": "alpaca", "ticker": "AAPL", "side": "buy",
             "qty": 100000, "price": 100})
        self.assertEqual(code, 400)
        self.assertIn("insufficient", body["error"])

    def test_bad_input_rejected(self):
        _, code = server.execute_fill({"broker": "alpaca", "side": "buy"})
        self.assertEqual(code, 400)


class TestApprovalGate(Base):
    def test_approve_mints_token_and_records(self):
        self.write_thesis("t1.md")
        body, code = server.thesis_action("t1.md", "approve", size_usd=500)
        self.assertEqual(code, 200)
        appr = server.load_approvals()
        self.assertIn("t1.md", appr)
        self.assertEqual(appr["t1.md"]["status"], "approved")
        self.assertIn("approval_token:", (server.THESES_DIR / "t1.md").read_text())

    def test_verify_with_correct_token(self):
        self.write_thesis("t2.md")
        server.thesis_action("t2.md", "approve", size_usd=500)
        tok = server.load_approvals()["t2.md"]["token"]
        body, code = server.verify_approval("t2.md", tok)
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["size_usd"], 500)

    def test_verify_wrong_token_refused(self):
        self.write_thesis("t3.md")
        server.thesis_action("t3.md", "approve")
        body, code = server.verify_approval("t3.md", "deadbeef")
        self.assertEqual(code, 403)
        self.assertFalse(body["ok"])

    def test_verify_no_record_refused(self):
        # a spoofed approval with no server-minted token = rejected
        body, code = server.verify_approval("ghost.md", "anything")
        self.assertEqual(code, 403)

    def test_reject_clears_record(self):
        self.write_thesis("t4.md")
        server.thesis_action("t4.md", "approve")
        server.thesis_action("t4.md", "reject")
        self.assertNotIn("t4.md", server.load_approvals())

    def test_executed_then_reverify_is_duplicate(self):
        self.write_thesis("t5.md")
        server.thesis_action("t5.md", "approve")
        tok = server.load_approvals()["t5.md"]["token"]
        server.verify_approval("t5.md", tok)          # -> executing
        # mark executed via a fill
        server.save_accounts({"alpaca": {"currency": "USD", "cash": 100000.0,
                              "fees_paid": 0.0, "fee_model": {"type": "flat", "per_trade": 0.0}}})
        server.execute_fill({"broker": "alpaca", "ticker": "TEST", "side": "buy",
                             "qty": 1, "price": 10, "thesis": "t5.md"})
        self.assertEqual(server.load_approvals()["t5.md"]["status"], "executed")
        _, code = server.verify_approval("t5.md", tok)
        self.assertEqual(code, 409)  # cannot execute twice


class TestAccounts(Base):
    def setUp(self):
        super().setUp()
        server.save_accounts({"alpaca": {"currency": "USD", "cash": 1000.0,
                              "deposits": [], "fee_model": {"type": "flat", "per_trade": 0}}})

    def test_deposit(self):
        body, code = server.account_action("alpaca", "deposit", 500)
        self.assertEqual(body["cash"], 1500.0)

    def test_withdraw_ok(self):
        body, _ = server.account_action("alpaca", "withdraw", 300)
        self.assertEqual(body["cash"], 700.0)

    def test_withdraw_insufficient(self):
        _, code = server.account_action("alpaca", "withdraw", 99999)
        self.assertEqual(code, 400)

    def test_unknown_broker(self):
        _, code = server.account_action("nope", "deposit", 1)
        self.assertEqual(code, 404)


class TestAlerts(Base):
    def test_add_valid_rule(self):
        body, code = server.alerts_action(
            {"action": "add", "ticker": "nvda", "type": "below_price", "value": "205"})
        self.assertEqual(code, 200)
        self.assertEqual(body["rules"][0]["ticker"], "NVDA")  # uppercased
        self.assertEqual(body["rules"][0]["value"], 205.0)

    def test_add_bad_type_rejected(self):
        _, code = server.alerts_action(
            {"action": "add", "ticker": "X", "type": "nonsense", "value": "1"})
        self.assertEqual(code, 400)

    def test_toggle_and_delete(self):
        server.alerts_action({"action": "add", "ticker": "X",
                              "type": "below_price", "value": "1"})
        rid = server.load_alerts()["rules"][0]["id"]
        server.alerts_action({"action": "toggle", "id": rid})
        self.assertFalse(server.load_alerts()["rules"][0]["enabled"])
        server.alerts_action({"action": "delete", "id": rid})
        self.assertEqual(server.load_alerts()["rules"], [])


class TestFrontmatter(Base):
    def test_parse(self):
        meta, body = server.parse_frontmatter("---\na: 1\nb: two\n---\nhello\n")
        self.assertEqual(meta["a"], "1")
        self.assertEqual(meta["b"], "two")
        self.assertEqual(body.strip(), "hello")

    def test_fm_set_replaces_and_appends(self):
        self.assertIn("approved: yes", server._fm_set("approved: no", "approved", "yes"))
        self.assertIn("x: 1", server._fm_set("a: b", "x", "1"))


class TestReadAnalysis(Base):
    def test_stem_aliasing(self):
        d = server.ANALYSIS_DIR / "AAA"
        d.mkdir()
        (d / "technical.md").write_text("---\nsignal: bullish\n---\nx")   # alias
        (d / "news.md").write_text("---\nsignal: bearish\n---\ny")        # alias
        reps = {r["file"] for r in server.read_analysis("AAA")}
        self.assertIn("technicals", reps)  # normalized
        self.assertIn("sentiment", reps)   # normalized


class TestModels(Base):
    def test_options_and_set(self):
        server.save_models(json.loads(json.dumps(server.DEFAULT_MODELS)))
        self.assertIn("opus", server.model_options())
        (server.AGENT_DIR / "news-analyst.md").write_text(
            "---\nname: news-analyst\ntools: Read\n---\nx")
        body, code = server.set_agent_model("news-analyst", "haiku")
        self.assertEqual(code, 200)
        self.assertIn("model: haiku", (server.AGENT_DIR / "news-analyst.md").read_text())

    def test_reject_unknown_model(self):
        server.save_models(json.loads(json.dumps(server.DEFAULT_MODELS)))
        _, code = server.set_agent_model("news-analyst", "gpt-9")
        self.assertEqual(code, 400)


if __name__ == "__main__":
    unittest.main()
