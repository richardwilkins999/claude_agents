"""Per-agent unit tests: validate every agent definition in ~/.claude/agents
and enforce role-specific safety invariants (paper-only, approval gate,
never-delete, correct output paths, tool permissions).

These read the REAL agent files so a bad edit is caught. Run:
  python3 -m unittest tests.test_agents -v
"""
import re
import unittest
from pathlib import Path

AGENTS = Path.home() / ".claude" / "agents"


def load(name):
    text = (AGENTS / f"{name}.md").read_text()
    m = re.match(r"^---\n(.*?)\n---\n(.*)", text, re.S)
    assert m, f"{name}: no frontmatter"
    meta = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip()
    return meta, m.group(2), text


TRADING = ["trading-researcher", "fundamental-analyst", "technical-analyst",
           "news-analyst", "bull-researcher", "bear-researcher",
           "trading-executor", "portfolio-tracker"]
ALL = TRADING + ["job-hunter", "media-librarian", "resume-writer"]


class TestEveryAgentWellFormed(unittest.TestCase):
    def test_frontmatter_and_fields(self):
        for name in ALL:
            with self.subTest(agent=name):
                self.assertTrue((AGENTS / f"{name}.md").is_file(), f"{name} missing")
                meta, body, _ = load(name)
                self.assertEqual(meta.get("name"), name, "name must match filename")
                self.assertTrue(meta.get("description"), "needs a description")
                self.assertGreater(len(body.strip()), 200, "needs a real system prompt")

    def test_trading_agents_scope_their_tools(self):
        # trading agents restrict tools deliberately (safety + correct dispatch);
        # the non-trading agents may omit `tools:` to inherit all tools.
        for name in TRADING:
            with self.subTest(agent=name):
                meta, _, _ = load(name)
                self.assertIn("tools", meta, f"{name} must scope its tools")
                self.assertTrue(meta["tools"].strip())

    def test_model_assignments(self):
        want = {"trading-researcher": "sonnet", "fundamental-analyst": "sonnet",
                "technical-analyst": "sonnet", "news-analyst": "haiku",
                "bull-researcher": "sonnet", "bear-researcher": "sonnet",
                "trading-executor": "sonnet", "portfolio-tracker": "sonnet",
                "media-librarian": "haiku"}
        for name, model in want.items():
            with self.subTest(agent=name):
                meta, _, _ = load(name)
                self.assertEqual(meta.get("model"), model)


class TestExecutorSafety(unittest.TestCase):
    def setUp(self):
        self.meta, self.body, self.text = load("trading-executor")
        self.low = self.text.lower()

    def test_paper_only_and_no_live_endpoint(self):
        self.assertIn("paper", self.low)
        self.assertNotIn("api.alpaca.markets/v2/orders", self.text)  # live REST
        self.assertIn("paper-api.alpaca.markets", self.text)

    def test_requires_token_verification(self):
        self.assertIn("verify-approval", self.text)
        self.assertIn("approval_token", self.text)

    def test_stop_loss_is_primary(self):
        self.assertRegex(self.low, r"stop.?loss.*primary|primary.*stop")

    def test_records_fills_via_server_not_hand_edit(self):
        self.assertIn("execute-fill", self.text)

    def test_position_limit(self):
        self.assertIn("5%", self.text)


class TestScreenerCannotWriteTheses(unittest.TestCase):
    def test_forbidden_from_theses_and_approval(self):
        _, _, text = load("trading-researcher")
        low = text.lower()
        self.assertIn("never write", low)
        self.assertIn("theses", low)
        # must not be allowed to set approval
        self.assertRegex(low, r"never.*approved|approval belongs to richard")


class TestAnalystsOutput(unittest.TestCase):
    OUT = {"fundamental-analyst": "fundamentals.md",
           "technical-analyst": "technicals.md",
           "news-analyst": "sentiment.md"}

    def test_write_to_analysis_dir_with_signed_report(self):
        for name, fname in self.OUT.items():
            with self.subTest(agent=name):
                _, _, text = load(name)
                self.assertIn("analysis/", text)
                self.assertIn(fname, text)
                self.assertIn("conviction", text.lower())
                self.assertIn("signal", text.lower())

    def test_technical_uses_real_ohlcv(self):
        _, _, text = load("technical-analyst")
        self.assertIn("yahoo", text.lower())
        self.assertRegex(text.lower(), r"never invent|real ohlcv|real price")


class TestDebateOrdering(unittest.TestCase):
    def test_bull_reads_analysts(self):
        _, _, text = load("bull-researcher")
        self.assertIn("bull.md", text)
        self.assertIn("fundamentals.md", text)

    def test_bear_rebuts_bull(self):
        _, _, text = load("bear-researcher")
        self.assertIn("bull.md", text.lower())
        self.assertIn("bear.md", text)
        self.assertRegex(text.lower(), r"rebut|second|after bull")


class TestTrackerContract(unittest.TestCase):
    def test_strict_json_ledger(self):
        _, _, text = load("portfolio-tracker")
        self.assertIn("ledger.json", text)
        self.assertIn("json", text.lower())
        self.assertRegex(text.lower(), r"valid json|strictly valid")
        self.assertIn("never place", text.lower())  # read-only


class TestMediaNeverDeletes(unittest.TestCase):
    def test_quarantine_not_delete(self):
        _, _, text = load("media-librarian")
        low = text.lower()
        self.assertIn("never delete", low)
        self.assertIn("quarantine", low)


class TestDashboardToolPermissions(unittest.TestCase):
    """The bug that started this: dashboard-dispatched agents must be granted
    the tools their definition needs (WebSearch/WebFetch/Bash/Write)."""
    def test_pipeline_agents_have_web_and_write(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "dash_server2", Path(__file__).resolve().parent.parent / "server.py")
        srv = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(srv)
        need = {
            "fundamental-analyst": ["WebSearch", "WebFetch", "Write", "Bash"],
            "technical-analyst": ["WebFetch", "Write", "Bash"],
            "news-analyst": ["WebSearch", "WebFetch", "Write"],
            "bull-researcher": ["Read", "Write"],
            "bear-researcher": ["Read", "Write"],
        }
        for agent, tools in need.items():
            granted = srv.ALLOWED_TOOLS.get(agent, srv.DEFAULT_TOOLS)
            for t in tools:
                with self.subTest(agent=agent, tool=t):
                    self.assertIn(t, granted,
                                  f"{agent} dispatched without {t}")


if __name__ == "__main__":
    unittest.main()
