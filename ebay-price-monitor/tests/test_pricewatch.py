import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from pricewatch.config import AppConfig, ConfigError, build_item, credential_problems, load_config, mask
from pricewatch.ebay import EbayClient, SearchResult
from pricewatch.listing import ListingFilter, normalize
from pricewatch.monitor import choose_baseline, classify, run_item
from pricewatch.stats import daily_medians, pct_change, percentile, robust_z, summarize
from pricewatch.store import Store

T0 = datetime(2026, 11, 1, tzinfo=timezone.utc)


def raw(iid, price, title="Steam Deck OLED 512GB", ship=0.0, score=500, pct=99.8, **extra):
    r = {
        "itemId": f"v1|{iid}|0",
        "title": title,
        "price": {"value": f"{price:.2f}", "currency": "USD"},
        "shippingOptions": [] if ship is None else [{"shippingCostType": "FIXED", "shippingCost": {"value": f"{ship:.2f}", "currency": "USD"}}],
        "condition": "Used",
        "conditionId": "3000",
        "buyingOptions": ["FIXED_PRICE"],
        "seller": {"username": "x", "feedbackScore": score, "feedbackPercentage": str(pct)},
        "itemWebUrl": f"https://www.ebay.com/itm/{iid}",
    }
    r.update(extra)
    return r


class FakeSource:
    def __init__(self):
        self.listings = []
        self.complete = True

    def search(self, item):
        return SearchResult(total=len(self.listings), main=list(self.listings), complete=self.complete)


class StatsTest(unittest.TestCase):
    def test_percentile_matches_numpy_linear(self):
        vals = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
        self.assertAlmostEqual(percentile(vals, 0.5), 5.5)
        self.assertAlmostEqual(percentile(vals, 0.25), 3.25)
        self.assertAlmostEqual(percentile(vals, 0.9), 9.1)
        self.assertEqual(percentile([42], 0.5), 42)

    def test_summary_resists_junk_tail(self):
        prices = [400, 410, 420, 430, 440, 450, 460, 9999, 5]
        s = summarize(prices)
        self.assertEqual(s.median, 430)
        self.assertEqual(s.n, 9)

    def test_scale_floor_when_all_prices_equal(self):
        s = summarize([549.0] * 20)
        self.assertEqual(s.mad, 0)
        self.assertAlmostEqual(s.scale, 549 * 0.02)
        self.assertGreater(robust_z(430, s), 10)

    def test_trend_helpers(self):
        rows = [((T0 + timedelta(days=d, hours=h)).isoformat(), 100 + d) for d in range(10) for h in (0, 12)]
        series = daily_medians(rows)
        self.assertEqual(len(series), 10)
        self.assertAlmostEqual(pct_change(series, 7), (109 - 102) / 102)
        self.assertIsNone(pct_change(series, 30))


class ListingTest(unittest.TestCase):
    def test_normalize_adds_cheapest_shipping(self):
        r = raw(1, 100, ship=None)
        r["shippingOptions"] = [
            {"shippingCost": {"value": "15.00", "currency": "USD"}},
            {"shippingCost": {"value": "9.50", "currency": "USD"}},
        ]
        l = normalize(r)
        self.assertEqual(l.shipping, 9.5)
        self.assertEqual(l.total, 109.5)
        self.assertEqual(normalize(r, include_shipping=False).total, 100)

    def test_normalize_unknown_shipping_and_auction(self):
        r = raw(2, 0, ship=None)
        del r["price"]
        r["currentBidPrice"] = {"value": "55.00", "currency": "USD"}
        l = normalize(r)
        self.assertIsNone(l.shipping)
        self.assertEqual(l.total, 55)
        self.assertIsNone(normalize({"itemId": "x"}))

    def test_variation_group_detected(self):
        self.assertTrue(normalize(raw(3, 100, itemGroupType="SELLER_DEFINED_VARIATIONS")).is_variation_group)

    def test_filter_rules(self):
        f = ListingFilter(["oled", "512"], ["as is", "box only", "carrying case"], "USD", min_price=100)

        def reason(title, price=400, **kw):
            return f.reject_reason(normalize(raw(9, price, title=title, **kw)))

        self.assertIsNone(reason("Valve Steam Deck OLED 512GB"))
        self.assertIsNone(reason("Steam Deck OLED 512GB w/ Case"))
        self.assertIn("missing", reason("Steam Deck LCD 512GB"))
        self.assertIn("as is", reason("Steam Deck OLED 512GB AS-IS"))
        self.assertIn("as is", reason("steam deck oled 512gb sold as is"))
        self.assertIn("box only", reason("Steam Deck OLED 512GB Box Only"))
        self.assertIsNone(reason("Steam Deck OLED 512GB oasis edition"))  # 'as is' must not match inside words
        self.assertIn("min_price", reason("Steam Deck OLED 512GB", price=50))
        self.assertIn("parts", f.reject_reason(normalize(raw(9, 400, conditionId="7000"))))


class DealRulesTest(unittest.TestCase):
    def setUp(self):
        self.item = build_item({}, {"name": "Deck", "query": "deck"})
        self.base = summarize([480, 490, 500, 500, 505, 510, 520, 530, 540, 500])

    def test_deal_needs_pct_and_z(self):
        good = normalize(raw(1, 380))
        c = classify(good, self.base, "x", self.item)
        self.assertEqual(c.kind, "deal")
        self.assertAlmostEqual(c.pct_below, 1 - 380 / 502.5)  # median of the base set is 502.5
        self.assertIsNone(classify(normalize(raw(2, 430)), self.base, "x", self.item))

    def test_wide_market_blocks_weak_outliers(self):
        wide = summarize([250, 300, 350, 400, 500, 600, 700, 800, 900, 1000])
        # 22% below the median but well inside a very wide spread: not an outlier
        self.assertIsNone(classify(normalize(raw(1, 350)), wide, "x", self.item))

    def test_suspicious_rules(self):
        scam = classify(normalize(raw(1, 150, score=0, pct=0)), self.base, "x", self.item)
        self.assertEqual(scam.kind, "suspicious")
        self.assertTrue(any("feedback" in f for f in scam.flags))
        low_fb = classify(normalize(raw(2, 380, score=2)), self.base, "x", self.item)
        self.assertEqual(low_fb.kind, "suspicious")
        no_ship = classify(normalize(raw(3, 380, ship=None)), self.base, "x", self.item)
        self.assertEqual(no_ship.kind, "deal")
        self.assertTrue(any("shipping" in f for f in no_ship.flags))

    def test_baseline_choice(self):
        sold_small = summarize([400] * 3)
        sold_big = summarize([400] * 10)
        _, label, ok = choose_baseline(self.item, self.base, sold_small)
        self.assertEqual((label, ok), ("asking median", False))
        _, label, ok = choose_baseline(self.item, self.base, sold_big)
        self.assertEqual((label, ok), ("likely-sold median", True))
        asking_item = build_item({}, {"name": "D", "query": "d", "baseline": "asking"})
        _, label, ok = choose_baseline(asking_item, self.base, sold_big)
        self.assertEqual((label, ok), ("asking median", True))


class PipelineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "t.db"))
        self.item = build_item({}, {"name": "Deck", "query": "deck", "require_words": ["oled"], "sold_min_sample": 4})
        self.src = FakeSource()

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_full_cycle(self):
        normal = [raw(i, 500 + i * 3) for i in range(15)]
        junk = [raw(100, 40, title="Steam Deck OLED box only"), raw(101, 300, title="Steam Deck LCD")]
        self.src.listings = normal + junk
        rep = run_item(self.item, self.src, self.store, T0, "USD")
        self.assertEqual(len(rep.kept), 15)
        self.assertEqual(len(rep.excluded), 2)
        self.assertEqual(rep.asking.n, 15)
        self.assertTrue(rep.learning)
        self.assertEqual(rep.new_alerts, [])

        # The four cheapest sell. A complete scan marks them gone.
        self.src.listings = normal[4:] + junk
        rep = run_item(self.item, self.src, self.store, T0 + timedelta(hours=6), "USD")
        self.assertEqual(rep.gone_now, 4)
        self.assertEqual(rep.sold.n, 4)
        self.assertFalse(rep.learning)
        self.assertEqual(rep.baseline_label, "likely-sold median")

        # A cheap listing shows up: alert once, stay quiet on the next scan, re-alert on a price drop.
        self.src.listings = normal[4:] + [raw(200, 390)]
        rep = run_item(self.item, self.src, self.store, T0 + timedelta(hours=12), "USD")
        self.assertEqual([c.listing.item_id for c in rep.new_alerts], ["v1|200|0"])
        rep = run_item(self.item, self.src, self.store, T0 + timedelta(hours=18), "USD")
        self.assertEqual(rep.new_alerts, [])
        self.src.listings = normal[4:] + [raw(200, 360)]
        rep = run_item(self.item, self.src, self.store, T0 + timedelta(hours=24), "USD")
        self.assertEqual(len(rep.new_alerts), 1)

    def test_incomplete_scan_never_marks_gone(self):
        self.src.listings = [raw(i, 500 + i) for i in range(12)]
        run_item(self.item, self.src, self.store, T0, "USD")
        self.src.listings = self.src.listings[:5]
        self.src.complete = False
        rep = run_item(self.item, self.src, self.store, T0 + timedelta(hours=1), "USD")
        self.assertEqual(rep.gone_now, 0)
        self.assertTrue(any("sold tracking is paused" in w for w in rep.warnings))

    def test_reappearing_listing_is_not_sold(self):
        ls = [raw(i, 500 + i) for i in range(12)]
        self.src.listings = ls
        run_item(self.item, self.src, self.store, T0, "USD")
        self.src.listings = ls[1:]
        run_item(self.item, self.src, self.store, T0 + timedelta(hours=1), "USD")
        self.src.listings = ls
        rep = run_item(self.item, self.src, self.store, T0 + timedelta(hours=2), "USD")
        self.assertIsNone(rep.sold)


class ConfigTest(unittest.TestCase):
    def test_example_config_loads_and_filters_work(self):
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        cfg = load_config(os.path.join(here, "config.example.yaml"))
        deck = cfg.items[0]
        self.assertEqual(deck.require_words, ["oled", "512"])  # 512 parsed by YAML as int, coerced to text
        self.assertIn("for parts", deck.all_excludes())
        self.assertIn("carrying case", deck.all_excludes())
        f = ListingFilter(deck.require_words, deck.all_excludes(), cfg.currency)
        self.assertIsNone(f.reject_reason(normalize(raw(1, 400, title="Steam Deck OLED 512GB"))))
        self.assertTrue(cfg.database.endswith("pricewatch.db"))

    def test_bad_yaml_gives_readable_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "c.yaml")
            with open(path, "w") as fh:
                fh.write("ebay:\n  marketplace: EBAY_US\n   client_id: oops\n")
            with self.assertRaises(ConfigError) as ctx:
                load_config(path)
            self.assertIn("line 3", str(ctx.exception))
            self.assertIn("spaces", str(ctx.exception))

    def test_defaults_merge_exclude_lists(self):
        item = build_item({"exclude_words": ["a"], "deal_pct": 0.3}, {"name": "X", "query": "x", "exclude_words": ["b"]})
        self.assertEqual(item.exclude_words, ["a", "b"])
        self.assertEqual(item.deal_pct, 0.3)
        with self.assertRaises(ValueError):
            build_item({}, {"name": "X", "query": "x", "deal_pct_typo": 1})


class CredentialTest(unittest.TestCase):
    GOOD_ID = "Marshall-pricewat-PRD-1a2b3c4d5-6e7f8a9b"
    GOOD_SECRET = "PRD-1a2b3c4d5e6f-7a8b-9c0d-1e2f-3a4b"

    def probs(self, cid, sec, **kw):
        return " | ".join(credential_problems(AppConfig(items=[], client_id=cid, client_secret=sec, **kw)))

    def test_well_formed_keys_pass(self):
        self.assertEqual(self.probs(self.GOOD_ID, self.GOOD_SECRET), "")

    def test_common_mistakes(self):
        self.assertIn("placeholder", self.probs("YourApp-PRD-xxxxxxxx-xxxxxxxx", self.GOOD_SECRET))
        self.assertIn("Dev ID", self.probs(self.GOOD_ID, "0a1b2c3d-4e5f-6789-abcd-ef0123456789"))
        self.assertIn("Sandbox", self.probs("Marshall-pricewat-SBX-1a2b3c4d5-6e7f8a9b", "SBX-1a2b3c4d5e6f-7a8b"))
        self.assertEqual(self.probs("Marshall-pricewat-SBX-1a2b3c4d5-6e7f8a9b", "SBX-1a2b", sandbox=True), "")
        self.assertIn("quotes", self.probs("\u201c" + self.GOOD_ID + "\u201d", self.GOOD_SECRET))
        self.assertIn("identical", self.probs(self.GOOD_ID, self.GOOD_ID))
        self.assertIn("empty", self.probs(None, self.GOOD_SECRET))

    def test_env_var_overrides_file_and_is_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "c.yaml")
            with open(path, "w") as fh:
                fh.write(f"ebay:\n  client_id: {self.GOOD_ID}\n  client_secret: {self.GOOD_SECRET}\n"
                         "items:\n  - {name: X, query: x}\n")
            old = os.environ.get("EBAY_CLIENT_ID")
            os.environ["EBAY_CLIENT_ID"] = "stale-value"
            try:
                cfg = load_config(path)
            finally:
                if old is None:
                    del os.environ["EBAY_CLIENT_ID"]
                else:
                    os.environ["EBAY_CLIENT_ID"] = old
            self.assertEqual(cfg.client_id, "stale-value")
            self.assertIn("environment variable", cfg.client_id_source)
            self.assertEqual(cfg.client_secret_source, "config.yaml")
            self.assertIn("override config.yaml", " ".join(credential_problems(cfg)))

    def test_mask_hides_middle(self):
        self.assertEqual(mask(self.GOOD_SECRET), "PRD-...3a4b (36 characters)")
        self.assertEqual(mask(None), "(empty)")

    def test_libressl_warning_is_silenced(self):
        # A fresh interpreter: importing pricewatch must hide urllib3's LibreSSL warning.
        code = "import pricewatch, warnings; warnings.warn('urllib3 v2 only supports OpenSSL 1.1.1+')"
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        out = subprocess.run([sys.executable, "-c", code], cwd=here, capture_output=True, text=True)
        self.assertEqual(out.returncode, 0)
        self.assertNotIn("OpenSSL", out.stderr)


class OutputEncodingTest(unittest.TestCase):
    """Windows writes redirected output in cp1252, which has no sparkline characters."""

    def test_demo_survives_legacy_encoding(self):
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, PYTHONIOENCODING="cp1252")
            db = os.path.join(tmp, "d.db")
            proc = subprocess.run([sys.executable, "-m", "pricewatch", "demo", "--db", db, "--days", "3"],
                                  cwd=here, env=env, capture_output=True)
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
            self.assertIn("daily median", proc.stdout.decode("utf-8"))

    def test_config_with_bom_and_unicode(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "c.yaml")
            with open(path, "w", encoding="utf-8-sig") as fh:
                fh.write("items:\n  - name: Pokémon Booster Box\n    query: pokemon booster box\n")
            self.assertEqual(load_config(path).items[0].name, "Pokémon Booster Box")


class FakeResp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.text = str(body)

    def json(self):
        return self._body


class FakeSession:
    def __init__(self, total):
        self.total = total
        self.gets = []

    def post(self, url, **kw):
        return FakeResp(200, {"access_token": "tok", "expires_in": 7200})

    def get(self, url, headers=None, params=None, timeout=None):
        self.gets.append((headers, dict(params)))
        start, limit = params["offset"], params["limit"]
        n = max(0, min(limit, self.total - start))
        items = [raw(start + i, 100 + start + i) for i in range(n)]
        return FakeResp(200, {"total": self.total, "itemSummaries": items})


class RejectingSession(FakeSession):
    def post(self, url, **kw):
        return FakeResp(401, {"error": "invalid_client", "error_description": "client authentication failed"})


class EbayClientTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        path = os.path.join(self.tmp.name, "c.yaml")
        with open(path, "w") as fh:
            fh.write(
                "ebay:\n  client_id: id\n  client_secret: secret\n  ship_to: {country: US, zip: '10001'}\n"
                "items:\n  - name: Deck\n    query: steam deck\n    min_price: 150\n    max_price: 900\n"
                "    condition_ids: [3000, 1500]\n    max_pages: 3\n"
            )
        self.cfg = load_config(path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_request_shape(self):
        sess = FakeSession(total=50)
        client = EbayClient(self.cfg, session=sess)
        res = client.search(self.cfg.items[0])
        self.assertTrue(res.complete)
        self.assertEqual(len(res.main), 50)
        headers, params = sess.gets[0]
        self.assertEqual(headers["Authorization"], "Bearer tok")
        self.assertEqual(headers["X-EBAY-C-MARKETPLACE-ID"], "EBAY_US")
        self.assertEqual(headers["X-EBAY-C-ENDUSERCTX"], "contextualLocation=country%3DUS%2Czip%3D10001")
        self.assertEqual(
            params["filter"],
            "buyingOptions:{FIXED_PRICE},conditionIds:{3000|1500},price:[150..900],priceCurrency:USD",
        )

    def test_invalid_client_explains_causes(self):
        from pricewatch.ebay import EbayAuthError
        client = EbayClient(self.cfg, session=RejectingSession(total=0))
        with self.assertRaises(EbayAuthError) as ctx:
            client.token()
        self.assertIn("Account Deletion", str(ctx.exception))
        self.assertIn("Cert ID", str(ctx.exception))

    def test_pagination_and_cheap_pass(self):
        from dataclasses import replace

        sess = FakeSession(total=1000)
        client = EbayClient(self.cfg, session=sess)
        res = client.search(replace(self.cfg.items[0], max_pages=3))  # a page limit, as the daily budget sets it
        self.assertFalse(res.complete)
        self.assertEqual(len(res.main), 600)
        self.assertEqual([p["offset"] for _, p in sess.gets], [0, 200, 400, 0])
        self.assertEqual(sess.gets[-1][1]["sort"], "price")
        self.assertEqual(client.calls, 4)


if __name__ == "__main__":
    unittest.main()


class ServiceTest(unittest.TestCase):
    """The long-running NAS mode: python -m pricewatch serve."""

    def setUp(self):
        from pricewatch import service

        self.service = service
        self.tmp = tempfile.TemporaryDirectory()
        self.data = os.path.join(self.tmp.name, "data")
        os.makedirs(self.data)
        self.svc = service.Service(__import__("pathlib").Path(self.data), every_minutes=60)
        self.printed = []
        self._orig_print = service.print if hasattr(service, "print") else None
        service.print = lambda *a, **k: self.printed.append(" ".join(str(x) for x in a))
        self._orig_client = service.EbayClient

    def tearDown(self):
        del self.service.print
        self.service.EbayClient = self._orig_client
        self.tmp.cleanup()

    def write_config(self, keys=True, extra=""):
        with open(os.path.join(self.data, "config.yaml"), "w") as fh:
            fh.write("ebay:\n")
            if keys:
                fh.write(f"  client_id: {CredentialTest.GOOD_ID}\n  client_secret: {CredentialTest.GOOD_SECRET}\n")
            fh.write("items:\n  - name: Deck\n    query: steam deck oled\n    require_words: [oled]\n" + extra)

    def use_session(self, session):
        self.service.EbayClient = lambda cfg: EbayClient(cfg, session=session)

    def test_first_start_creates_config_and_waits(self):
        delay = self.svc.scan_once()
        self.assertEqual(delay, self.service.SETUP_RETRY_SECONDS)
        self.assertTrue(os.path.exists(os.path.join(self.data, "config.yaml")))
        self.assertIn("created", self.printed[-1])
        # The created file is the example: it loads, but has no keys yet.
        delay = self.svc.scan_once()
        self.assertEqual(delay, self.service.SETUP_RETRY_SECONDS)
        self.assertIn("waiting for eBay keys", self.printed[-1])

    def test_setup_messages_print_once(self):
        self.write_config(keys=False)
        for _ in range(3):
            self.svc.scan_once()
        self.assertEqual(sum("waiting for eBay keys" in p for p in self.printed), 1)

    def test_bad_yaml_keeps_running(self):
        with open(os.path.join(self.data, "config.yaml"), "w") as fh:
            fh.write("ebay:\n  marketplace: EBAY_US\n   client_id: oops\n")
        self.assertEqual(self.svc.scan_once(), self.service.SETUP_RETRY_SECONDS)
        self.assertIn("config problem", self.printed[-1])

    def test_rejected_keys_back_off(self):
        self.write_config()
        self.use_session(RejectingSession(total=0))
        self.assertEqual(self.svc.scan_once(), self.service.AUTH_RETRY_SECONDS)
        self.assertIn("invalid_client", self.printed[-1])
        self.assertNotIn("python -m pricewatch check", self.printed[-1])  # no shell in a NAS app

    def test_ebay_outage_is_not_blamed_on_keys(self):
        class OutageSession(FakeSession):
            def post(self, url, **kw):
                return FakeResp(503, {"error": "service unavailable"})

        self.write_config()
        self.use_session(OutageSession(total=0))
        self.assertEqual(self.svc.scan_once(), self.service.AUTH_RETRY_SECONDS)
        self.assertIn("could not reach eBay", self.printed[-1])
        self.assertNotIn("keys", self.printed[-1])

    def test_successful_scan_stores_history(self):
        self.write_config()
        self.use_session(FakeSession(total=30))
        self.assertEqual(self.svc.scan_once(), 60 * 60)
        self.assertTrue(any("scan done" in p for p in self.printed))
        store = Store(os.path.join(self.data, "pricewatch.db"))
        try:
            rows = store.runs("deck")
        finally:
            store.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["sample_size"], 30)

    def test_wait_wakes_on_config_edit(self):
        import threading
        import time

        self.write_config()
        self.service.POLL_SECONDS, old = 0.05, self.service.POLL_SECONDS
        try:
            path = os.path.join(self.data, "config.yaml")
            threading.Timer(0.2, lambda: os.utime(path, (time.time() + 5, time.time() + 5))).start()
            start = time.monotonic()
            self.svc.wait(30)
            self.assertLess(time.monotonic() - start, 5)
            self.assertIn("config.yaml changed", self.printed[-1])
        finally:
            self.service.POLL_SECONDS = old

    def test_log_rotates(self):
        from pathlib import Path

        log = self.service.TeeLog(Path(self.data) / "pricewatch.log", None, max_bytes=100)
        log.write("x" * 150)
        log.rotate_if_needed()
        log.write("fresh\n")
        log.fh.close()
        self.assertTrue(os.path.exists(os.path.join(self.data, "pricewatch.log.1")))
        with open(os.path.join(self.data, "pricewatch.log")) as fh:
            self.assertEqual(fh.read(), "fresh\n")


class ServeProcessTest(unittest.TestCase):
    def test_sigterm_stops_cleanly(self):
        import signal
        import time

        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with tempfile.TemporaryDirectory() as tmp:
            env = {k: v for k, v in os.environ.items() if not k.startswith("EBAY_")}
            proc = subprocess.Popen([sys.executable, "-m", "pricewatch", "serve", "--data", tmp, "--port", "0"],
                                    cwd=here, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not os.path.exists(os.path.join(tmp, "config.yaml")):
                time.sleep(0.1)
            proc.send_signal(signal.SIGTERM)
            out, _ = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0)
            text = out.decode("utf-8")
            self.assertIn("created", text)
            self.assertIn("stopped.", text)
            with open(os.path.join(tmp, "pricewatch.log"), encoding="utf-8") as fh:
                self.assertIn("stopped.", fh.read())

    def test_bad_interval_rejected(self):
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env = dict(os.environ, PRICEWATCH_EVERY="hourly")
        out = subprocess.run([sys.executable, "-m", "pricewatch", "serve", "--data", "x"],
                             cwd=here, env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(out.returncode, 2)
        self.assertIn("whole number", out.stderr)


# --- web page era: database upgrade, sold-tracking safety, item editing, web API -------------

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


class StoreUpgradeTest(unittest.TestCase):
    def test_old_database_upgrades_in_place(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "old.db")
            conn = sqlite3.connect(path)
            conn.executescript(OLD_SCHEMA)
            conn.execute("INSERT INTO runs (item_key, ts, median) VALUES ('deck', '2026-12-29T10:00:00+00:00', 733.92)")
            conn.execute("INSERT INTO listings VALUES ('deck','1','t','u','Used','2026-12-29','2026-12-29',500,500,'2026-12-30T00:00:00+00:00')")
            conn.commit()
            conn.close()
            store = Store(path)
            try:
                cols = {r["name"] for r in store.conn.execute("PRAGMA table_info(runs)")}
                self.assertIn("sold_median", cols)
                self.assertEqual(store.runs("deck")[0]["median"], 733.92)
                # an old "gone" row still counts as likely sold
                self.assertEqual(store.gone_totals("deck", datetime(2026, 12, 1, tzinfo=timezone.utc)), [500])
            finally:
                store.close()


class SoldTrackingSafetyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "t.db"))
        self.src = FakeSource()
        self.src.listings = [raw(i, 400 + i) for i in range(20)]

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def item(self, **kw):
        return build_item({}, {"name": "Deck", "query": "steam deck oled", "require_words": ["oled"], **kw})

    def test_changed_search_does_not_count_as_sold(self):
        run_item(self.item(), self.src, self.store, T0, "USD")
        self.src.listings = self.src.listings[:5]  # the new search matches fewer listings
        rep = run_item(self.item(query="steam deck oled 1tb"), self.src, self.store, T0 + timedelta(hours=1), "USD")
        self.assertTrue(rep.search_changed)
        self.assertEqual(rep.gone_now, 0)
        self.assertEqual(self.store.gone_totals("deck", T0 - timedelta(days=1)), [])
        events = [r["kind"] for r in self.store.conn.execute("SELECT kind FROM events")]
        self.assertIn("search_changed", events)

    def test_newly_excluded_listing_does_not_count_as_sold(self):
        self.src.listings.append(raw(99, 300, title="Steam Deck OLED 512GB carrying case"))
        run_item(self.item(), self.src, self.store, T0, "USD")
        run_item(self.item(exclude_words=["carrying case"]), self.src, self.store, T0 + timedelta(hours=1), "USD")
        self.src.listings = [l for l in self.src.listings if "case" not in l["title"]]
        rep = run_item(self.item(exclude_words=["carrying case"]), self.src, self.store, T0 + timedelta(hours=2), "USD")
        self.assertEqual(rep.gone_now, 0)
        self.assertEqual(self.store.gone_totals("deck", T0 - timedelta(days=1)), [])

    def test_scan_detail_and_price_history(self):
        run_item(self.item(), self.src, self.store, T0, "USD")
        self.src.listings[0] = raw(0, 350)
        rep = run_item(self.item(), self.src, self.store, T0 + timedelta(hours=1), "USD")
        self.assertEqual(rep.price_changes, 1)
        hist = self.store.conn.execute("SELECT total FROM price_history WHERE item_id='v1|0|0' ORDER BY ts").fetchall()
        self.assertEqual([r["total"] for r in hist], [400, 350])
        run = self.store.runs("deck")[-1]
        self.assertEqual(run["fetched"], 20)
        self.assertEqual(run["kept"], 20)


class ConfigEditTest(unittest.TestCase):
    def setUp(self):
        from pathlib import Path

        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "config.yaml"
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(here, "config.example.yaml"), encoding="utf-8") as fh:
            self.path.write_text(fh.read(), encoding="utf-8")
        self.store = Store(str(Path(self.tmp.name) / "pricewatch.db"))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_import_then_edit_from_database(self):
        from pricewatch import configedit as ce

        self.assertEqual(ce.import_yaml_items(self.path, self.store), 2)
        self.assertEqual(ce.import_yaml_items(self.path, self.store), 0)  # only once
        cfg = load_config(self.path)
        self.assertEqual(cfg.items_source, "web page")
        text = self.path.read_text(encoding="utf-8")
        self.assertNotIn("- name:", text)
        self.assertIn("# Phone push, free, no account", text)  # comments survive
        self.assertTrue((self.path.parent / "config.yaml.bak").exists())

        key, saved = ce.save_item(self.store, cfg.defaults, None, {
            "name": "Switch OLED", "query": "switch oled", "min_price": "$120", "max_price": "",
            "require_words": "oled, white", "condition_ids": ["3000"], "deal_pct": "0.25"})
        self.assertEqual(saved["min_price"], 120)
        self.assertEqual(saved["require_words"], ["oled", "white"])
        self.assertNotIn("max_price", saved)
        with self.assertRaises(ValueError):
            ce.save_item(self.store, cfg.defaults, None, {"name": "Switch OLED", "query": "x"})
        with self.assertRaises(ValueError) as ctx:
            ce.save_item(self.store, cfg.defaults, None, {"name": "Y", "query": "y", "min_sample": "lots"})
        self.assertIn("whole number", str(ctx.exception))

    def test_rename_moves_history_and_remove_keeps_it(self):
        from pricewatch import configedit as ce

        ce.save_item(self.store, {}, None, {"name": "Deck", "query": "steam deck"})
        self.store.record_run("deck", T0, 10, 10, True, None)
        ce.save_item(self.store, {}, "deck", {"name": "Deck OLED", "query": "steam deck"})
        self.assertEqual(len(self.store.runs("deck-oled")), 1)
        self.assertEqual(len(self.store.runs("deck")), 0)
        ce.remove_item(self.store, "deck-oled")
        self.assertEqual(self.store.watch_items(), [])
        self.assertEqual(len(self.store.runs("deck-oled")), 1)
        meta = self.store.conn.execute("SELECT settings FROM item_meta WHERE item_key='deck-oled'").fetchone()
        key = ce.restore_item(self.store, {}, __import__("json").loads(meta["settings"]))
        self.assertEqual(key, "deck-oled")

    def test_settings_keep_comments(self):
        from pricewatch import configedit as ce

        ce.save_settings(self.path, {"client_id": "Abc-PRD-1", "client_secret": "PRD-2", "ship_to_zip": "07030",
                                     "ntfy_topic": "pw-x", "scan_every_minutes": 30, "web_password": "hunter2"})
        cfg = load_config(self.path)
        self.assertEqual((cfg.client_id, cfg.ship_to_zip, cfg.scan_every_minutes), ("Abc-PRD-1", "07030", 30))
        self.assertTrue(ce.check_password("hunter2", cfg.web_password_hash, None))
        self.assertFalse(ce.check_password("nope", cfg.web_password_hash, None))
        self.assertNotIn("hunter2", self.path.read_text(encoding="utf-8"))
        self.assertIn("# Applies to every item", self.path.read_text(encoding="utf-8"))


class WebApiTest(unittest.TestCase):
    """The real HTTP server on a free port, with a fake eBay behind it."""

    def setUp(self):
        import threading
        from pathlib import Path

        from pricewatch import service, web

        self.tmp = tempfile.TemporaryDirectory()
        data = Path(self.tmp.name)
        (data / "config.yaml").write_text(
            f"ebay:\n  client_id: {CredentialTest.GOOD_ID}\n  client_secret: {CredentialTest.GOOD_SECRET}\n"
            "items:\n  - name: Deck\n    query: steam deck\n", encoding="utf-8")
        self.svc = service.Service(data, every_minutes=60)
        self._orig = (service.EbayClient, web.EbayClient)
        fake = lambda cfg: EbayClient(cfg, session=FakeSession(total=30))  # noqa: E731
        service.EbayClient = web.EbayClient = fake
        service.print = lambda *a, **k: None
        self.svc.scan_once()  # imports the YAML item, first scan
        self.server = web.make_server(self.svc, "127.0.0.1", 0)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.cookie = None

    def tearDown(self):
        from pricewatch import service, web

        self.server.shutdown()
        self.server.server_close()
        service.EbayClient, web.EbayClient = self._orig
        del service.print
        self.tmp.cleanup()

    def call(self, method, path, body=None, header=True):
        import json
        import urllib.error
        import urllib.request

        req = urllib.request.Request(self.base + path, method=method,
                                     data=None if body is None else json.dumps(body).encode())
        if body is not None:
            req.add_header("Content-Type", "application/json")
        if header:
            req.add_header("X-Pricewatch", "1")
        if self.cookie:
            req.add_header("Cookie", self.cookie)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                if r.headers.get("Set-Cookie"):
                    self.cookie = r.headers["Set-Cookie"].split(";")[0]
                raw_ = r.read()
                return r.status, (json.loads(raw_) if r.headers.get_content_type() == "application/json" else raw_)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_state_page_and_item(self):
        code, st = self.call("GET", "/api/state")
        self.assertEqual(code, 200)
        self.assertEqual([i["key"] for i in st["items"]], ["deck"])
        self.assertEqual(st["items"][0]["last"]["sample_size"], 30)
        code, page = self.call("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn(b"pricewatch", page)
        code, d = self.call("GET", "/api/items/deck")
        self.assertEqual(code, 200)
        self.assertEqual(len(d["cheapest"]), 25)
        code, _ = self.call("GET", "/static/../web.py")
        self.assertEqual(code, 404)

    def test_changes_need_header(self):
        code, _ = self.call("POST", "/api/items", {"values": {"name": "X", "query": "x"}}, header=False)
        self.assertEqual(code, 403)

    def test_add_edit_pause_remove(self):
        code, r = self.call("POST", "/api/items", {"values": {"name": "Switch", "query": "switch oled"}})
        self.assertEqual((code, r["key"]), (200, "switch"))
        self.assertIn("switch", self.svc.pending)  # scanned right away
        code, r = self.call("POST", "/api/items", {"values": {"name": "", "query": "x"}})
        self.assertEqual(code, 400)
        code, r = self.call("PUT", "/api/items/switch", {"values": {"name": "Switch OLED", "query": "switch oled"}})
        self.assertEqual(r["key"], "switch-oled")
        self.assertEqual(self.call("POST", "/api/items/switch-oled/enabled", {"enabled": False})[0], 200)
        self.assertEqual(self.call("DELETE", "/api/items/deck")[0], 200)
        code, a = self.call("GET", "/api/archived")
        self.assertEqual([x["key"] for x in a["archived"]], ["deck"])
        code, r = self.call("POST", "/api/archived/deck/restore", {})
        self.assertEqual(r["key"], "deck")

    def test_test_search_and_settings_hide_keys(self):
        code, r = self.call("POST", "/api/test-search", {"values": {"name": "T", "query": "steam deck"}})
        self.assertEqual(code, 200)
        self.assertEqual(r["total"], 30)
        code, s = self.call("GET", "/api/settings")
        self.assertNotIn(CredentialTest.GOOD_SECRET, str(s))
        self.assertTrue(self.call("POST", "/api/check-keys", {})[1]["ok"])

    def test_password(self):
        self.call("POST", "/api/settings", {"web_password": "s3cret"})
        self.assertEqual(self.call("GET", "/api/state")[0], 401)
        self.assertEqual(self.call("GET", "/")[0], 200)  # the page itself loads and shows a login box
        import time as _t
        t = _t.monotonic()
        self.assertEqual(self.call("POST", "/api/login", {"password": "wrong"})[0], 401)
        self.assertGreater(_t.monotonic() - t, 0.9)  # slows guessing
        self.assertEqual(self.call("POST", "/api/login", {"password": "s3cret"})[0], 200)
        self.assertEqual(self.call("GET", "/api/state")[0], 200)


class PartialScanTest(unittest.TestCase):
    def test_request_scan_only_scans_named_items(self):
        from pathlib import Path

        from pricewatch import service

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            (data / "config.yaml").write_text(
                f"ebay:\n  client_id: {CredentialTest.GOOD_ID}\n  client_secret: {CredentialTest.GOOD_SECRET}\n"
                "items:\n  - name: A\n    query: a\n  - name: B\n    query: b\n", encoding="utf-8")
            orig = service.EbayClient
            service.EbayClient = lambda cfg: EbayClient(cfg, session=FakeSession(total=12))
            service.print = lambda *a, **k: None
            try:
                svc = service.Service(data, 60)
                svc.scan_once(None)
                svc.scan_once({"b"})
                store = Store(str(data / "pricewatch.db"))
                try:
                    self.assertEqual((len(store.runs("a")), len(store.runs("b"))), (1, 2))
                finally:
                    store.close()
            finally:
                service.EbayClient = orig
                del service.print


class PerItemScheduleTest(unittest.TestCase):
    def test_fast_item_scans_on_its_own_schedule(self):
        from pathlib import Path

        from pricewatch import configedit as ce
        from pricewatch import service

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            (data / "config.yaml").write_text(
                f"ebay:\n  client_id: {CredentialTest.GOOD_ID}\n  client_secret: {CredentialTest.GOOD_SECRET}\n"
                "items:\n  - name: Fast\n    query: a\n    scan_every_minutes: 15\n  - name: Slow\n    query: b\n",
                encoding="utf-8")
            orig = service.EbayClient
            service.EbayClient = lambda cfg: EbayClient(cfg, session=FakeSession(total=12))
            service.print = lambda *a, **k: None
            try:
                svc = service.Service(data, 60)
                wait = svc.scan_once(None)
                self.assertAlmostEqual(wait, 15 * 60, delta=5)  # the fast item is next
                # 20 minutes later: only the fast item is due
                for k in svc.last_scanned:
                    svc.last_scanned[k] -= 20 * 60
                svc.scan_once(set(), due=True)
                store = Store(str(data / "pricewatch.db"))
                try:
                    self.assertEqual((len(store.runs("fast")), len(store.runs("slow"))), (2, 1))
                    # a restart picks the schedule up from the database instead of rescanning everything
                    svc2 = service.Service(data, 60)
                    svc2.scan_once(set(), due=True)
                    self.assertEqual((len(store.runs("fast")), len(store.runs("slow"))), (2, 1))
                    # set from the web form; blank means "follow the app's schedule"
                    cfg = load_config(data / "config.yaml")
                    _, saved = ce.save_item(store, cfg.defaults, "slow", {"name": "Slow", "query": "b", "scan_every_minutes": "30"})
                    self.assertEqual(saved["scan_every_minutes"], 30)
                    _, saved = ce.save_item(store, cfg.defaults, "slow", {"name": "Slow", "query": "b", "scan_every_minutes": ""})
                    self.assertNotIn("scan_every_minutes", saved)
                    with self.assertRaises(ValueError):
                        ce.save_item(store, cfg.defaults, "slow", {"name": "Slow", "query": "b", "scan_every_minutes": "0"})
                finally:
                    store.close()
            finally:
                service.EbayClient = orig
                del service.print


class UpdaterTest(unittest.TestCase):
    def test_split_ref(self):
        from pricewatch.updater import UpdateError, split_ref

        self.assertEqual(split_ref("ghcr.io/marshenmanhunter/pricewatch:latest"), ("ghcr.io", "marshenmanhunter/pricewatch", "latest"))
        self.assertEqual(split_ref("ghcr.io/a/b"), ("ghcr.io", "a/b", "latest"))
        self.assertEqual(split_ref("localhost:5000/b:2"), ("localhost:5000", "b", "2"))
        self.assertEqual(split_ref("nginx"), ("registry-1.docker.io", "library/nginx", "latest"))
        with self.assertRaises(UpdateError):
            split_ref("ghcr.io/a/b@sha256:abc")

    def test_clone_keeps_your_settings_and_drops_the_old_images(self):
        from pricewatch.updater import clone_spec

        cid = "c" * 64
        old = {
            "Id": cid, "Name": "/pricewatch",
            "Config": {"Hostname": cid[:12], "Image": "ghcr.io/x/pricewatch:latest",
                       "Env": ["TZ=UTC", "PRICEWATCH_EVERY=30", "PATH=/usr/bin", "PRICEWATCH_REVISION=old"],
                       "Labels": {"com.docker.compose.project": "pricewatch", "org.opencontainers.image.revision": "old",
                                  "io.casaos.thing": "1"},
                       "Cmd": ["python", "-m", "pricewatch", "serve"], "ExposedPorts": {"8399/tcp": {}}},
            "HostConfig": {"Binds": ["/DATA/AppData/pricewatch:/data"], "PortBindings": {"8399/tcp": [{"HostPort": "8399"}]},
                           "RestartPolicy": {"Name": "unless-stopped"}, "NetworkMode": "pricewatch_default"},
            "Mounts": [{"Type": "bind", "Source": "/DATA/AppData/pricewatch", "Destination": "/data"},
                       {"Type": "volume", "Name": "anon123", "Destination": "/cache", "RW": True}],
            "NetworkSettings": {"Networks": {
                "pricewatch_default": {"Aliases": ["pricewatch", cid[:12]], "NetworkID": "n1", "IPAddress": "172.18.0.2"},
                "other": {"Aliases": None}}},
        }
        image = {"Config": {"Env": ["PATH=/usr/bin", "PRICEWATCH_EVERY=60"], "Labels": {"org.opencontainers.image.title": "pricewatch"},
                            "Cmd": ["python", "-m", "pricewatch", "serve"], "ExposedPorts": {"8399/tcp": {}}}}
        spec, extra = clone_spec(old, image, "ghcr.io/x/pricewatch:latest")
        self.assertNotIn("Hostname", spec)
        self.assertEqual(spec["Env"], ["TZ=UTC", "PRICEWATCH_EVERY=30"])  # yours kept, image defaults and build number dropped
        self.assertEqual(spec["Labels"], {"com.docker.compose.project": "pricewatch", "io.casaos.thing": "1"})
        self.assertNotIn("Cmd", spec)
        self.assertEqual(spec["ExposedPorts"], {})
        self.assertEqual(spec["HostConfig"]["PortBindings"], {"8399/tcp": [{"HostPort": "8399"}]})
        self.assertIn("anon123:/cache", spec["HostConfig"]["Binds"])  # anonymous volume carried over
        self.assertEqual(spec["NetworkingConfig"]["EndpointsConfig"], {"pricewatch_default": {"Aliases": ["pricewatch"]}})
        self.assertEqual(list(extra), ["other"])

    def test_latest_info_reads_the_registry(self):
        import json as _json

        from pricewatch import updater

        class R:
            def __init__(self, data, headers=None):
                self.data, self.headers, self.status_code = data, headers or {}, 200

            def json(self):
                return self.data

            def raise_for_status(self):
                pass

        class S:
            def get(self, url, params=None, headers=None, timeout=None):
                if url.endswith("/token"):
                    return R({"token": "t"})
                if url.endswith("/manifests/latest"):
                    return R({"manifests": [{"digest": "sha256:arm", "platform": {"os": "linux", "architecture": "arm64"}},
                                            {"digest": "sha256:amd", "platform": {"os": "linux", "architecture": "amd64"}},
                                            {"digest": "sha256:att", "platform": {"os": "unknown", "architecture": "unknown"}}]},
                             {"Docker-Content-Digest": "sha256:index"})
                if "/manifests/sha256:" in url:
                    return R({"config": {"digest": "sha256:cfg"}})
                if url.endswith("/blobs/sha256:cfg"):
                    return R({"config": {"Labels": {updater.REV_LABEL: "abc123", "org.opencontainers.image.source": "https://github.com/a/b"}}})
                raise AssertionError(url)

        info = updater.latest_info("ghcr.io/a/pricewatch:latest", session=S())
        self.assertEqual((info["revision"], info["digest"], info["source"]), ("abc123", "sha256:index", "https://github.com/a/b"))
        self.assertEqual(_json.loads(_json.dumps(info))["revision"], "abc123")

    def test_status_without_docker_explains_and_offers_ssh(self):
        from types import SimpleNamespace

        from pricewatch import updater

        with tempfile.TemporaryDirectory() as tmp:
            from pathlib import Path

            svc = SimpleNamespace(data_dir=Path(tmp), cfg=None, stopping=True, phase="idle")
            old_env = os.environ.get("PRICEWATCH_REVISION")
            os.environ["PRICEWATCH_REVISION"] = "aaa"
            orig_sock = updater.SOCKET
            updater.SOCKET = os.path.join(tmp, "no.sock")
            try:
                u = updater.Updater(svc)
                u.info = {"revision": "bbb"}
                st = u.status()
                self.assertTrue(st["available"])
                self.assertFalse(st["can_install"])
                self.assertIn("no Docker access", st["why_not"])
                self.assertIn("docker compose pull", st["ssh_command"])
                with self.assertRaises(updater.UpdateError):
                    u.install()
                self.assertFalse(u.installing)
                u.info = {"revision": "aaa"}
                self.assertFalse(u.status()["available"])
            finally:
                updater.SOCKET = orig_sock
                if old_env is None:
                    del os.environ["PRICEWATCH_REVISION"]
                else:
                    os.environ["PRICEWATCH_REVISION"] = old_env


class AlertSetupTest(unittest.TestCase):
    def test_problem_alerts_once_and_on_recovery(self):
        from pathlib import Path
        from types import SimpleNamespace

        from pricewatch import notify, service

        sent = []
        orig = notify.send_message
        notify.send_message = lambda cfg, title, body, *a, **k: sent.append(title) or []
        try:
            with tempfile.TemporaryDirectory() as tmp:
                svc = service.Service(Path(tmp), 60)
                svc.cfg = SimpleNamespace(notify_problems=True, ntfy_topic="t", discord_webhook=None)
                svc.set_problem("no_keys", "waiting for eBay keys")
                svc.problem_alert()
                self.assertEqual(sent, [])  # not set up yet is not broken
                svc.set_problem("bad_keys", "eBay rejected your keys (invalid_client)")
                svc.problem_alert()
                svc.problem_alert()
                self.assertEqual(sent, ["pricewatch needs attention"])  # once, not every scan
                svc.set_problem("network", "could not reach eBay: timeout")
                svc.problem_alert()
                self.assertEqual(len(sent), 1)  # short hiccups wait 30 minutes
                svc.set_problem(None)
                svc.problem_alert()
                self.assertEqual(sent[-1], "pricewatch is back to normal")
                svc.cfg.notify_problems = False
                svc.set_problem("bad_keys", "eBay rejected your keys (invalid_client)")
                svc.problem_alert()
                self.assertEqual(len(sent), 2)
        finally:
            notify.send_message = orig

    def test_ntfy_links_and_qr(self):
        from pricewatch.web import App

        cfg = AppConfig(items=[], ntfy_topic="pricewatch-abc", ntfy_server="https://ntfy.sh")
        self.assertEqual(App.ntfy_links(cfg), ("ntfy://ntfy.sh/pricewatch-abc?display=pricewatch", "https://ntfy.sh/pricewatch-abc"))
        cfg = AppConfig(items=[], ntfy_topic="x", ntfy_server="http://nas.local:8080")
        self.assertIn("secure=false", App.ntfy_links(cfg)[0])
        self.assertEqual(App.ntfy_links(AppConfig(items=[])), ("", ""))


class WebAlertsAndUpdatesTest(WebApiTest):
    def test_static_files_are_revalidated(self):
        import urllib.error
        import urllib.request

        with urllib.request.urlopen(self.base + "/static/app.js", timeout=10) as r:
            tag = r.headers["ETag"]
            self.assertEqual(r.headers.get_all("Cache-Control"), ["no-cache"])
        req = urllib.request.Request(self.base + "/static/app.js", headers={"If-None-Match": tag})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(cm.exception.code, 304)

    def test_alert_setup_flow(self):
        self.assertEqual(self.call("POST", "/api/settings", {"ntfy_topic": "has spaces"})[0], 400)
        self.assertEqual(self.call("GET", "/api/ntfy-qr.svg")[0], 404)
        self.call("POST", "/api/settings", {"ntfy_topic": "pricewatch-k3j9x2abcd", "notify_problems": False})
        code, st = self.call("GET", "/api/settings")
        self.assertEqual(st["ntfy_app_link"], "ntfy://ntfy.sh/pricewatch-k3j9x2abcd?display=pricewatch")
        self.assertFalse(st["notify_problems"])
        code, svg = self.call("GET", "/api/ntfy-qr.svg")
        self.assertEqual(code, 200)
        self.assertIn(b"<svg", svg)
        self.call("POST", "/api/settings", {"ntfy_server": "https://push.example.com/"})
        self.assertEqual(self.call("GET", "/api/settings")[1]["ntfy_server"], "https://push.example.com")
        self.assertEqual(self.call("POST", "/api/settings", {"ntfy_server": "push.example.com"})[0], 400)
        self.call("POST", "/api/settings", {"auto_update": True})
        self.assertTrue(load_config(self.svc.config_path).auto_update)

    def test_update_endpoints_without_updater(self):
        self.assertEqual(self.call("POST", "/api/update/check")[0], 400)
        code, st = self.call("GET", "/api/state")
        self.assertIsNone(st["update"])


class AlertDeliveryTest(unittest.TestCase):
    """A push that reaches nobody must be sent again. One that got through must not repeat."""

    def setUp(self):
        from types import SimpleNamespace

        import requests

        self.down = set()
        self.posts = []

        def post(url, json=None, timeout=None):
            self.posts.append(url)
            if url in self.down:
                raise requests.ConnectionError("down")
            return SimpleNamespace(raise_for_status=lambda: None)

        self._orig = requests.post
        requests.post = post
        self.tmp = tempfile.TemporaryDirectory()
        self.src = FakeSource()
        self.src.listings = [raw(i, 500 + i) for i in range(20)] + [raw(99, 350)]

    def tearDown(self):
        import requests

        requests.post = self._orig
        self.tmp.cleanup()

    def scans(self, n, notify_cfg, before_scan=None):
        """Run n scans through the real service loop body. Returns the number of alert_log rows."""
        from pathlib import Path

        from pricewatch import service

        data = Path(self.tmp.name)
        (data / "config.yaml").write_text(
            f"ebay:\n  client_id: {CredentialTest.GOOD_ID}\n  client_secret: {CredentialTest.GOOD_SECRET}\n"
            f"notify:\n{notify_cfg}"
            "items:\n  - name: Deck\n    query: steam deck\n    baseline: asking\n    check_stock: false\n",
            encoding="utf-8")

        class Client:
            calls = 0

            def __init__(self, cfg):
                pass

            def token(self):
                return "t"

            search = staticmethod(self.src.search)

        orig = service.EbayClient
        service.EbayClient, service.print = Client, lambda *a, **k: None
        try:
            svc = service.Service(data, 60)
            for i in range(n):
                if before_scan:
                    before_scan(i)
                svc.scan_once()
            store = Store(svc.cfg.database)
            rows = store.conn.execute("SELECT COUNT(*) FROM alert_log").fetchone()[0]
            store.close()
            return rows
        finally:
            service.EbayClient = orig
            del service.print

    NTFY = "  ntfy_topic: t\n  ntfy_server: http://ntfy\n"
    BOTH = NTFY + "  discord_webhook: http://discord\n"

    def test_failed_push_is_sent_again_then_stops(self):
        self.down = {"http://ntfy"}
        rows = self.scans(4, self.NTFY, lambda i: self.down.clear() if i == 2 else None)
        self.assertEqual(len(self.posts), 3)  # failed, failed, delivered, quiet
        self.assertEqual(rows, 1)  # the web page lists the deal once, not once per try

    def test_one_working_channel_counts_as_delivered(self):
        self.down = {"http://ntfy"}
        self.scans(3, self.BOTH)
        self.assertEqual(self.posts, ["http://ntfy", "http://discord"])

    def test_failed_scan_retries_sooner_and_one_bad_item_is_no_outage(self):
        from pathlib import Path
        from types import SimpleNamespace

        from pricewatch import service

        svc = service.Service(Path(self.tmp.name), 60)
        items = [build_item({}, {"name": n, "query": n}) for n in ("a", "b")]
        cfg = SimpleNamespace(items=items, scan_every_minutes=None)
        svc.last_scanned = {"a": 1000.0, "b": 1000.0}
        svc.failing = {"a": "boom"}
        self.assertEqual((svc.next_due(items[0]), svc.next_due(items[1])), (1900.0, 4600.0))
        svc._check_failing(cfg)
        self.assertIsNone(svc.problem)
        svc.failing["b"] = "boom"
        svc._check_failing(cfg)
        self.assertEqual(svc.problem_kind, "scans")
        items[0].scan_every_minutes = 5  # a short schedule is never slowed down
        self.assertEqual(svc.next_due(items[0]), 1300.0)

    def test_failed_problem_alert_is_sent_again(self):
        from pathlib import Path
        from types import SimpleNamespace

        from pricewatch import service

        service.print = lambda *a, **k: None
        try:
            svc = service.Service(Path(self.tmp.name), 60)
            svc.cfg = SimpleNamespace(notify_problems=True, ntfy_topic="t", ntfy_server="http://ntfy", discord_webhook=None)
            svc.set_problem("bad_keys", "eBay rejected your keys (invalid_client)")
            self.down = {"http://ntfy"}
            svc.problem_alert()
            self.down.clear()
            svc.problem_alert()
            svc.problem_alert()
            self.assertEqual(len(self.posts), 2)
        finally:
            del service.print


class DemoSafetyTest(unittest.TestCase):
    def test_demo_never_erases_a_named_file_unasked(self):
        import contextlib
        import io

        from pricewatch.cli import build_parser

        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "pricewatch.db")
            with open(db, "w") as fh:
                fh.write("history")
            args = build_parser().parse_args(["demo", "--db", db, "--days", "1"])
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(args.func(args), 2)
            with open(db) as fh:
                self.assertEqual(fh.read(), "history")
            args = build_parser().parse_args(["demo", "--db", db, "--days", "1", "--force"])
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(args.func(args), 0)


class LoginTest(unittest.TestCase):
    def test_guessing_gets_slower_per_address(self):
        from pricewatch.web import LOGIN_FREE_TRIES, ApiError, LoginGuard

        g = LoginGuard()
        ran = []
        for _ in range(LOGIN_FREE_TRIES):
            self.assertFalse(g.check("a", lambda: False))
        with self.assertRaises(ApiError) as cm:
            g.check("a", lambda: ran.append(1) or True)
        self.assertEqual(cm.exception.status, 429)
        self.assertEqual(ran, [])  # the password is not even checked while waiting
        self.assertTrue(g.check("b", lambda: True))  # nobody else is locked out
        g.fails["a"] = (LOGIN_FREE_TRIES, 0.0)  # the wait is over
        self.assertTrue(g.check("a", lambda: True))
        self.assertNotIn("a", g.fails)

    def test_non_ascii_input_is_refused_not_a_crash(self):
        from types import SimpleNamespace

        from pathlib import Path

        from pricewatch.configedit import check_password
        from pricewatch.web import App

        with tempfile.TemporaryDirectory() as tmp:
            app = App(SimpleNamespace(data_dir=Path(tmp), config_path=Path(tmp) / "config.yaml"))
            self.assertFalse(app.cookie_ok("1.\u00e9"))
            self.assertFalse(app.cookie_ok("\u00b2.x"))
            self.assertTrue(app.cookie_ok(app.make_cookie()))
        self.assertTrue(check_password("caf\u00e9", None, "caf\u00e9"))
        self.assertFalse(check_password("caf\u00e9", None, "cafe"))


class StockCheckTest(unittest.TestCase):
    def test_client_reads_stock_20_per_call(self):
        class S(FakeSession):
            def get(self, url, headers=None, params=None, timeout=None):
                self.gets.append((url, dict(params)))
                ids = params["item_ids"].split(",")
                items = []
                for iid in ids:
                    n = int(iid.split("|")[1])
                    if n == 0:
                        est = [{"estimatedAvailabilityStatus": "OUT_OF_STOCK", "estimatedAvailableQuantity": 0}]
                    elif n == 1:
                        est = [{"estimatedAvailabilityStatus": "LIMITED_STOCK", "estimatedAvailableQuantity": 1}]
                    elif n == 2:
                        items.append({"itemId": iid, "itemEndDate": "2020-01-01T00:00:00.000Z",
                                      "estimatedAvailabilities": [{"estimatedAvailabilityStatus": "IN_STOCK"}]})
                        continue
                    elif n == 3:
                        continue  # eBay says nothing about this one
                    else:
                        est = [{"estimatedAvailabilityStatus": "IN_STOCK", "estimatedAvailableQuantity": 4}]
                    items.append({"itemId": iid, "estimatedAvailabilities": est})
                return FakeResp(200, {"items": items})

        cfg = AppConfig(items=[], client_id="a", client_secret="b")
        sess = S(0)
        client = EbayClient(cfg, session=sess)
        ids = [f"v1|{i}|0" for i in range(25)]
        got = client.availability(ids)
        self.assertEqual(client.calls, 2)  # 20 + 5
        self.assertTrue(sess.gets[0][0].endswith("/buy/browse/v1/item/"))
        self.assertEqual(got["v1|0|0"]["status"], "OUT_OF_STOCK")
        self.assertEqual((got["v1|1|0"]["status"], got["v1|1|0"]["qty"]), ("LIMITED_STOCK", 1))
        self.assertTrue(got["v1|2|0"]["ended"])
        self.assertEqual(got["v1|3|0"], {"missing": True})  # asked, but eBay had nothing on it
        self.assertEqual(got["v1|4|0"]["status"], "IN_STOCK")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "t.db"))
        self.item = build_item({}, {"name": "Deck", "query": "steam deck oled", "require_words": ["oled"], "baseline": "asking"})

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def source(self, stock=None, fail=False):
        src = FakeSource()
        src.listings = [raw(i, 500 + i) for i in range(30)] + [raw(90, 250), raw(91, 260), raw(92, 270)]
        src.checked = []

        def availability(ids):
            src.checked.append(list(ids))
            if fail:
                raise RuntimeError("stock check failed (403)")
            return stock or {}
        src.availability = availability
        return src

    def test_sold_out_deal_is_skipped_and_not_counted_as_sold(self):
        src = self.source({"v1|90|0": {"status": "OUT_OF_STOCK", "qty": 0, "ended": False},
                           "v1|91|0": {"status": "LIMITED_STOCK", "qty": 1, "ended": False},
                           "v1|92|0": {"status": "IN_STOCK", "qty": 3, "ended": True}})
        rep = run_item(self.item, src, self.store, T0, "USD")
        self.assertTrue({"v1|90|0", "v1|91|0", "v1|92|0"} <= set(src.checked[0]))  # the cheap end is verified
        asked = [i for call in src.checked for i in call]
        self.assertEqual(len(asked), len(set(asked)))  # later rounds only ask about new listings
        self.assertEqual([c.listing.item_id for c in rep.new_alerts], ["v1|91|0"])
        self.assertIn("only 1 left", rep.new_alerts[0].flags)
        self.assertEqual(rep.unbuyable, 2)
        reasons = {l.item_id: r for l, r in rep.excluded}
        self.assertEqual((reasons["v1|90|0"], reasons["v1|92|0"]), ("out of stock", "listing ended"))
        row = self.store.conn.execute("SELECT status, exclude_reason FROM listings WHERE item_id='v1|90|0'").fetchone()
        self.assertEqual((row["status"], row["exclude_reason"]), ("excluded", "out of stock"))
        # it vanishes later: not a sale
        src.listings = [l for l in src.listings if l["itemId"] != "v1|90|0"]
        run_item(self.item, src, self.store, T0 + timedelta(hours=1), "USD")
        self.assertNotIn(250, self.store.gone_totals("deck", T0 - timedelta(days=1)))

    def test_back_in_stock_comes_back(self):
        src = self.source({"v1|90|0": {"status": "OUT_OF_STOCK", "qty": 0, "ended": False}})
        run_item(self.item, src, self.store, T0, "USD")
        src.availability = lambda ids: {i: {"status": "IN_STOCK", "qty": 2, "ended": False} for i in ids}
        rep = run_item(self.item, src, self.store, T0 + timedelta(hours=1), "USD")
        self.assertNotIn("v1|90|0", [c.listing.item_id for c in rep.candidates])  # sold-out result reused for 2 hours
        rep = run_item(self.item, src, self.store, T0 + timedelta(hours=3), "USD")
        self.assertIn("v1|90|0", [c.listing.item_id for c in rep.candidates])

    def test_failed_check_never_blocks_alerts(self):
        rep = run_item(self.item, self.source(fail=True), self.store, T0, "USD")
        self.assertEqual(len(rep.new_alerts), 3)
        self.assertTrue(any("stock check failed" in w for w in rep.warnings))

    def test_switch_off(self):
        item = build_item({}, {"name": "Deck", "query": "steam deck oled", "require_words": ["oled"], "baseline": "asking",
                               "check_stock": False})
        src = self.source({"v1|90|0": {"status": "OUT_OF_STOCK", "qty": 0, "ended": False}})
        rep = run_item(item, src, self.store, T0, "USD")
        self.assertEqual(len(rep.new_alerts), 3)  # sold-out listing kept: you turned the check off
        item2 = build_item({}, {"name": "Deck", "query": "steam deck oled", "require_words": ["oled"], "baseline": "asking",
                                "check_stock": False, "check_variations": False})
        src2 = self.source({})
        run_item(item2, src2, Store(os.path.join(self.tmp.name, "t2.db")), T0, "USD")
        self.assertEqual(src2.checked, [])  # both checks off: no lookups at all


def variant(vid, price, storage, color="White", stock="IN_STOCK", qty=3, ship=0.0):
    return {"itemId": f"v1|777|{vid}", "title": "Steam Deck OLED", "price": {"value": f"{price:.2f}", "currency": "USD"},
            "shippingOptions": [{"shippingCost": {"value": f"{ship:.2f}", "currency": "USD"}}],
            "localizedAspects": [{"name": "Brand", "value": "Valve"}, {"name": "Storage", "value": storage},
                                 {"name": "Color", "value": color}],
            "estimatedAvailabilities": [{"estimatedAvailabilityStatus": stock, "estimatedAvailableQuantity": qty}],
            "condition": "Used", "conditionId": "3000", "itemWebUrl": f"https://www.ebay.com/itm/777?var={vid}"}


GROUP_RAW = raw(777, 300, title="Steam Deck OLED 512GB 1TB 64GB", itemGroupType="SELLER_DEFINED_VARIATIONS",
                itemGroupHref="https://api.ebay.com/buy/browse/v1/item/get_items_by_item_group?item_group_id=777")


class OptionPricingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "t.db"))
        self.item = build_item({}, {"name": "Deck", "query": "steam deck oled", "require_words": ["oled", "512"],
                                    "exclude_words": ["1tb"], "baseline": "asking"})
        self.src = FakeSource()
        self.src.listings = [raw(i, 500 + i, title="Steam Deck OLED 512GB") for i in range(30)] + [dict(GROUP_RAW)]
        self.src.variants = [variant(1, 300, "64GB"), variant(2, 480, "512GB", "Black", stock="OUT_OF_STOCK", qty=0),
                             variant(3, 520, "512GB", "White"), variant(4, 640, "1TB")]
        self.src.lookups = []

        def variations(gid):
            self.src.lookups.append(gid)
            if getattr(self.src, "fail", False):
                raise RuntimeError("option lookup failed (500)")
            return self.src.variants
        self.src.variations = variations

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_labels_use_only_the_differing_aspects(self):
        from pricewatch.variations import option_labels

        self.assertEqual(option_labels(self.src.variants)[0], "Storage: 64GB, Color: White")

    def test_listing_is_priced_by_the_matching_option(self):
        rep = run_item(self.item, self.src, self.store, T0, "USD")
        got = next(l for l in rep.kept if l.item_id == "v1|777|0")
        self.assertEqual(got.total, 520)  # not the $300 64GB, not the sold-out $480 Black
        self.assertEqual(got.variant_id, "v1|777|3")
        self.assertIn("[Storage: 512GB, Color: White]", got.title)
        self.assertNotIn("v1|777|0", [c.listing.item_id for c in rep.candidates])  # no fake $300 "deal"
        self.assertEqual((rep.option_lookups, rep.priced_by_option), (1, 1))
        self.assertEqual(self.src.lookups, ["777"])

    def test_lookups_are_reused_until_the_price_moves(self):
        run_item(self.item, self.src, self.store, T0, "USD")
        run_item(self.item, self.src, self.store, T0 + timedelta(hours=1), "USD")
        self.assertEqual(len(self.src.lookups), 1)
        self.src.listings[-1] = dict(GROUP_RAW, price={"value": "290.00", "currency": "USD"})
        run_item(self.item, self.src, self.store, T0 + timedelta(hours=2), "USD")
        self.assertEqual(len(self.src.lookups), 2)
        run_item(self.item, self.src, self.store, T0 + timedelta(hours=9), "USD")
        self.assertEqual(len(self.src.lookups), 3)  # older than 6 hours

    def test_no_matching_option_says_why(self):
        self.src.variants = [variant(1, 300, "64GB"), variant(4, 640, "1TB")]
        rep = run_item(self.item, self.src, self.store, T0, "USD")
        reason = dict((l.item_id, r) for l, r in rep.excluded)["v1|777|0"]
        self.assertTrue(reason.startswith("no option matches your filters (options: Storage: 64GB"))
        run = self.store.runs("deck")[-1]
        self.assertIn("no option matches your filters", run["excluded_reasons"])

    def test_failed_lookup_keeps_scanning(self):
        self.src.fail = True
        rep = run_item(self.item, self.src, self.store, T0, "USD")
        self.assertEqual(len(rep.kept), 30)
        self.assertIn("option lookup failed", dict((l.item_id, r) for l, r in rep.excluded)["v1|777|0"])

    def test_switch_off_keeps_the_old_behavior(self):
        item = build_item({}, {"name": "Deck", "query": "steam deck oled", "require_words": ["oled", "512"],
                               "baseline": "asking", "check_variations": False})
        rep = run_item(item, self.src, self.store, T0, "USD")
        self.assertEqual(self.src.lookups, [])
        self.assertIn("multi-option listing", dict((l.item_id, r) for l, r in rep.excluded)["v1|777|0"])

    def test_stock_check_asks_about_the_chosen_option(self):
        self.src.variants = [variant(3, 250, "512GB", "White")]
        asked = []
        self.src.availability = lambda ids: asked.extend(ids) or {"v1|777|3": {"status": "OUT_OF_STOCK", "qty": 0, "ended": False}}
        rep = run_item(self.item, self.src, self.store, T0, "USD")
        self.assertIn("v1|777|3", asked)
        self.assertNotIn("v1|777|0", [c.listing.item_id for c in rep.candidates])
        self.assertEqual(dict((l.item_id, r) for l, r in rep.excluded)["v1|777|0"], "out of stock")

    def test_lookup_limit_per_scan(self):
        from pricewatch.listing import ListingFilter, normalize
        from pricewatch.variations import resolve

        raws = {f"v1|{i}|0": dict(GROUP_RAW, itemId=f"v1|{i}|0",
                                  itemGroupHref=f"https://x/get_items_by_item_group?item_group_id={i}") for i in range(5)}
        seen = {k: normalize(v) for k, v in raws.items()}
        flt = ListingFilter(["512"], [], "USD")
        n = resolve(seen, raws, flt, self.src, self.store, T0, True, max_lookups=2)
        self.assertEqual(n, 2)
        self.assertEqual(sum(1 for l in seen.values() if l.variant_id), 2)
        self.assertEqual(sum(1 for l in seen.values() if l.group_note and "not looked up yet" in l.group_note), 3)

    def test_client_calls_the_group_endpoint(self):
        class S(FakeSession):
            def get(self, url, headers=None, params=None, timeout=None):
                self.gets.append((url, dict(params)))
                return FakeResp(200, {"items": [variant(3, 520, "512GB")]})

        sess = S(0)
        client = EbayClient(AppConfig(items=[], client_id="a", client_secret="b"), session=sess)
        self.assertEqual(len(client.variations("777")), 1)
        self.assertTrue(sess.gets[0][0].endswith("/buy/browse/v1/item/get_items_by_item_group"))
        self.assertEqual(sess.gets[0][1], {"item_group_id": "777"})


class OptionWordsTest(unittest.TestCase):
    def pick(self, require, exclude, variants, title):
        from pricewatch.listing import ListingFilter, normalize
        from pricewatch.variations import pick

        group = normalize(dict(GROUP_RAW, title=title))
        return pick(group, variants, ListingFilter(require, exclude, "USD"), True)

    def test_model_word_still_matches_the_title(self):
        vs = [variant(1, 420, "825GB"), variant(2, 530, "2TB")]
        best, _ = self.pick(["ps5"], ["2tb"], vs, "Sony PS5 Console 825GB 2TB")
        self.assertEqual((best.total, best.variant_label), (420, "Storage: 825GB"))

    def test_required_color_beats_a_cheaper_color(self):
        vs = [variant(1, 480, "512GB", "Black"), variant(2, 510, "512GB", "White")]
        best, _ = self.pick(["oled", "white"], [], vs, "Steam Deck OLED 512GB Black White")
        self.assertEqual((best.total, best.variant_label), (510, "Color: White"))

    def test_size_in_title_but_no_such_option(self):
        vs = [variant(1, 300, "64GB"), variant(4, 640, "1TB")]  # the 512GB option is gone
        best, note = self.pick(["oled", "512"], [], vs, "Steam Deck OLED 64GB 512GB 1TB")
        self.assertIsNone(best)
        self.assertIn("no option matches", note)

    def test_plain_listing_unchanged(self):
        from pricewatch.listing import ListingFilter, normalize

        flt = ListingFilter(["oled", "512"], ["1tb"], "USD")
        self.assertEqual(flt.reject_reason(normalize(raw(1, 500, title="Steam Deck OLED 512GB not 1TB"))), "title has '1tb'")
        self.assertIsNone(flt.reject_reason(normalize(raw(2, 500, title="Steam Deck OLED 512GB"))))


class DisguisedListingsTest(unittest.TestCase):
    """What you saw on your NAS: cheap options passing as the option you want, and sold-out listings."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "t.db"))
        self.item = build_item({}, {"name": "Deck", "query": "steam deck oled", "require_words": ["oled", "512gb"],
                                    "exclude_words": ["1tb"], "baseline": "asking"})
        self.src = FakeSource()
        self.src.listings = [raw(i, 500 + i * 2) for i in range(40)]
        self.src.stock = {}
        self.src.groups = {}
        self.src.asked = []

        def availability(ids):
            self.src.asked.extend(ids)
            return {i: self.src.stock.get(i, {"status": "IN_STOCK", "qty": 5, "ended": False, "group_id": None})
                    for i in ids if i in self.src.stock or i.startswith("v1|")}
        self.src.availability = availability
        self.src.variations = lambda gid: self.src.groups[gid]

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def ids(self, rep):
        return {l.item_id: l for l in rep.kept}

    def test_option_without_group_marker_is_priced_by_your_option(self):
        # search returns one option of a listing with no group fields: its title names every size
        self.src.listings.append(raw(888, 280, title="Steam Deck OLED 512GB 64GB"))
        self.src.stock["v1|888|0"] = {"status": "IN_STOCK", "qty": 3, "ended": False, "group_id": "888"}
        self.src.groups["888"] = [dict(variant(1, 280, "64GB"), itemId="v1|888|1"),
                                  dict(variant(2, 545, "512GB"), itemId="v1|888|2")]
        rep = run_item(self.item, self.src, self.store, T0, "USD")
        got = self.ids(rep)["v1|888|0"]
        self.assertEqual(got.total, 545)
        self.assertIn("[Storage: 512GB]", got.title)

    def test_option_id_in_search_counts_as_a_group(self):
        r = raw(999, 290, title="Steam Deck OLED 64GB 512GB")
        r["itemId"] = "v1|999|5"  # an option's own id, no group fields
        self.src.listings.append(r)
        self.src.groups["999"] = [dict(variant(5, 290, "64GB"), itemId="v1|999|5"),
                                  dict(variant(6, 530, "512 GB"), itemId="v1|999|6")]
        rep = run_item(self.item, self.src, self.store, T0, "USD")
        got = self.ids(rep)["v1|999|5"]
        self.assertEqual((got.total, got.variant_id), (530, "v1|999|6"))  # "512gb" matches "512 GB"

    def test_group_without_your_option_is_filtered(self):
        self.src.listings.append(raw(777, 270, title="Steam Deck OLED 512GB 64GB"))
        self.src.stock["v1|777|0"] = {"status": "IN_STOCK", "qty": 3, "ended": False, "group_id": "777"}
        self.src.groups["777"] = [dict(variant(1, 270, "64GB"), itemId="v1|777|1"),
                                  dict(variant(4, 600, "1TB"), itemId="v1|777|4")]
        rep = run_item(self.item, self.src, self.store, T0, "USD")
        self.assertNotIn("v1|777|0", self.ids(rep))
        self.assertIn("no option matches", dict((l.item_id, r) for l, r in rep.excluded)["v1|777|0"])
        self.assertFalse(any(c.listing.item_id == "v1|777|0" for c in rep.candidates))

    def test_options_with_no_details_are_not_guessed(self):
        self.src.listings.append(raw(666, 260, title="Steam Deck OLED 512GB 64GB"))
        self.src.stock["v1|666|0"] = {"status": "IN_STOCK", "qty": 3, "ended": False, "group_id": "666"}
        bare = [{"itemId": f"v1|666|{i}", "title": "Steam Deck OLED 512GB 64GB", "price": {"value": p, "currency": "USD"},
                 "shippingOptions": [], "conditionId": "3000"} for i, p in ((1, "260.00"), (2, "540.00"))]
        self.src.groups["666"] = bare
        rep = run_item(self.item, self.src, self.store, T0, "USD")
        self.assertNotIn("v1|666|0", self.ids(rep))

    def test_sold_out_cheap_listing_never_enters_the_stats(self):
        self.src.listings.append(raw(555, 300))
        self.src.stock["v1|555|0"] = {"status": "OUT_OF_STOCK", "qty": 0, "ended": False, "group_id": None}
        rep = run_item(self.item, self.src, self.store, T0, "USD")
        self.assertNotIn("v1|555|0", self.ids(rep))
        self.assertEqual(dict((l.item_id, r) for l, r in rep.excluded)["v1|555|0"], "out of stock")
        self.assertGreater(rep.asking.min, 300)

    def test_ended_listing_is_dropped_even_when_it_is_not_a_deal(self):
        self.src.stock["v1|0|0"] = {"status": "IN_STOCK", "qty": 0, "ended": True, "group_id": None}
        rep = run_item(self.item, self.src, self.store, T0, "USD")
        self.assertNotIn("v1|0|0", self.ids(rep))

    def test_results_are_reused(self):
        run_item(self.item, self.src, self.store, T0, "USD")
        n = len(self.src.asked)
        run_item(self.item, self.src, self.store, T0 + timedelta(minutes=30), "USD")
        self.assertEqual(len(self.src.asked), n)
        run_item(self.item, self.src, self.store, T0 + timedelta(hours=3), "USD")
        self.assertGreater(len(self.src.asked), n)

    def test_failed_check_keeps_the_scan_going(self):
        def boom(ids):
            raise RuntimeError("eBay 500")
        self.src.availability = boom
        rep = run_item(self.item, self.src, self.store, T0, "USD")
        self.assertEqual(len(rep.kept), 40)
        self.assertTrue(any("stock check failed" in w for w in rep.warnings))


class BatchSplitTest(unittest.TestCase):
    def test_one_bad_id_does_not_sink_the_batch(self):
        class ItemsSession(FakeSession):
            def get(self, url, headers=None, params=None, timeout=None):
                ids = params["item_ids"].split(",")
                self.gets.append(ids)
                if "v1|7|0" in ids:  # eBay refuses the parent of a multi-option listing
                    return FakeResp(400, {"errors": [{"errorId": 11006}]})
                return FakeResp(200, {"items": [
                    {"itemId": i, "estimatedAvailabilities": [{"estimatedAvailabilityStatus": "IN_STOCK"}],
                     "primaryItemGroup": {"itemGroupId": "55"} if i == "v1|3|2" else None} for i in ids]})

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "c.yaml")
        with open(path, "w") as fh:
            fh.write("ebay:\n  client_id: id\n  client_secret: secret\nitems:\n  - name: Deck\n    query: steam deck\n")
        sess = ItemsSession(total=0)
        ids = [f"v1|{i}|0" for i in range(20)]
        ids[3] = "v1|3|2"
        got = EbayClient(load_config(path), session=sess).availability(ids)
        self.assertEqual(set(got), set(ids))
        self.assertEqual(got["v1|7|0"], {"missing": True})
        self.assertEqual(got["v1|3|2"]["group_id"], "55")
        self.assertLessEqual(len(sess.gets), 11)  # split in halves, not 20 single calls


class OptionTitlesTest(unittest.TestCase):
    def test_options_told_apart_by_title(self):
        from pricewatch.listing import ListingFilter, normalize
        from pricewatch.variations import pick

        vs = [{"itemId": "v1|5|1", "title": "Steam Deck OLED 64GB", "price": {"value": "300.00", "currency": "USD"}},
              {"itemId": "v1|5|2", "title": "Steam Deck OLED 512GB", "price": {"value": "530.00", "currency": "USD"}}]
        group = normalize(raw(5, 300, title="Steam Deck OLED 64GB 512GB"))
        best, _ = pick(group, vs, ListingFilter(["oled", "512gb"], [], "USD"), True)
        self.assertEqual(best.total, 530)


class SingleLookupFallbackTest(unittest.TestCase):
    """New eBay keys lack the batch lookup permission: eBay answers 403, error 1100."""

    def client(self, sess):
        from pricewatch import ebay

        ebay._BULK_DENIED.clear()
        self.addCleanup(ebay._BULK_DENIED.clear)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "c.yaml")
        with open(path, "w") as fh:
            fh.write("ebay:\n  client_id: id\n  client_secret: secret\nitems:\n  - name: Deck\n    query: steam deck\n")
        return EbayClient(load_config(path), session=sess)

    def session(self):
        class S(FakeSession):
            def get(self, url, headers=None, params=None, timeout=None):
                self.gets.append(url)
                if params and "item_ids" in params:
                    return FakeResp(403, {"errors": [{"errorId": 1100, "message": "Access denied"}]})
                iid = url.rsplit("/", 1)[1].replace("%7C", "|")
                if iid == "v1|7|0":  # parent of a multi-option listing
                    return FakeResp(400, {"errors": [{"errorId": 11006}]})
                stock = "OUT_OF_STOCK" if iid == "v1|2|0" else "IN_STOCK"
                return FakeResp(200, {"itemId": iid, "estimatedAvailabilities": [{"estimatedAvailabilityStatus": stock}]})
        return S(total=0)

    def test_switches_to_one_by_one_and_remembers(self):
        sess = self.session()
        c = self.client(sess)
        got = c.availability([f"v1|{i}|0" for i in range(40)])
        self.assertFalse(c.stock_batch)
        self.assertEqual(len(got), 25)  # capped per call
        self.assertEqual(got["v1|2|0"]["status"], "OUT_OF_STOCK")
        self.assertEqual(got["v1|7|0"], {"missing": True})
        self.assertTrue(sess.gets[3].endswith("/item/v1%7C2%7C0"))  # after the refused batch; id escaped in the path
        sess.gets.clear()
        c2 = EbayClient(c.cfg, session=sess)  # next scan builds a new client
        c2.availability(["v1|1|0"])
        self.assertEqual(len(sess.gets), 1)  # no second try at the batch lookup

    def test_scan_still_drops_sold_out_listings(self):
        sess = self.session()
        c = self.client(sess)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = Store(os.path.join(tmp.name, "t.db"))
        self.addCleanup(store.close)
        class Src(FakeSource):
            stock_batch = property(lambda self: c.stock_batch)
        src = Src()
        src.listings = [raw(i, 500 + i * 3) for i in range(40)]
        src.availability = c.availability
        item = build_item({}, {"name": "Deck", "query": "steam deck oled", "require_words": ["oled"], "baseline": "asking"})
        rep = run_item(item, src, store, T0, "USD")
        self.assertEqual(dict((l.item_id, r) for l, r in rep.excluded).get("v1|2|0"), "out of stock")
        self.assertFalse(any("stock check failed" in w for w in rep.warnings))
        n = len(sess.gets)
        self.assertLessEqual(n, 1 + 25 + 1)  # one refused batch call, then at most 25 single lookups (+ token)


class UnreadableOptionsTest(unittest.TestCase):
    """A listing whose options cannot be read keeps an unexplained price: it must not count."""

    setUp = DisguisedListingsTest.setUp
    tearDown = DisguisedListingsTest.tearDown
    ids = DisguisedListingsTest.ids

    def reason(self, rep, iid):
        return dict((l.item_id, r) for l, r in rep.excluded).get(iid)

    def add(self, iid, info):
        self.src.listings.append(raw(iid, 270, title="Steam Deck OLED 512GB 64GB"))
        self.src.stock[f"v1|{iid}|0"] = info

    def test_failed_lookup_rejects_and_stays_rejected(self):
        self.add(777, {"status": "IN_STOCK", "qty": 3, "ended": False, "group_id": "777"})  # no groups entry: lookup raises
        rep = run_item(self.item, self.src, self.store, T0, "USD")
        self.assertEqual(self.reason(rep, "v1|777|0"), "multi-option listing, option lookup failed")
        self.assertNotIn("v1|777|0", self.ids(rep))
        self.assertFalse(any(c.listing.item_id == "v1|777|0" for c in rep.candidates))
        # next scan reuses the remembered failure (no new call) and still rejects
        rep = run_item(self.item, self.src, self.store, T0 + timedelta(minutes=30), "USD")
        self.assertEqual(self.reason(rep, "v1|777|0"), "multi-option listing, option lookup failed")

    def test_failed_lookup_for_id_without_record_rejects(self):
        self.add(778, {"missing": True})
        rep = run_item(self.item, self.src, self.store, T0, "USD")
        self.assertEqual(self.reason(rep, "v1|778|0"), "multi-option listing, option lookup failed")

    def test_no_options_for_id_without_record_rejects(self):
        self.add(779, {"missing": True})
        self.src.groups["779"] = []
        rep = run_item(self.item, self.src, self.store, T0, "USD")
        self.assertEqual(self.reason(rep, "v1|779|0"), "multi-option listing, option lookup failed")
        self.assertNotIn("v1|779|0", self.ids(rep))

    def test_one_option_for_id_without_record_rejects(self):
        self.add(780, {"missing": True})
        self.src.groups["780"] = [dict(variant(2, 545, "512GB"), itemId="v1|780|2")]
        rep = run_item(self.item, self.src, self.store, T0, "USD")
        self.assertEqual(self.reason(rep, "v1|780|0"), "multi-option listing, option lookup failed")
        self.assertNotIn("v1|780|0", self.ids(rep))

    def test_plain_listing_is_still_kept(self):
        self.add(781, {"status": "IN_STOCK", "qty": 3, "ended": False, "group_id": "781"})
        self.src.groups["781"] = [dict(variant(0, 270, "512GB"), itemId="v1|781|0")]  # its only option is itself
        rep = run_item(self.item, self.src, self.store, T0, "USD")
        self.assertIn("v1|781|0", self.ids(rep))
        self.assertIsNone(self.reason(rep, "v1|781|0"))


def ram_option(gid, vid, price, cap, shared=()):
    aspects = [{"name": "Brand", "value": "ADATA"}, {"name": "Gesamtkapazität", "value": cap},
               {"name": "Busgeschwindigkeit", "value": "DDR5-4800"}] + list(shared)
    return {"itemId": f"v1|{gid}|{vid}", "title": "ADATA 8GB 16GB 32GB DDR5 SO-DIMM LOT",
            "price": {"value": f"{price:.2f}", "currency": "USD"}, "localizedAspects": aspects,
            "estimatedAvailabilities": [{"estimatedAvailabilityStatus": "IN_STOCK"}]}


class SharedDetailsTest(unittest.TestCase):
    """From a live scan: '32GB ddr5' alerted on 8GB options because a detail every option shares
    ("Kapazität: 8GB 16GB 32GB") named 32GB."""

    def setUp(self):
        from pricewatch.listing import ListingFilter, normalize

        self.flt = ListingFilter(["32gb", "ddr5"], [], "USD")
        self.group = normalize(raw(820368382120, 144.11, title="ADATA 8GB 16GB 32GB DDR5 RAM 4800MHz SO-DIMM for Laptop LOT"))
        self.shared = [{"name": "Kapazität", "value": "8GB 16GB 32GB"}, {"name": "Typ", "value": "DDR5"}]

    def pick(self, options, flt=None):
        from pricewatch.variations import pick

        return pick(self.group, options, flt or self.flt, True)

    def test_shared_detail_listing_every_size_does_not_pass_the_8gb_option(self):
        best, _ = self.pick([ram_option(1, 1, 144.11, "8GB=1×8GB", self.shared),
                             ram_option(1, 2, 250, "16GB=1×16GB", self.shared),
                             ram_option(1, 3, 420, "32GB=2×16GB", self.shared)])
        self.assertEqual((best.total, best.variant_label), (420, "Gesamtkapazität: 32GB=2×16GB"))

    def test_no_32gb_option_means_no_match(self):
        best, note = self.pick([ram_option(1, 1, 144.11, "8GB=1×8GB", self.shared),
                                ram_option(1, 2, 250, "16GB=1×16GB", self.shared)])
        self.assertIsNone(best)
        self.assertIn("no option matches", note)

    def test_kit_labels_from_the_log(self):
        def kit(vid, price, cap):
            return {"itemId": f"v1|176454774187|{vid}", "title": "Patriot Viper Venom DDR5",
                    "price": {"value": f"{price:.2f}", "currency": "USD"},
                    "localizedAspects": [{"name": "Capacity", "value": cap}, {"name": "Total Capacity", "value": "16GB 32GB 64GB"}]}
        best, _ = self.pick([kit(1, 231.99, "16GB (2 x 8GB) 5600MT/s CL40 - Dual Kit"),
                             kit(2, 389.99, "32GB (2 x 16GB) 6000MT/s CL30 - Dual Kit"),
                             kit(3, 700, "64GB (2 x 32GB) 6000MT/s CL30 - Dual Kit")])
        self.assertEqual(best.total, 389.99)

    def test_spaced_size_and_whole_numbers(self):
        from pricewatch.listing import _has_word

        self.assertTrue(_has_word("capacity per module: 32 gb ddr5", "32gb"))
        self.assertFalse(_has_word("capacity: 132gb", "32gb"))
        self.assertFalse(_has_word("8gb=1×8gb", "32gb"))
        self.assertTrue(_has_word("storage: 512gb", "512"))
        self.assertFalse(_has_word("speed: 5120", "512"))

    def test_shared_size_still_passes_when_options_differ_by_speed(self):
        opts = [ram_option(1, 1, 300, "32GB=2×16GB"), ram_option(1, 2, 340, "32GB=2×16GB")]
        opts[1]["localizedAspects"][2]["value"] = "DDR5-5600"
        best, _ = self.pick(opts)
        self.assertEqual(best.total, 300)  # every option is 32GB: the shared detail counts

    def test_terabyte_word_against_gigabyte_options(self):
        from pricewatch.listing import ListingFilter

        flt = ListingFilter(["oled"], ["1tb"], "USD")
        self.group = self.group.__class__(**{**self.group.__dict__, "title": "Steam Deck OLED 512GB 1TB"})
        opts = [dict(variant(2, 520, "512GB"), itemId="v1|9|2"), dict(variant(1, 300, "64GB"), itemId="v1|9|1")]
        best, _ = self.pick(opts, flt)
        self.assertEqual(best.total, 300)  # "1tb" in the title does not sink the GB options


class DuplicateOptionTest(unittest.TestCase):
    def test_same_option_twice_counts_once(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = Store(os.path.join(tmp.name, "t.db"))
        self.addCleanup(store.close)
        src = FakeSource()
        opts = [dict(variant(1, 300, "64GB"), itemId="v1|777|1"), dict(variant(3, 520, "512GB"), itemId="v1|777|3")]
        group = dict(GROUP_RAW, title="Steam Deck OLED 512GB 64GB")
        option = raw(777, 300, title="Steam Deck OLED 512GB 64GB")
        option["itemId"] = "v1|777|1"  # the same listing again, as one of its options
        src.listings = [raw(i, 600 + i) for i in range(30)] + [group, option]
        src.variations = lambda gid: opts
        src.availability = lambda ids: {i: {"status": "IN_STOCK", "qty": 3, "ended": False, "group_id": None} for i in ids}
        item = build_item({}, {"name": "Deck", "query": "steam deck oled", "require_words": ["oled", "512gb"], "baseline": "asking"})
        rep = run_item(item, src, store, T0, "USD")
        chosen = [l for l in rep.kept if l.variant_id == "v1|777|3"]
        self.assertEqual(len(chosen), 1)
        self.assertIn("same option as another listing in these results", [r for _, r in rep.excluded])


class QuietServerTest(unittest.TestCase):
    def test_disconnects_are_not_printed(self):
        import contextlib
        import io as _io

        from pricewatch.web import QuietServer

        srv = QuietServer.__new__(QuietServer)
        err = _io.StringIO()
        with contextlib.redirect_stderr(err):
            try:
                raise ConnectionResetError(104, "Connection reset by peer")
            except ConnectionResetError:
                srv.handle_error(None, ("192.168.1.2", 5000))
        self.assertEqual(err.getvalue(), "")
        out = _io.StringIO()
        with contextlib.redirect_stderr(out):
            try:
                raise ValueError("real bug")
            except ValueError:
                srv.handle_error(None, ("192.168.1.2", 5000))
        self.assertIn("real bug", out.getvalue())
