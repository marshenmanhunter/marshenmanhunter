"""Full scans under a daily API budget.

Scans fetch every page a search needs. Only when all watches together would pass eBay's
5,000 calls a day does pricewatch limit pages, biggest searches first. Test search warns
about big searches and says where the extra listings come from, using eBay's own counts.
"""

import os
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path

from pricewatch.config import build_item, load_config
from pricewatch.ebay import EbayClient

from test_pricewatch import CredentialTest, FakeSession

GPU_CATS = [{"categoryId": "27386", "categoryName": "Graphics/Video Cards", "matchCount": 17200},
            {"categoryId": "179", "categoryName": "PC Desktops & All-In-One Computers", "matchCount": 3900},
            {"categoryId": "177", "categoryName": "PC Laptops & Netbooks", "matchCount": 980}]
GPU_CONDS = [{"condition": "Used", "conditionId": "3000", "matchCount": 12000},
             {"condition": "New", "conditionId": "1000", "matchCount": 9000},
             {"condition": "For parts or not working", "conditionId": "7000", "matchCount": 1080}]


class RefinedSession(FakeSession):
    """FakeSession that also answers the refinement field groups, the way eBay does."""

    def get(self, url, headers=None, params=None, timeout=None):
        resp = super().get(url, headers, params, timeout)
        groups = str((params or {}).get("fieldgroups", ""))
        if "CATEGORY_REFINEMENTS" in groups:
            resp._body["refinement"] = {"dominantCategoryId": "27386", "categoryDistributions": GPU_CATS,
                                        "conditionDistributions": GPU_CONDS}
        return resp


class PlanTest(unittest.TestCase):
    def test_under_budget_nothing_is_limited(self):
        from pricewatch import budget

        p = budget.plan([budget.Entry("a", "A", 48, 6, 50), budget.Entry("b", "B", 48, 1, 50)], 5000)
        self.assertIsNone(p.cap)
        self.assertEqual(p.needed, 48 * 6 + 48 * 1 + 100)
        self.assertEqual(p.limited, [])

    def test_over_budget_limits_the_biggest_search_first(self):
        from pricewatch import budget

        big = budget.Entry("gpus", "GPUs", 48, 111, 100)  # 22,080 listings
        small = budget.Entry("deck", "Deck", 48, 6, 100)
        p = budget.plan([big, small], 5000)
        self.assertEqual(p.cap, 93)  # 200 + 48 x (93 + 1 cheapest page) + 48 x 6 = 4,800
        self.assertLessEqual(p.planned, 5000)
        self.assertGreater(p.needed, 5000)
        self.assertEqual([e.key for e in p.limited], ["gpus"])  # the small one keeps every page

    def test_never_below_one_page(self):
        from pricewatch import budget

        p = budget.plan([budget.Entry("a", "A", 1440, 10, 5000)], 5000)
        self.assertEqual(p.cap, 1)

    def test_pages_and_live_cap(self):
        from pricewatch import budget

        self.assertEqual(budget.pages_for(1200), 6)
        self.assertEqual(budget.pages_for(22080), 50)  # eBay returns at most 10,000 per search
        self.assertEqual(budget.pages_for(0), 1)
        self.assertIsNone(budget.live_cap(100, 5000))
        self.assertEqual(budget.live_cap(4995, 5000), 4)  # 4 pages + the cheapest page = the 5 left
        self.assertEqual(budget.live_cap(5200, 5000), 1)


class ConfigTest(unittest.TestCase):
    def test_old_max_pages_settings_no_longer_limit_a_scan(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "c.yaml")
        with open(path, "w") as fh:
            fh.write("ebay:\n  client_id: id\n  client_secret: secret\ndefaults:\n  max_pages: 3\n"
                     "items:\n  - name: Deck\n    query: steam deck\n    max_pages: 8\n")
        from pricewatch import budget

        self.assertEqual(load_config(path).items[0].max_pages, budget.MAX_PAGES)

    def test_form_drops_pages_to_fetch(self):
        from pricewatch import configedit as ce

        self.assertNotIn("max_pages", ce.clean_values({}, {"name": "A", "query": "a", "max_pages": 8}))


class RefinementTest(unittest.TestCase):
    def test_first_page_asks_for_counts_at_no_extra_call(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "c.yaml")
        with open(path, "w") as fh:
            fh.write("ebay:\n  client_id: id\n  client_secret: secret\nitems:\n  - name: G\n    query: gpu\n")
        cfg = load_config(path)
        sess = RefinedSession(total=900)
        res = EbayClient(cfg, session=sess).search(build_item({}, {"name": "G", "query": "gpu", "max_pages": 3}),
                                                  refinements=True)
        groups = [p.get("fieldgroups") for _, p in sess.gets]
        self.assertIn("CATEGORY_REFINEMENTS", groups[0])
        self.assertTrue(all(g is None for g in groups[1:]))  # only the first page asks
        self.assertEqual(len(sess.gets), 4)  # 3 pages + the cheapest page, same as before
        self.assertEqual(res.refinement["categoryDistributions"][0]["categoryId"], "27386")


class ServiceBudgetTest(unittest.TestCase):
    """The real service and web server over a fake eBay with `total` listings."""

    def start(self, total, every=60, extra_yaml=""):
        from pricewatch import service, web

        self.tmp = tempfile.TemporaryDirectory()
        data = Path(self.tmp.name)
        (data / "config.yaml").write_text(
            f"ebay:\n  client_id: {CredentialTest.GOOD_ID}\n  client_secret: {CredentialTest.GOOD_SECRET}\n"
            f"defaults:\n  max_pages: 3\n{extra_yaml}"
            f"items:\n  - name: GPUs\n    query: graphics card\n    scan_every_minutes: {every}\n    baseline: asking\n",
            encoding="utf-8")
        self.svc = service.Service(data, every_minutes=60)
        self._orig = (service.EbayClient, web.EbayClient)
        self.total = total
        self.sessions = []

        def fake(cfg):
            s = RefinedSession(total=self.total)
            self.sessions.append(s)
            return EbayClient(cfg, session=s)
        service.EbayClient = web.EbayClient = fake
        service.print = lambda *a, **k: None
        self.server = web.make_server(self.svc, "127.0.0.1", 0)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.cookie = None
        from test_pricewatch import WebApiTest

        self.call = WebApiTest.call.__get__(self)

    def tearDown(self):
        from pricewatch import service, web

        self.server.shutdown()
        self.server.server_close()
        service.EbayClient, web.EbayClient = self._orig
        del service.print
        self.tmp.cleanup()

    def runs(self):
        from pricewatch.store import Store

        store = Store(str(self.svc.data_dir / "pricewatch.db"))
        try:
            return [dict(r) for r in store.runs("gpus")]
        finally:
            store.close()

    def test_scan_fetches_every_page(self):
        self.start(total=1200)
        self.svc.scan_once()
        r = self.runs()[-1]
        self.assertTrue(r["complete"])
        self.assertEqual(r["fetched"], 1200)
        self.assertEqual(len([g for g in self.sessions[-1].gets if "offset" in g[1]]), 6)  # 6 pages, no sample

    def test_budget_limits_pages_and_says_why(self):
        self.start(total=2000, every=1)  # 10 pages a minute: 14,400 calls a day
        self.svc.scan_once()  # no history yet: fetches everything and learns the size
        self.assertTrue(self.runs()[-1]["complete"])
        self.svc.scan_once()
        r = self.runs()[-1]
        self.assertFalse(r["complete"])
        self.assertEqual(r["fetched"], 400)
        self.assertEqual(r["search_calls"], 3)  # 2 pages + the cheapest page: 1,440 x 3 = 4,320 a day
        self.assertIn("daily API budget", r["warnings"])
        self.assertIn("2 pages", r["warnings"])
        code, st = self.call("GET", "/api/state")
        self.assertEqual(st["budget"]["cap"], 2)
        self.assertEqual([x["name"] for x in st["budget"]["limited"]], ["GPUs"])
        self.assertGreater(st["budget"]["needed"], 5000)

    def test_near_the_daily_limit_a_scan_fetches_only_what_is_left(self):
        from pricewatch.store import Store

        self.start(total=2000)
        store = Store(str(self.svc.data_dir / "pricewatch.db"))
        store.record_error("other", datetime.now(timezone.utc), "earlier calls", 4995)
        store.close()
        self.svc.scan_once()
        r = self.runs()[-1]
        self.assertEqual(r["fetched"], 800)
        self.assertEqual(r["search_calls"], 5)  # 4 pages + the cheapest page = the 5 calls left

    def test_test_search_warns_and_says_where_the_listings_come_from(self):
        self.start(total=22080)
        code, r = self.call("POST", "/api/test-search", {"values": {"name": "GPUs", "query": "graphics card"}})
        self.assertEqual(code, 200, r)
        self.assertLessEqual(len([g for g in self.sessions[-1].gets if "offset" in g[1]]), 4)  # a sample, not 50 pages
        self.assertEqual(r["pages_needed"], 50)
        self.assertTrue(r["too_many"])
        self.assertGreater(r["calls_per_day"], 50 * 24)
        hints = " ".join(r["hints"])
        self.assertIn("27386", hints)  # set the category ID
        self.assertIn("Graphics/Video Cards", hints)
        self.assertIn("PC Desktops", hints)  # what it would drop
        self.assertIn("For parts or not working", hints)  # no condition ticked
        self.assertEqual(r["categories"][0]["id"], "27386")

    def test_small_search_gets_no_warning(self):
        self.start(total=300)
        code, r = self.call("POST", "/api/test-search", {"values": {"name": "Deck", "query": "steam deck",
                                                                    "category_id": "27386", "condition_ids": [3000]}})
        self.assertEqual(code, 200, r)
        self.assertEqual(r["pages_needed"], 2)
        self.assertFalse(r["too_many"])
        self.assertTrue(r["complete"])


if __name__ == "__main__":
    unittest.main()
