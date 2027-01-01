"""Model tracking: one watch, one search, a checklist of models, each judged on its own.

eBay is simulated with responses shaped like the Browse API spec: item_summary/search with
fieldgroups=ASPECT_REFINEMENTS returns refinement.dominantCategoryId and
refinement.aspectDistributions; aspect_filter searches return plain item summaries.
"""

import os
import re
import sqlite3
import tempfile
import unittest
from datetime import timedelta

from pricewatch.config import build_item
from pricewatch.ebay import SearchResult
from pricewatch.store import Store

from test_pricewatch import T0, raw

ASPECT = "Chipset/GPU Model"
CAT = "27386"
RTX4080 = "NVIDIA GeForce RTX 4080 Super"
RTX4070 = "NVIDIA GeForce RTX 4070"
RX7900 = "AMD Radeon RX 7900 XTX"


def aspect(name, counts):
    return {"localizedAspectName": name,
            "aspectValueDistributions": [{"localizedAspectValue": v, "matchCount": n} for v, n in counts]}


def discovery(total=900, cat=CAT, extra=()):
    gpu = [(RTX4080, 200), (RTX4070, 180), (RX7900, 120), ("Does not apply", 40)] + list(extra)
    return {"total": total, "itemSummaries": [raw(1, 500)],
            "refinement": {"dominantCategoryId": cat, "aspectDistributions": [
                aspect("Brand", [("ASUS", 150), ("MSI", 120), ("Unbranded", 90)]),
                aspect(ASPECT, gpu),
                aspect("Memory Size", [("16 GB", 300), ("N/A", 80)]),  # one real value: cannot split
            ]}}


def gpu_listings(start, base, n=12, step=10, title="graphics card"):
    return [raw(start + i, base + i * step, title=title) for i in range(n)]


class ModelSource:
    """Fake eBay. Search results depend on the aspect_filter values; discovery is scripted."""

    def __init__(self, by_value, discoveries=None):
        self.by_value = by_value
        self.discoveries = list(discoveries or [])
        self.searched = []  # (category_id, aspect_filter, max_price, condition_ids)
        self.discovered = []  # category_id passed to each discovery call
        self.calls = 0

    def search(self, item):
        self.calls += 1
        self.searched.append((item.category_id, item.aspect_filter, item.max_price, item.condition_ids))
        if item.aspect_filter is None:
            rows = [r for rows in self.by_value.values() for r in rows]
        else:
            inside = re.search(r"\{(.*)\}$", item.aspect_filter).group(1)
            values = [v.replace("\\|", "|") for v in re.split(r"(?<!\\)\|", inside)]
            rows = [r for v in values for r in self.by_value.get(v, [])]
        return SearchResult(total=len(rows), main=[dict(r) for r in rows], complete=True)

    def discover(self, item, category_id=None):
        self.calls += 1
        self.discovered.append(category_id)
        nxt = self.discoveries.pop(0) if self.discoveries else discovery()
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


def gpu_watch(**over):
    s = {"name": "GPUs", "query": "graphics card", "max_price": 1200, "condition_ids": [1000],
         "exclude_words": ["water block"], "baseline": "asking", "track_models": True,
         "model_aspect": ASPECT, "model_category_id": CAT,
         "models": [{"name": "RTX 4080 Super", "values": [RTX4080]}, {"name": "RTX 4070", "values": [RTX4070]}]}
    s.update(over)
    return build_item({}, s)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "t.db"))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()


class DiscoveryTest(Base):
    def test_parse_and_pick_the_aspect_that_covers_most_listings(self):
        from pricewatch import models

        d = models.parse_discovery(discovery())
        self.assertEqual(d["category_id"], CAT)
        self.assertEqual(d["total"], 900)
        # Chipset covers 500 real listings, Brand 270 (Unbranded ignored), Memory Size has one real value
        self.assertEqual(models.pick_aspect(d["aspects"]), ASPECT)

    def test_checklist_sorted_by_count_ignoring_does_not_apply(self):
        from pricewatch import models

        c = models.checklist(models.parse_discovery(discovery()), ASPECT)
        self.assertEqual([v["value"] for v in c["values"]], [RTX4080, RTX4070, RX7900])
        self.assertEqual(c["values"][0]["count"], 200)
        self.assertEqual(c["left_out"], 900 - 500)  # no value, or "Does not apply"
        self.assertEqual([a["name"] for a in c["aspects"]], [ASPECT, "Brand"])  # the dropdown

    def test_discovery_runs_inside_the_dominant_category(self):
        from pricewatch import models

        src = ModelSource({}, [discovery(cat="175673"), discovery(cat=CAT)])
        watch = build_item({}, {"name": "GPUs", "query": "graphics card", "max_price": 1200})
        d = models.discover(watch, src)
        self.assertEqual(src.discovered, [None, "175673"])  # find the category, then count inside it
        self.assertEqual(d["category_id"], "175673")

    def test_discovery_uses_the_watch_category_when_set(self):
        from pricewatch import models

        src = ModelSource({})
        models.discover(build_item({}, {"name": "GPUs", "query": "graphics card", "category_id": CAT}), src)
        self.assertEqual(src.discovered, [CAT])


class AspectFilterTest(unittest.TestCase):
    def test_syntax_merged_values_and_pipe_escape(self):
        from pricewatch import models

        self.assertEqual(models.aspect_filter(CAT, ASPECT, ["P1S", "Bambu Lab P1S"]),
                         "categoryId:27386,Chipset/GPU Model:{P1S|Bambu Lab P1S}")
        self.assertEqual(models.aspect_filter("3034", "Brand", ["Bed|Stü", "Nike"]),
                         "categoryId:3034,Brand:{Bed\\|Stü|Nike}")


class ModelScanTest(Base):
    def source(self, **extra):
        by = {RTX4080: gpu_listings(100, 1000) + [raw(199, 700)], RTX4070: gpu_listings(300, 520, step=5)}
        by.update(extra)
        return ModelSource(by)

    def scan(self, watch, src, now=T0):
        from pricewatch import models

        return models.scan_watch(watch, src, self.store, now, "USD", "EBAY_US")

    def test_one_search_per_model_with_filter_category_cap_and_condition(self):
        src = self.source()
        self.scan(gpu_watch(), src)
        self.assertEqual(sorted(src.searched), sorted([
            (CAT, f"categoryId:{CAT},{ASPECT}:{{{RTX4080}}}", 1200, [1000]),
            (CAT, f"categoryId:{CAT},{ASPECT}:{{{RTX4070}}}", 1200, [1000]),
        ]))

    def test_each_model_is_judged_against_its_own_median(self):
        out = self.scan(gpu_watch(), self.source())
        by = {s.item.name: s.rep for s in out}
        self.assertEqual(set(by), {"GPUs / RTX 4080 Super", "GPUs / RTX 4070"})
        r80, r70 = by["GPUs / RTX 4080 Super"], by["GPUs / RTX 4070"]
        self.assertGreater(r80.asking.median, 1000)
        self.assertLess(r70.asking.median, 600)
        self.assertEqual([c.listing.item_id for c in r80.new_alerts], ["v1|199|0"])  # $700 vs ~$1,055
        self.assertEqual(r70.new_alerts, [])  # a $520 4070 is no deal, though far below the 4080s
        self.assertEqual(len(self.store.runs("gpus--rtx-4080-super")), 1)  # own history
        self.assertEqual(len(self.store.runs("gpus--rtx-4070")), 1)
        self.assertEqual(self.store.runs("gpus"), [])

    def test_alerts_and_log_lines_name_the_model(self):
        from pricewatch.notify import format_candidate
        from pricewatch.report import format_scan

        out = self.scan(gpu_watch(), self.source())
        s80 = next(s for s in out if s.item.name.endswith("4080 Super"))
        title, _ = format_candidate(s80.item, s80.rep.new_alerts[0], "USD")
        self.assertEqual(title, "DEAL: GPUs / RTX 4080 Super at $700.00")
        self.assertIn("== GPUs / RTX 4080 Super ==", format_scan(s80.rep, "USD"))

    def test_listing_under_two_models_is_filtered(self):
        both = raw(555, 600)
        src = self.source()
        src.by_value[RTX4080].append(both)
        src.by_value[RTX4070].append(dict(both))
        out = self.scan(gpu_watch(), src)
        for s in out:
            self.assertNotIn("v1|555|0", [l.item_id for l in s.rep.kept])
            self.assertEqual(dict((l.item_id, r) for l, r in s.rep.excluded)["v1|555|0"], "matches more than one model")

    def test_merged_model_is_one_search_with_both_values(self):
        src = self.source(**{"RTX 4080 SUPER": gpu_listings(400, 1020, n=3)})
        watch = gpu_watch(models=[{"name": "RTX 4080 Super", "values": [RTX4080, "RTX 4080 SUPER"]}])
        out = self.scan(watch, src)
        self.assertEqual([f for _, f, _, _ in src.searched], [f"categoryId:{CAT},{ASPECT}:{{{RTX4080}|RTX 4080 SUPER}}"])
        self.assertEqual(len(out[0].rep.kept), 16)  # 13 + 3, one line

    def test_exclude_words_apply_per_model(self):
        src = self.source()
        src.by_value[RTX4070].append(raw(377, 200, title="RTX 4070 water block"))
        out = self.scan(gpu_watch(), src)
        r70 = next(s.rep for s in out if s.item.name.endswith("4070"))
        self.assertEqual(dict((l.item_id, r) for l, r in r70.excluded)["v1|377|0"], "title has 'water block'")

    def test_new_model_found_is_shown_not_added(self):
        from pricewatch import models

        src = self.source()
        src.discoveries = [discovery(), discovery(extra=[("NVIDIA GeForce RTX 5080", 6), ("Intel Arc B580", 3)])]
        watch = gpu_watch()
        self.scan(watch, src)  # first discovery: everything is known
        self.assertEqual(models.discovery_state(self.store, watch)["new_models"], [])
        self.scan(watch, src, T0 + timedelta(hours=2))  # not a day yet: no discovery call
        self.assertEqual(len(src.discovered), 1)
        out = self.scan(watch, src, T0 + timedelta(hours=25))
        self.assertEqual(len(src.discovered), 2)
        state = models.discovery_state(self.store, watch)
        self.assertEqual(state["new_models"], [{"value": "NVIDIA GeForce RTX 5080", "count": 6}])  # 3 is too few
        self.assertEqual(len(out), 2)  # still only the ticked models

    def test_failed_discovery_keeps_scanning_the_last_known_list(self):
        from pricewatch import models

        src = self.source()
        watch = gpu_watch()
        self.scan(watch, src)
        src.discoveries = [RuntimeError("eBay 503")]
        out = self.scan(watch, src, T0 + timedelta(hours=25))
        self.assertEqual(len(out), 2)
        self.assertTrue(all(s.rep is not None for s in out))
        state = models.discovery_state(self.store, watch)
        self.assertIn("eBay 503", state["error"])
        self.assertEqual(state["checklist"]["values"][0]["value"], RTX4080)  # last good discovery kept

    def test_failed_model_search_does_not_stop_the_others(self):
        src = self.source()
        real = src.search

        def search(item):
            if item.aspect_filter and RTX4070 in item.aspect_filter:
                raise OSError("timeout")
            return real(item)
        src.search = search
        out = self.scan(gpu_watch(), src)
        by = {s.item.name: s for s in out}
        self.assertIsNotNone(by["GPUs / RTX 4080 Super"].rep)
        self.assertIn("timeout", by["GPUs / RTX 4070"].error)


class OldWatchTest(Base):
    def test_watch_without_models_scans_exactly_as_before(self):
        from pricewatch import models

        for over in ({}, {"track_models": True}):  # switched on but nothing ticked: still the old way
            item = build_item({}, dict({"name": "Deck", "query": "Steam  Deck", "max_price": 500}, **over))
            self.assertEqual(item.key, "deck")
            self.assertEqual(item.search_signature("EBAY_US"), "EBAY_US|steam deck|FIXED_PRICE||||500|")
            self.assertFalse(models.tracking(item))
            src = ModelSource({"x": gpu_listings(1, 400)})
            out = models.scan_any(item, src, self.store, T0, "USD", "EBAY_US")
            self.assertEqual([s.item for s in out], [item])
            self.assertEqual(src.discovered, [])
            self.assertEqual(src.searched[0][1], None)  # no aspect_filter

    def test_settings_validation(self):
        with self.assertRaises(ValueError):
            gpu_watch(model_aspect=None)
        with self.assertRaises(ValueError):
            gpu_watch(models=[{"name": "A", "values": []}])
        with self.assertRaises(ValueError):
            gpu_watch(models=[{"name": "A", "values": ["x"]}, {"name": "a", "values": ["y"]}])


OLD_SCHEMA = """
CREATE TABLE runs (id INTEGER PRIMARY KEY AUTOINCREMENT, item_key TEXT NOT NULL, ts TEXT NOT NULL,
    total_available INTEGER, sample_size INTEGER, complete INTEGER, median REAL, p10 REAL, p25 REAL,
    p75 REAL, p90 REAL, min REAL, max REAL, mad REAL);
CREATE TABLE listings (item_key TEXT NOT NULL, item_id TEXT NOT NULL, title TEXT, url TEXT, condition TEXT,
    first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, first_total REAL, last_total REAL, gone_at TEXT,
    PRIMARY KEY (item_key, item_id));
CREATE TABLE alerts (item_key TEXT NOT NULL, item_id TEXT NOT NULL, kind TEXT NOT NULL, total REAL NOT NULL,
    ts TEXT NOT NULL, PRIMARY KEY (item_key, item_id, kind));
"""


class SchemaUpgradeTest(unittest.TestCase):
    def test_old_database_upgrades_without_losing_anything(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "old.db")
        conn = sqlite3.connect(path)
        conn.executescript(OLD_SCHEMA)
        conn.execute("INSERT INTO runs (item_key, ts, median) VALUES ('deck', '2025-01-01T00:00:00+00:00', 412.5)")
        conn.execute("INSERT INTO listings (item_key, item_id, title, first_seen, last_seen, last_total)"
                     " VALUES ('deck', 'v1|1|0', 'Steam Deck', 'a', 'b', 399.0)")
        conn.commit()
        conn.close()

        from pricewatch import models

        store = Store(path)
        self.addCleanup(store.close)
        self.assertEqual(store.runs("deck")[0]["median"], 412.5)
        row = store.conn.execute("SELECT title, last_total, status FROM listings").fetchone()
        self.assertEqual((row["title"], row["last_total"], row["status"]), ("Steam Deck", 399.0, "clean"))
        tables = {r[0] for r in store.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn("model_discovery", tables)
        watch = gpu_watch()
        models.save_discovery(store, watch, models.parse_discovery(discovery()), T0)
        self.assertEqual(models.discovery_state(store, watch)["checklist"]["aspect"], ASPECT)
        Store(path).close()  # opening again is harmless
        self.assertEqual(store.runs("deck")[0]["median"], 412.5)


class ModelSession:
    """Fake eBay over HTTP for the web server: discovery when fieldgroups asks for refinements,
    otherwise listings for the values in aspect_filter."""

    def __init__(self):
        self.gets = []

    def post(self, url, **kw):
        from test_pricewatch import FakeResp

        return FakeResp(200, {"access_token": "tok", "expires_in": 7200})

    def get(self, url, headers=None, params=None, timeout=None):
        from test_pricewatch import FakeResp

        params = dict(params or {})
        self.gets.append(params)
        if "item_ids" in params:  # stock check: everything in stock, no groups
            return FakeResp(200, {"items": [{"itemId": i, "estimatedAvailabilities": [
                {"estimatedAvailabilityStatus": "IN_STOCK"}]} for i in params["item_ids"].split(",")]})
        if "ASPECT_REFINEMENTS" in str(params.get("fieldgroups", "")):
            return FakeResp(200, discovery())
        by = {RTX4080: gpu_listings(100, 1000) + [raw(199, 700)], RTX4070: gpu_listings(300, 520, step=5),
              RX7900: gpu_listings(500, 800)}
        f = params.get("aspect_filter")
        rows = [r for v, rs in by.items() if f is None or "{" + v in f or "|" + v in f for r in rs]
        return FakeResp(200, {"total": len(rows), "itemSummaries": rows if params.get("offset", 0) == 0 else []})


class WebModelsTest(unittest.TestCase):
    def setUp(self):
        import threading
        from pathlib import Path

        from pricewatch import service, web
        from test_pricewatch import CredentialTest, EbayClient, WebApiTest

        self.tmp = tempfile.TemporaryDirectory()
        data = Path(self.tmp.name)
        (data / "config.yaml").write_text(
            f"ebay:\n  client_id: {CredentialTest.GOOD_ID}\n  client_secret: {CredentialTest.GOOD_SECRET}\n"
            "items:\n  - name: Deck\n    query: steam deck\n", encoding="utf-8")
        self.svc = service.Service(data, every_minutes=30)
        self._orig = (service.EbayClient, web.EbayClient)
        self.session = ModelSession()
        service.EbayClient = web.EbayClient = lambda cfg: EbayClient(cfg, session=self.session)
        service.print = lambda *a, **k: None
        self.svc.scan_once()
        self.server = web.make_server(self.svc, "127.0.0.1", 0)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.cookie = None
        self.call = WebApiTest.call.__get__(self)

    def tearDown(self):
        from pricewatch import service, web

        self.server.shutdown()
        self.server.server_close()
        service.EbayClient, web.EbayClient = self._orig
        del service.print
        self.tmp.cleanup()

    def values(self, **over):
        v = {"name": "GPUs", "query": "graphics card", "max_price": 1200, "baseline": "asking"}
        v.update(over)
        return v

    def test_discover_endpoint_returns_the_checklist(self):
        code, d = self.call("POST", "/api/models/discover", {"values": self.values()})
        self.assertEqual(code, 200, d)
        self.assertEqual(d["aspect"], ASPECT)
        self.assertEqual(d["category_id"], CAT)
        self.assertEqual([v["value"] for v in d["values"]], [RTX4080, RTX4070, RX7900])
        self.assertEqual(d["left_out"], 400)
        self.assertEqual(d["aspects"][1]["name"], "Brand")
        code, d2 = self.call("POST", "/api/models/discover", {"values": self.values(), "aspect": "Brand"})
        self.assertEqual([v["value"] for v in d2["values"]], ["ASUS", "MSI"])

    def test_test_search_estimates_calls_with_models_ticked_and_warns_on_budget(self):
        models_ = [{"name": "RTX 4080 Super", "values": [RTX4080]}, {"name": "RTX 4070", "values": [RTX4070]}]
        vals = self.values(track_models=True, model_aspect=ASPECT, model_category_id=CAT, models=models_)
        code, r = self.call("POST", "/api/test-search", {"values": vals})
        self.assertEqual(code, 200, r)
        self.assertEqual(r["checklist"]["aspect"], ASPECT)
        self.assertEqual(len(r["models"]), 2)
        self.assertGreater(r["calls_per_day"], 2 * 48)  # at least one search per model per scan
        self.assertIn("calls_all_watches", r)
        self.assertFalse(r["budget_warning"])
        vals["scan_every_minutes"] = 1
        code, r = self.call("POST", "/api/test-search", {"values": vals})
        self.assertTrue(r["budget_warning"])  # 2 models every minute is far past 4,000 a day

    def test_estimate_updates_as_models_are_ticked_without_calling_ebay(self):
        models_ = [{"name": "RTX 4080 Super", "values": [RTX4080, "RTX 4080 SUPER"]}]
        vals = self.values(track_models=True, model_aspect=ASPECT, model_category_id=CAT, models=models_)
        before = len(self.session.gets)
        code, r = self.call("POST", "/api/models/estimate", {"values": vals, "counts": {RTX4080: 200, "RTX 4080 SUPER": 30}})
        self.assertEqual(code, 200, r)
        self.assertEqual(len(self.session.gets), before)  # no eBay call
        self.assertEqual(r["models"][0]["listings"], 230)  # merged values add up
        self.assertFalse(r["budget_warning"])
        vals["scan_every_minutes"] = 1
        code, r = self.call("POST", "/api/models/estimate", {"values": vals, "counts": {RTX4080: 900}})
        self.assertGreater(r["calls_per_day"], 4000)  # 4 pages every minute
        self.assertTrue(r["budget_warning"])

    def test_saved_watch_scans_per_model_and_page_shows_each(self):
        models_ = [{"name": "RTX 4080 Super", "values": [RTX4080]}, {"name": "RTX 4070", "values": [RTX4070]}]
        code, r = self.call("POST", "/api/items", {"values": self.values(
            track_models=True, model_aspect=ASPECT, model_category_id=CAT, models=models_)})
        self.assertEqual(code, 200, r)
        self.svc.scan_once({"gpus"})
        code, d = self.call("GET", "/api/items/gpus")
        self.assertEqual(code, 200, d)
        self.assertEqual([m["name"] for m in d["models"]], ["RTX 4080 Super", "RTX 4070"])
        m80 = d["models"][0]
        self.assertGreater(m80["median"], 1000)
        self.assertEqual(m80["lowest"], 700)
        self.assertEqual(m80["listings"], 13)
        self.assertEqual(m80["deals"], 1)
        self.assertEqual(len(m80["series"]), 1)  # one daily median so far
        self.assertEqual(d["models_left_out"], 400)
        code, st = self.call("GET", "/api/state")
        self.assertEqual([i["key"] for i in st["items"]], ["deck", "gpus"])
        self.assertEqual(st["archived"], 0)  # model history is not an archived item

    def test_remove_restore_and_delete_a_tracked_watch(self):
        models_ = [{"name": "RTX 4080 Super", "values": [RTX4080]}, {"name": "RTX 4070", "values": [RTX4070]}]
        self.call("POST", "/api/items", {"values": self.values(
            track_models=True, model_aspect=ASPECT, model_category_id=CAT, models=models_)})
        self.svc.scan_once({"gpus"})
        code, _ = self.call("DELETE", "/api/items/gpus")
        self.assertEqual(code, 200)
        code, a = self.call("GET", "/api/archived")
        self.assertEqual([(i["key"], i["restorable"]) for i in a["archived"]], [("gpus", True)])  # models go with it
        code, d = self.call("GET", "/api/items/gpus")
        self.assertEqual((code, d["watched"]), (200, False))
        self.assertEqual(d["models"][0]["listings"], 13)  # the archived page still shows each model
        code, r = self.call("POST", "/api/archived/gpus/restore")
        self.assertEqual(code, 200, r)
        code, d = self.call("GET", "/api/items/gpus")
        self.assertEqual([m["name"] for m in d["models"]], ["RTX 4080 Super", "RTX 4070"])
        self.assertEqual(len(d["models"][0]["series"]), 1)  # history survived
        self.call("DELETE", "/api/items/gpus")
        code, r = self.call("DELETE", "/api/archived/gpus", {"confirm": "gpus"})
        self.assertEqual(code, 200, r)
        store = Store(str(self.svc.data_dir / "pricewatch.db"))
        self.addCleanup(store.close)
        self.assertEqual([k for k in store.item_keys_with_history() if k.startswith("gpus")], [])
        code, a = self.call("GET", "/api/archived")
        self.assertEqual(a["archived"], [])

    def test_plain_watch_restores_after_a_scan(self):
        code, _ = self.call("DELETE", "/api/items/deck")  # scanned in setUp, so its snapshot has every field
        code, r = self.call("POST", "/api/archived/deck/restore")
        self.assertEqual(code, 200, r)

    def test_each_model_row_carries_its_own_warnings(self):
        models_ = [{"name": "RTX 4080 Super", "values": [RTX4080]}, {"name": "RX 7900 XTX", "values": [RX7900]}]
        self.call("POST", "/api/items", {"values": self.values(
            track_models=True, model_aspect=ASPECT, model_category_id=CAT, models=models_, min_sample=13)})
        self.svc.scan_once({"gpus"})
        code, d = self.call("GET", "/api/items/gpus")
        by = {m["name"]: m for m in d["models"]}
        self.assertEqual(by["RTX 4080 Super"]["warnings"], [])  # 13 clean listings: enough
        self.assertTrue(any("only 12 clean listings" in w for w in by["RX 7900 XTX"]["warnings"]))

    def test_old_watch_page_has_no_models(self):
        code, d = self.call("GET", "/api/items/deck")
        self.assertEqual(code, 200)
        self.assertEqual(d.get("models"), None)


if __name__ == "__main__":
    unittest.main()
