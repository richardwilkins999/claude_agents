"""Live smoke tests against the running dashboard (:7787) and Jarvis (:7788).

Read-only: verifies routes serve, endpoints return the right shape, FX works,
and the safety endpoints behave. Touches NO real money (does not place fills
or approvals). Skips gracefully if the services aren't running. Run:
  python3 -m unittest tests.test_live -v
"""
import json
import unittest
import urllib.error
import urllib.request

DASH = "http://127.0.0.1:7787"
JARVIS = "http://127.0.0.1:7788"


def get(url, timeout=8):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.status, json.load(r)


def code(url, timeout=8):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status
    except urllib.error.HTTPError as e:
        e.close()
        return e.code


def dashboard_up():
    try:
        code(DASH + "/api/agents", 4)
        return True
    except Exception:
        return False


@unittest.skipUnless(dashboard_up(), "dashboard not running on :7787")
class TestRoutes(unittest.TestCase):
    def test_pages_serve(self):
        for p in ["/", "/control", "/markets", "/trading", "/portfolio",
                  "/agent/trading-executor", "/agent/jarvis"]:
            with self.subTest(page=p):
                self.assertEqual(code(DASH + p), 200)

    def test_unknown_agent_404(self):
        self.assertEqual(code(DASH + "/agent/does-not-exist"), 404)


@unittest.skipUnless(dashboard_up(), "dashboard not running")
class TestApiShapes(unittest.TestCase):
    def test_agents(self):
        _, d = get(DASH + "/api/agents")
        names = {a["name"] for a in d["agents"]}
        self.assertIn("trading-executor", names)
        self.assertIn("fundamental-analyst", names)

    def test_accounts_have_three_venues(self):
        _, d = get(DASH + "/api/accounts")
        self.assertEqual({"alpaca", "saxo", "moomoo"}, set(d.keys()))
        for v in d.values():
            self.assertIn("cash", v)
            self.assertIn("fee_model", v)

    def test_mcp_status_three_brokers(self):
        _, d = get(DASH + "/api/mcp-status")
        self.assertEqual({"alpaca", "saxo", "moomoo"}, set(d.keys()))

    def test_watcher_health_shape(self):
        _, d = get(DASH + "/api/watcher-health")
        self.assertIn("ok", d)
        self.assertIn("note", d)

    def test_exchanges_list(self):
        _, d = get(DASH + "/api/exchange?code=SGX")
        self.assertEqual(d["cur"], "SGD")
        self.assertTrue(any(s["symbol"] == "D05.SI" for s in d["symbols"]))

    def test_full_exchange_listing_price_sorted(self):
        # full SGX listing sorted by price ascending — cheapest first
        _, d = get(DASH + "/api/exchange-full?code=SGX&sort=price&dir=asc&size=10", 25)
        if "error" in d:
            self.skipTest("screener unavailable (network/crumb)")
        self.assertGreater(d["total"], 100)         # SGX has hundreds of names
        prices = [r["price"] for r in d["rows"] if r["price"] is not None]
        self.assertEqual(prices, sorted(prices))    # ascending order held


@unittest.skipUnless(dashboard_up(), "dashboard not running")
class TestLiveFX(unittest.TestCase):
    """Exercises the real Yahoo FX path (network)."""
    def test_usd_identity(self):
        _, d = get(DASH + "/api/fx?from=USD&to=USD")
        self.assertEqual(d["rate"], 1.0)

    def test_sgd_usd_plausible(self):
        _, d = get(DASH + "/api/fx?from=SGD&to=USD")
        if d.get("rate"):  # network may be unavailable
            self.assertTrue(0.5 < d["rate"] < 1.0, d["rate"])


@unittest.skipUnless(dashboard_up(), "dashboard not running")
class TestGateEndpointSafety(unittest.TestCase):
    def test_spoofed_verify_refused(self):
        # a token with no server record must be refused (403)
        self.assertEqual(
            code_post(DASH + "/api/verify-approval",
                      {"file": "nonexistent-thesis.md", "token": "spoof"}), 403)

    def test_execute_fill_bad_input_rejected(self):
        self.assertEqual(
            code_post(DASH + "/api/execute-fill", {"broker": "alpaca"}), 400)


def code_post(url, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            return r.status
    except urllib.error.HTTPError as e:
        e.close()
        return e.code


def orch_up(port):
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/status", timeout=4).read()
        return True
    except Exception:
        return False


@unittest.skipUnless(orch_up(7788) and orch_up(7789), "Claire/Bob not running")
class TestOrchestrators(unittest.TestCase):
    def test_claire_and_bob_status(self):
        for port in (7788, 7789):
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/status", timeout=6) as r:
                d = json.load(r)
            self.assertIn("busy", d)
            self.assertIn("session_id", d)  # durability field present


if __name__ == "__main__":
    unittest.main()
