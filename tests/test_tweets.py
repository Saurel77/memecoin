"""Tweet rattaché aux coins (bot/tweets.py, 2026.12.23-2) : lien, lecture FxTwitter, répétition sans fuite du futur,
tolérance aux pannes, branchement dans le moteur (mode fantôme)."""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from bot import tweets as TW  # noqa: E402

STATUS = {"code": 200, "status": {
    "id": "2135790038503862677", "text": "Michael D. Higgins and his dog Misneach $MISNEACH https://www.example.org",
    "raw_text": {"text": "...", "facets": [{"type": "url", "replacement": "https://github.com/a/b"}]},
    "author": {"screen_name": "Rainmaker1973", "followers": 4472615, "following": 185, "statuses": 514566,
               "name": "Massimo", "description": "Engineer.", "joined": "Wed Aug 11 07:13:13 +0000 2010",
               "website": {"display_url": "paypal.me/x"}, "verification": {"verified": True, "type": "individual"}},
    "replies": 5, "reposts": 5, "likes": 37, "bookmarks": 4, "quotes": 1, "views": 6467,
    "created_at": "Wed Dec 23 17:30:00 +0000 2026", "created_timestamp": 1798047000, "possibly_sensitive": False,
    "community_note": None, "lang": "en", "replying_to": None,
    "media": {"all": [{"type": "video"}], "videos": [{"type": "video"}]}}}


class LinkTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(TW.parse_link("https://x.com/Foo_1/status/2135790038503862677?s=20"),
                         {"type": "tweet", "id": "2135790038503862677", "pseudo": "foo_1"})
        self.assertEqual(TW.parse_link("twitter.com/i/web/status/2135790038503862677")["pseudo"], "")
        self.assertEqual(TW.parse_link("https://x.com/i/communities/1890000000000000000"),
                         {"type": "communaute", "id": "1890000000000000000"})
        self.assertEqual(TW.parse_link("https://x.com/TheOddWire"), {"type": "profil", "pseudo": "theoddwire"})
        self.assertEqual(TW.parse_link("https://x.com/search?q=abc")["type"], "autre")
        self.assertIsNone(TW.parse_link("https://t.me/abc"))
        self.assertIsNone(TW.parse_link(""))

    def test_snowflake_time(self):
        self.assertAlmostEqual(TW.tweet_time("2135790038503862677"), 1798047000, delta=1)
        self.assertIsNone(TW.tweet_time("20"))
        self.assertIsNone(TW.tweet_time("abc"))


class ParseTest(unittest.TestCase):
    def test_status_and_features(self):
        d = TW.parse_status(STATUS)
        self.assertEqual(d["likes"], 37)
        self.assertEqual(d["media"], "video")
        self.assertIn("https://github.com/a/b", d["liens"])
        self.assertEqual(d["auteur"]["abonnes"], 4472615)
        self.assertGreater(d["auteur"]["compte_jours"], 5000)
        info = TW.parse_link("https://x.com/Rainmaker1973/status/2135790038503862677")
        coin = {"nom": "Misneach", "symbole": "MISNEACH", "mint": "Mint1", "cree": 1798047000 + 120}
        f = TW.tweet_features(info, {"t": coin["cree"] + 10, "data": d}, coin)
        self.assertEqual(f["tw_age_min"], 2.0)
        self.assertEqual(f["tw_lu_age"], 10)
        self.assertTrue(f["tw_nom_dans_texte"])
        self.assertTrue(f["tw_ticker_dans_texte"])
        self.assertTrue(f["tw_github"])
        self.assertTrue(f["tw_auteur_certifie"])
        self.assertGreater(f["tw_engagement_min"], 0)
        self.assertFalse(f["tw_mint_dans_texte"])
        for v in f.values():                       # JSON simple (outcomes.jsonl)
            json.dumps(v)

    def test_not_read_still_has_tweet_age(self):
        info = TW.parse_link("https://x.com/a/status/2135790038503862677")
        f = TW.tweet_features(info, None, {"cree": 1798047000 + 60})
        self.assertEqual(f, {"tw_type": "tweet", "tw_age_min": 1.0, "tw_lu": False})

    def test_bad_payload(self):
        self.assertIsNone(TW.parse_status({"code": 404, "message": "NOT_FOUND"}))
        self.assertIsNone(TW.parse_status(None))


class IndexTest(unittest.TestCase):
    def test_no_future_leak(self):
        idx = TW.TweetIndex()
        info = {"type": "tweet", "id": "111", "pseudo": "bob"}
        idx.add("A", 1000.0, info, "Dog", "DOG")
        idx.add("B", 1100.0, info, "Dog", "DOG")
        idx.add("C", 5000.0, info, "Dog", "DOG")            # créé après : invisible pour B
        idx.add_fate("A", 1000 + 1900, {"verdict": "mort"})  # issue connue 1900 s après A
        f = idx.features("B", 1100.0, 1121.0, info, "Dog", "DOG")
        self.assertEqual(f["tw_rang"], 2)
        self.assertEqual(f["tw_premier_ecart_min"], round(100 / 60, 1))
        self.assertEqual(f["tw_prec_connus"], 0)             # issue de A pas encore connue à la décision de B
        self.assertEqual(f["tw_auteur_coins_7j"], 1)
        self.assertEqual(f["nom_relances_24h"], 1)
        f = idx.features("C", 5000.0, 5021.0, info, "Dog", "DOG")
        self.assertEqual(f["tw_rang"], 3)
        self.assertEqual(f["tw_prec_morts"], 1)

    def test_build_index_from_files(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            rows = [{"date": "2026-12-20 10:00:30", "mint": "A", "age": 30, "name": "Cat", "symbol": "CAT",
                     "x_link": "https://x.com/bob/status/2135790038503862677"},
                    {"date": "2026-12-20 10:05:30", "mint": "B", "age": 30, "name": "Cat", "symbol": "CAT",
                     "details": {"Lien X": "https://x.com/bob/status/2135790038503862677"}}]
            (p / "decisions.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            (p / "outcomes.jsonl").write_text(json.dumps({"date": "2026-12-20 10:00:30", "mint": "A",
                                                          "verdict": "mort", "horizon_min": 30}) + "\n",
                                              encoding="utf-8")
            idx = TW.build_index(p)
            created_b = TW._ts("2026-12-20 10:05:00")
            f = idx.features("B", created_b, created_b + 21, TW.parse_link(rows[1]["details"]["Lien X"]), "Cat", "CAT")
            self.assertEqual(f["tw_rang"], 2)
            self.assertEqual(f["tw_prec_connus"], 0)
            f = idx.features("Z", created_b + 3600, created_b + 3621, TW.parse_link(rows[0]["x_link"]))
            self.assertEqual(f["tw_rang"], 3)
            self.assertEqual(f["tw_prec_morts"], 1)


class WatchTest(unittest.TestCase):
    def _wait(self, w):
        for _ in range(100):
            if not w.inflight:
                return
            time.sleep(0.01)

    def test_reads_twice_and_measures_growth(self):
        calls = []

        def fetch(path):
            calls.append(path)
            js = json.loads(json.dumps(STATUS))
            js["status"]["likes"] = 37 + 10 * (len(calls) - 1)
            return 200, js
        w = TW.TweetWatch(fetch=fetch)
        created = time.time() - 5
        w.note("M", "https://x.com/r/status/2135790038503862677", "Misneach", "MISNEACH", created)
        self._wait(w)
        self.assertEqual(calls, ["/2/status/2135790038503862677"])
        f = w.features("M")
        self.assertTrue(f["tw_lu"])
        self.assertEqual(f["tw_likes"], 37)
        w.tick("M", 10)                                     # trop tôt : pas de 2e lecture
        self.assertEqual(len(calls), 1)
        w.readings["2135790038503862677"]["t"] -= 30         # la 1re lecture date de 30 s
        w.first["2135790038503862677"] = w.readings["2135790038503862677"]
        w.tick("M", 40)
        self._wait(w)
        self.assertEqual(len(calls), 2)
        f = w.features("M")
        self.assertEqual(f["tw_likes"], 47)
        self.assertAlmostEqual(f["tw_likes_gain_min"], 20, delta=1)
        b = w.block("M")
        self.assertEqual(b["donnees"]["likes"], 47)
        self.assertEqual(b["premiere"]["likes"], 37)
        json.dumps(b)
        w.tick("M", 60)                                     # une seule 2e lecture
        self.assertEqual(len(calls), 2)

    def test_same_tweet_shared_and_failures_pause(self):
        calls = []

        def fetch(path):
            calls.append(path)
            raise OSError("réseau coupé")
        w = TW.TweetWatch(fetch=fetch)
        for i in range(3):
            w.note(f"M{i}", f"https://x.com/r/status/21357900385038626{70 + i}")
            self._wait(w)
        self.assertEqual(len(calls), 3)
        self.assertGreater(w.status()["en_pause"], 0)        # 3 échecs de suite : pause
        w.note("M9", "https://x.com/r/status/2135790038503862699")
        self._wait(w)
        self.assertEqual(len(calls), 3)                      # en pause : pas d'appel
        self.assertEqual(w.features("M9")["tw_lu"], False)   # le coin a quand même ses variables de lien

    def test_not_found_is_not_reread(self):
        calls = []

        def fetch(path):
            calls.append(path)
            return 404, {"code": 404}
        w = TW.TweetWatch(fetch=fetch)
        w.note("A", "https://x.com/r/status/2135790038503862677")
        self._wait(w)
        w.coins["A"]["relu"] = False
        w.readings["2135790038503862677"]["t"] -= 60
        w.tick("A", 40)
        self._wait(w)
        self.assertEqual(len(calls), 1)
        self.assertTrue(w.block("A")["introuvable"])

    def test_disabled(self):
        w = TW.TweetWatch(fetch=lambda p: (200, STATUS), enabled=lambda: False)
        w.note("A", "https://x.com/r/status/2135790038503862677")
        self.assertEqual(w.features("A"), {})


class EngineWiringTest(unittest.TestCase):
    def test_features_and_block_never_raise(self):
        from bot.engine import Engine

        class Boom:
            def features(self, *a):
                raise RuntimeError("x")

            def block(self, *a):
                raise RuntimeError("x")
        e = Engine.__new__(Engine)
        e.tweets = Boom()

        class T:
            mint, symbol = "M", "S"
        self.assertIsNone(e._tweet_block(T()))


if __name__ == "__main__":
    unittest.main()
