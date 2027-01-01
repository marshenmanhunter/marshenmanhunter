"""Views: regroup a watch's saved listings by title words, on the fly, with no API call.

A RAM watch tracks SODIMM and DIMM as models. A "Speed" view regroups the same saved listings
into 4800 / 5600 / 6000 by title words, with a median, lowest price, count and a daily line per
group, rebuilt from saved prices. The Cheapest now tab filters by model or by view group.
"""

import os
import tempfile
import unittest
from datetime import timedelta

from pricewatch.config import build_item
from pricewatch.listing import Listing
from pricewatch.store import Store

from test_pricewatch import T0

SPEED = {"name": "Speed", "groups": [{"name": "4800", "words": ["4800", "38400"]},
                                     {"name": "5600", "words": "5600, 44800"},
                                     {"name": "6000", "words": []}]}


def lst(n, total, title):
    return Listing(item_id=f"v1|{n}|0", title=title, url=f"https://ebay.example/{n}", price=total, shipping=0.0,
                   total=total, currency="USD", condition="Used")


def ram_titles():
    out = []
    for i in range(5):
        out.append(lst(i, 80 + i, f"Crucial 32GB DDR5 4800MHz SODIMM {i}"))
        out.append(lst(10 + i, 100 + i, f"Kingston 32GB DDR5-5600 SODIMM {i}"))
        out.append(lst(20 + i, 120 + i, f"G.Skill 32GB PC5-48000 DIMM 6000 {i}"))
    out.append(lst(30, 90, "Samsung 32GB PC5-44800 laptop memory"))  # 5600 by its PC5 number
    out.append(lst(31, 70, "32GB DDR5 kit, fast"))  # no speed: Other
    out.append(lst(32, 75, "Corsair 32GB DDR5 56000 typo"))  # 56000 is not 5600: Other
    return out


class ConfigTest(unittest.TestCase):
    def test_views_are_cleaned(self):
        it = build_item({}, {"name": "RAM", "query": "32gb ddr5", "views": [SPEED]})
        g = it.views[0]["groups"]
        self.assertEqual([x["words"] for x in g], [["4800", "38400"], ["5600", "44800"], ["6000"]])

    def test_bad_views_are_refused(self):
        for views in ([{"name": "", "groups": [{"name": "a"}]}], [{"name": "Speed", "groups": []}],
                      [SPEED, dict(SPEED)], [{"name": "X", "groups": [{"name": "a"}, {"name": "a"}]}]):
            with self.assertRaises(ValueError, msg=views):
                build_item({}, {"name": "RAM", "query": "32gb ddr5", "views": views})

    def test_views_do_not_change_the_search(self):
        a = build_item({}, {"name": "RAM", "query": "32gb ddr5"})
        b = build_item({}, {"name": "RAM", "query": "32gb ddr5", "views": [SPEED]})
        self.assertEqual(a.search_signature(), b.search_signature())


class ClassifyTest(unittest.TestCase):
    def test_first_matching_group_wins_and_numbers_match_whole(self):
        from pricewatch import views

        v = build_item({}, {"name": "RAM", "query": "q", "views": [SPEED]}).views[0]
        self.assertEqual(views.classify("DDR5-5600 CL46", v), "5600")
        self.assertEqual(views.classify("PC5-38400 SODIMM", v), "4800")
        self.assertEqual(views.classify("6000MHz CL30", v), "6000")
        self.assertIsNone(views.classify("DDR5 56000", v))
        self.assertIsNone(views.classify("32GB DDR5", v))


class ComputeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "t.db"))
        self.view = build_item({}, {"name": "RAM", "query": "q", "views": [SPEED]}).views[0]

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def scan(self, key, rows, ts):
        self.store.upsert_listings(key, rows, ts)
        self.store.mark_gone(key, {r.item_id for r in rows}, ts)
        self.store.record_run(key, ts, len(rows), len(rows), True, None)

    def test_groups_now_and_per_day(self):
        from pricewatch import views

        rows = ram_titles()
        self.scan("ram", rows, T0)
        cheaper = [lst(int(r.item_id.split("|")[1]), r.total - 10, r.title) if "5600" in r.title else r for r in rows]
        self.scan("ram", cheaper, T0 + timedelta(days=1))
        out = views.compute(self.store, ["ram"], self.view, None, (T0 + timedelta(days=1)).date())
        by = {r["name"]: r for r in out["rows"]}
        self.assertEqual([r["name"] for r in out["rows"]], ["4800", "5600", "6000"])
        self.assertEqual(by["4800"]["listings"], 5)
        self.assertEqual(by["5600"]["listings"], 6)  # 5 "5600" titles and one PC5-44800
        self.assertEqual(by["6000"]["lowest"], 120)
        self.assertEqual(out["other"], 2)
        self.assertEqual(out["total"], 18)
        # the 5600 line drops by $10 on day two, rebuilt from saved prices
        s = dict(by["5600"]["series"])
        self.assertEqual(s[T0.date().isoformat()] - s[(T0 + timedelta(days=1)).date().isoformat()], 10)
        self.assertEqual(len(by["4800"]["series"]), 2)

    def test_gone_listings_leave_the_line_and_models_pool(self):
        from pricewatch import views

        rows = ram_titles()
        sodimm = [r for r in rows if "SODIMM" in r.title]
        dimm = [r for r in rows if "SODIMM" not in r.title]
        self.scan("ram--sodimm", sodimm, T0)
        self.scan("ram--dimm", dimm, T0)
        self.scan("ram--sodimm", [r for r in sodimm if "4800" not in r.title], T0 + timedelta(days=2))
        out = views.compute(self.store, ["ram--sodimm", "ram--dimm"], self.view, None, (T0 + timedelta(days=2)).date())
        by = {r["name"]: r for r in out["rows"]}
        self.assertEqual(by["4800"]["listings"], 0)
        self.assertEqual(by["6000"]["listings"], 5)  # from the DIMM model
        self.assertEqual([d for d, _ in by["4800"]["series"]], [T0.date().isoformat()])  # gone after day one


class WebTest(unittest.TestCase):
    def setUp(self):
        from test_models import WebModelsTest

        self.h = WebModelsTest("test_old_watch_page_has_no_models")
        self.h.setUp()
        self.call = self.h.call

    def tearDown(self):
        self.h.tearDown()

    def test_page_carries_views_and_cheapest_filters(self):
        from pricewatch import configedit, service

        settings = {"name": "GPUs", "query": "graphics card", "max_price": 1200, "baseline": "asking",
                    "views": [{"name": "Kind", "groups": [{"name": "Card", "words": ["graphics card"]}, {"name": "Cooler", "words": ["cooler"]}]}]}
        code, r = self.call("POST", "/api/items", {"values": settings})
        self.assertEqual(code, 200, r)
        self.h.svc.scan_once({"gpus"})
        code, d = self.call("GET", "/api/items/gpus")
        self.assertEqual(code, 200, d)
        self.assertEqual(d["views"][0]["name"], "Kind")
        self.assertEqual([g["name"] for g in d["views"][0]["rows"]], ["Card", "Cooler"])
        n_all = d["views"][0]["total"]
        self.assertGreater(n_all, 0)

        code, c = self.call("GET", "/api/items/gpus/cheapest")
        self.assertEqual(code, 200, c)
        self.assertLessEqual(len(c["listings"]), 25)
        totals = [l["last_total"] for l in c["listings"]]
        self.assertEqual(totals, sorted(totals))

        cards = d["views"][0]["rows"][0]["listings"]
        self.assertEqual((cards, d["views"][0]["other"]), (n_all - 1, 1))  # the "Steam Deck OLED 512GB" title
        code, c = self.call("GET", "/api/items/gpus/cheapest?view=Kind&group=Card")
        self.assertEqual(code, 200, c)
        self.assertEqual(len(c["listings"]), min(25, cards))
        self.assertTrue(all(l["group"] == "Card" and "graphics card" in l["title"] for l in c["listings"]))
        code, c = self.call("GET", "/api/items/gpus/cheapest?view=Kind&group=Cooler")
        self.assertEqual((code, c["listings"]), (200, []))
        code, c = self.call("GET", "/api/items/gpus/cheapest?view=Kind&group=Other")
        self.assertEqual([l["title"] for l in c["listings"]], ["Steam Deck OLED 512GB"])

        code, c = self.call("GET", "/api/items/gpus/cheapest?view=Nope&group=Card")
        self.assertEqual(code, 404, c)
        del configedit, service

    def test_cheapest_filters_by_model(self):
        from test_models import WebModelsTest

        code, r = self.call("POST", "/api/items", {"values": WebModelsTest.values(self.h, **{
            "track_models": True, "model_aspect": "Chipset/GPU Model", "model_category_id": "27386",
            "models": [{"name": "RTX 4080 Super", "values": ["NVIDIA GeForce RTX 4080 Super"]},
                       {"name": "RTX 4070", "values": ["NVIDIA GeForce RTX 4070"]}]})})
        self.assertEqual(code, 200, r)
        self.h.svc.scan_once({"gpus"})
        code, c = self.call("GET", "/api/items/gpus/cheapest?model=gpus--rtx-4070")
        self.assertEqual(code, 200, c)
        self.assertTrue(c["listings"])
        self.assertTrue(all(l["model"] == "RTX 4070" for l in c["listings"]))
        code, c = self.call("GET", "/api/items/gpus/cheapest")
        self.assertEqual({l["model"] for l in c["listings"]}, {"RTX 4080 Super", "RTX 4070"})


if __name__ == "__main__":
    unittest.main()
