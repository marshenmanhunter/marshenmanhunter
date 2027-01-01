"""Models by title words: for categories where sellers leave eBay's item details empty.

eBay's "Chipset/GPU Model" has no value for any RTX 40 or 50 series card, on eBay's own site as
well as in the API. So a model can also be defined by title words: it runs its own search for
those words, with the watch's price range, conditions, category and exclude words, and a
listing must have every word in its title. A listing found under two models goes to the more
specific one ("4080 super" over "4080"); under two unrelated ones it is filtered out.
"""

import os
import tempfile
import unittest

from pricewatch.config import build_item
from pricewatch.ebay import SearchResult
from pricewatch.store import Store

from test_pricewatch import T0, raw


def supers(start=100, n=12):
    return [raw(start + i, 1000 + i * 10, title=f"MSI RTX 4080 Super Gaming X {i}") for i in range(n)]


def plains(start=300, n=12):
    return [raw(start + i, 900 + i * 10, title=f"ASUS TUF RTX 4080 OC {i}") for i in range(n)]


class WordSource:
    """Fake eBay keyword search: a listing matches when its title has every query word,
    the way eBay's search mostly works. `loose` adds listings eBay returns anyway."""

    def __init__(self, rows, loose=None):
        self.rows = rows
        self.loose = loose or {}
        self.searched = []
        self.discovered = []
        self.calls = 0

    def search(self, item):
        self.calls += 1
        self.searched.append((item.query, item.category_id, item.max_price, item.condition_ids, item.aspect_filter))
        words = item.query.lower().split()
        rows = [r for r in self.rows if all(w in r["title"].lower() for w in words)] + self.loose.get(item.query, [])
        return SearchResult(total=len(rows), main=[dict(r) for r in rows], complete=True, calls=1)

    def discover(self, item, category_id=None):
        self.discovered.append(category_id)
        raise AssertionError("title-word models never ask for eBay's item-detail breakdown")


def gpu_watch(**over):
    s = {"name": "GPUs", "query": "graphics card", "max_price": 1500, "condition_ids": [3000], "category_id": "27386",
         "exclude_words": ["water block"], "baseline": "asking", "track_models": True, "model_by": "title",
         "models": [{"name": "RTX 4080 Super", "words": ["4080", "super"]}, {"name": "RTX 4080", "words": ["4080"]}]}
    s.update(over)
    return build_item({}, s)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "t.db"))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def scan(self, watch, src):
        from pricewatch import models

        return {s.item.model_name: s for s in models.scan_watch(watch, src, self.store, T0, "USD", "EBAY_US")}


class SetupTest(unittest.TestCase):
    def test_each_model_searches_its_own_words_with_the_watch_filters(self):
        from pricewatch import models

        subs = models.sub_items(gpu_watch(require_words=["nvidia"]))
        s = subs[0]
        self.assertEqual((s.key, s.name), ("gpus--rtx-4080-super", "GPUs / RTX 4080 Super"))
        self.assertEqual(s.query, "4080 super")
        self.assertEqual(s.require_words, ["nvidia", "4080", "super"])  # every word must be in the title
        self.assertEqual((s.category_id, s.max_price, s.condition_ids), ("27386", 1500, [3000]))
        self.assertIn("water block", s.all_excludes())
        self.assertIsNone(s.aspect_filter)

    def test_words_default_to_the_name_and_are_cleaned(self):
        w = gpu_watch(models=[{"name": "RX 9070 XT", "words": []}, {"name": "5080", "words": " 5080 , FE "}])
        self.assertEqual(w.models[0]["words"], ["rx", "9070", "xt"])
        self.assertEqual(w.models[1]["words"], ["5080", "fe"])

    def test_title_models_need_no_item_detail(self):
        from pricewatch import models

        w = gpu_watch()
        self.assertTrue(models.tracking(w))
        self.assertIsNone(w.model_aspect)
        with self.assertRaises(ValueError):
            gpu_watch(model_by="colour")


class ScanTest(Base):
    def test_the_more_specific_model_gets_the_listing(self):
        src = WordSource(supers() + plains())
        out = self.scan(gpu_watch(), src)
        self.assertEqual(sorted(q for q, *_ in src.searched), ["4080", "4080 super"])
        self.assertEqual(src.discovered, [])
        sup, plain = out["RTX 4080 Super"].rep, out["RTX 4080"].rep
        self.assertEqual(len(sup.kept), 12)
        self.assertEqual(len(plain.kept), 12)  # the 12 Supers the "4080" search also found are not its own
        reasons = {l.item_id: r for l, r in plain.excluded}
        self.assertEqual(reasons["v1|100|0"], "belongs to model 'RTX 4080 Super'")
        self.assertGreater(sup.asking.median, plain.asking.median)  # each judged on its own listings

    def test_two_unrelated_models_filter_the_listing_out(self):
        combo = raw(900, 500, title="Cooler fits RTX 4080 and RTX 4090")
        src = WordSource(plains() + [raw(500 + i, 1600 + i, title=f"RTX 4090 FE {i}") for i in range(12)] + [combo])
        w = gpu_watch(max_price=3000, models=[{"name": "RTX 4080", "words": ["4080"]}, {"name": "RTX 4090", "words": ["4090"]}])
        out = self.scan(w, src)
        for name in ("RTX 4080", "RTX 4090"):
            self.assertEqual(dict((l.item_id, r) for l, r in out[name].rep.excluded)["v1|900|0"],
                             "matches more than one model")

    def test_a_title_missing_a_word_is_filtered(self):
        stray = raw(950, 700, title="ASUS TUF RTX 4080 OC no suffix")  # eBay returned it for "4080 super" anyway
        src = WordSource(supers(), loose={"4080 super": [stray]})
        out = self.scan(gpu_watch(models=[{"name": "RTX 4080 Super", "words": ["4080", "super"]}]), src)
        self.assertEqual(dict((l.item_id, r) for l, r in out["RTX 4080 Super"].rep.excluded)["v1|950|0"], "missing 'super'")


class WebTest(unittest.TestCase):
    def setUp(self):
        from test_models import WebModelsTest

        self.h = WebModelsTest("test_old_watch_page_has_no_models")
        self.h.setUp()
        self.call = self.h.call

    def tearDown(self):
        self.h.tearDown()

    def values(self, **over):
        v = {"name": "GPUs", "query": "graphics card", "max_price": 1200, "baseline": "asking", "category_id": "27386",
             "track_models": True, "model_by": "title",
             "models": [{"name": "RTX 4080 Super", "words": ["4080", "super"]}, {"name": "RTX 4070", "words": ["4070"]}]}
        v.update(over)
        return v

    def test_count_endpoint_runs_one_small_search_per_model(self):
        before = len(self.h.session.gets)
        code, r = self.call("POST", "/api/models/count", {"values": self.values()})
        self.assertEqual(code, 200, r)
        self.assertEqual([m["name"] for m in r["models"]], ["RTX 4080 Super", "RTX 4070"])
        self.assertTrue(all(isinstance(m["listings"], int) for m in r["models"]))
        asked = self.h.session.gets[before:]
        self.assertEqual(len(asked), 2)
        self.assertEqual([p["q"] for p in asked], ["4080 super", "4070"])
        self.assertTrue(all(p["limit"] == 1 and p["category_ids"] == "27386" for p in asked))

    def test_test_search_estimates_title_models_without_the_breakdown(self):
        code, r = self.call("POST", "/api/test-search", {"values": self.values()})
        self.assertEqual(code, 200, r)
        self.assertNotIn("checklist", r)
        self.assertEqual([m["name"] for m in r["models"]], ["RTX 4080 Super", "RTX 4070"])
        self.assertGreater(r["calls_per_day"], 2 * 24)
        self.assertFalse(any("ASPECT_REFINEMENTS" in str(p.get("fieldgroups")) for p in self.h.session.gets))

    def test_estimate_uses_counts_by_model_name(self):
        code, r = self.call("POST", "/api/models/estimate",
                            {"values": self.values(), "counts": {"RTX 4080 Super": 900, "RTX 4070": 100}})
        self.assertEqual(code, 200, r)
        self.assertEqual([m["listings"] for m in r["models"]], [900, 100])

    def test_saved_title_watch_scans_and_shows_each_model(self):
        code, r = self.call("POST", "/api/items", {"values": self.values()})
        self.assertEqual(code, 200, r)
        self.h.svc.scan_once({"gpus"})
        code, d = self.call("GET", "/api/items/gpus")
        self.assertEqual(code, 200, d)
        self.assertEqual([m["name"] for m in d["models"]], ["RTX 4080 Super", "RTX 4070"])
        self.assertEqual(d["models"][0]["words"], ["4080", "super"])


class CoverageTest(unittest.TestCase):
    def test_low_coverage_is_flagged(self):
        from pricewatch import models

        d = {"total": 2827, "category_id": "27386", "aspects": [
            {"name": "Chipset/GPU Model", "values": [{"value": "NVIDIA GeForce RTX 3080", "count": 700},
                                                     {"value": "AMD Radeon RX 580", "count": 568}]}]}
        self.assertTrue(models.checklist(d)["low_coverage"])  # 1,559 of 2,827 have no value
        d["total"] = 1500
        self.assertFalse(models.checklist(d)["low_coverage"])


if __name__ == "__main__":
    unittest.main()
