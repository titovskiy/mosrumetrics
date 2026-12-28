"""Проверки логики показаний и запасного пути Мосэнергосбыта."""

import datetime
import importlib.util
import os
import sys
import types
import unittest

PKG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "custom_components", "mosrumetrics")
pkg = types.ModuleType("mr")
pkg.__path__ = [PKG]
sys.modules["mr"] = pkg


def load(name):
    spec = importlib.util.spec_from_file_location(f"mr.{name}", os.path.join(PKG, f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


load("const")
api = load("api")
readings = load("readings")


class Logic(unittest.TestCase):
    def test_period(self):
        self.assertEqual(api.submission_period(datetime.date(2027, 1, 3)), "2026-12-31")
        self.assertEqual(api.submission_period(datetime.date(2026, 2, 4)), "2026-02-28")

    def test_mes_submission(self):
        client = api.MosRuClient()
        calls = {}
        replies = {"checkNewUser": {"NN_ANS_CHECK_USR": "1"}, "checkShetch": {"ID_KNG": "9", "SCHEMA": "s"},
                   "checkTransPok": {"KD_RESULT": "0"}, "doTransPok": {"KD_RESULT": "0"}}
        client._mes = lambda action, params: calls.setdefault(action, params) and replies[action]
        client.send_mes_electricity("12345-678-90", "777", {"T1": 10, "T2": 20})
        self.assertEqual(calls["doTransPok"], {"nm_abn": "678", "id_kng": "9", "schema": "s",
                                               "vl_pok_t1": 10, "vl_pok_t2": 20, "vl_pok_t3": 0})

    def preview(self, sources, **kw):
        portal = {
            "water": {"1": {"id": 1, "num": "a", "label": "ХВС", "previous": 100.5, "blocked": "", "max_delta": None}},
            "electricity": {"blocked": "", "tariffs": {
                "T1": {"previous": 10, "done": False}, "T2": {"previous": 20, "done": False}}},
        }
        bindings = {"water:1": "s.a", "electricity:T1": "s.b", "electricity:T2": "s.c"}
        opts = dict(period="2026-12-31", fractional=False, max_water=50, max_power=2000, mes=False)
        opts.update(kw)
        return portal, readings.build_preview(portal, bindings, sources, **opts)

    def test_validation(self):
        portal, p = self.preview({"water:1": 100.7, "electricity:T1": 15, "electricity:T2": 5})
        self.assertEqual([i["value"] for i in p["items"]], [100.7])
        self.assertEqual(len(p["skipped"]), 2)
        self.assertIsNone(readings.verify_unchanged(p, portal, "2026-12-31"))
        portal["water"]["1"]["previous"] = 101
        self.assertIsNotNone(readings.verify_unchanged(p, portal, "2026-12-31"))
        _, p = self.preview({"water:1": 200, "electricity:T1": 15, "electricity:T2": 25})
        self.assertEqual(len(p["items"]), 2)

    def test_units(self):
        self.assertAlmostEqual(readings.convert("water", 1500, "L"), 1.5)
        with self.assertRaises(readings.ReadingError):
            readings.convert("electricity", 1, "W")


if __name__ == "__main__":
    unittest.main()
