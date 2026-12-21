"""Pacifica x RISEx PAPER test setup (pilot.pilot_api configure-pacrise).

MOCK test data: the engine states below are hand-made, not exchange observations.
"""
import importlib
import os
import unittest
from unittest import mock


def load_api(port="18766"):
    with mock.patch.dict(os.environ, {"NB_PILOT_PORT": port}):
        import pilot.pilot_api as api

        return importlib.reload(api)


def state(*selectable):
    names = ("Lighter", "Extended", "RISEx", "Pacifica", "Hyperliquid")
    return {"wide_paper": {"workspace_choices": [
        dict(venue=v, selectable=v in selectable) for v in names]}}


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.api = load_api()

    def test_workspace_is_pacifica_and_risex_only(self):
        body = self.api.pacrise_plan(state("Lighter", "RISEx", "Pacifica"))
        self.assertEqual(body["venues"], {"Pacifica": 1000.0, "RISEx": 1000.0})
        self.assertEqual(body["strategies"], dict(funding=True, convergence=True))

    def test_pacifica_not_selectable_is_refused_with_the_switch_named(self):
        with self.assertRaises(SystemExit) as cm:
            self.api.pacrise_plan(state("Lighter", "RISEx"))
        self.assertIn("Pacifica", str(cm.exception))
        self.assertIn("NB_EXTRA_PERP_DEXES", str(cm.exception))

    def test_risex_not_selectable_is_refused(self):
        with self.assertRaises(SystemExit) as cm:
            self.api.pacrise_plan(state("Pacifica"))
        self.assertIn("RISEx", str(cm.exception))

    def test_fees_then_workspace_on_the_pilot_port(self):
        calls = []
        self.assertEqual(self.api.BASE, "http://127.0.0.1:18766")
        with mock.patch.object(self.api, "get", side_effect=lambda p: (
                {"mode": "PAPER", "pid": 1} if p == "/api/identity"
                else state("RISEx", "Pacifica"))), \
                mock.patch.object(self.api, "post", side_effect=lambda p, b: calls.append((p, b)) or {"ok": True}), \
                mock.patch("builtins.print"):
            self.api.configure_pacrise()
        self.assertEqual([p for p, _ in calls], ["/api/wide_fees", "/api/wide_workspace"])
        self.assertEqual(calls[0][1], {"fees": {"RISEx": 0.0003}})

    def test_not_paper_is_refused_before_any_change(self):
        with mock.patch.object(self.api, "get", return_value={"mode": "LIVE", "pid": 1}), \
                mock.patch.object(self.api, "post") as post:
            with self.assertRaises(SystemExit):
                self.api.configure_pacrise()
        post.assert_not_called()

    def test_live_engine_port_is_refused(self):
        with self.assertRaises(SystemExit):
            load_api("8765")


if __name__ == "__main__":
    unittest.main()
