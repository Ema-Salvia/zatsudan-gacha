from pathlib import Path
from tempfile import TemporaryDirectory
import datetime as dt
import io
import json
import sqlite3
import unittest
from unittest.mock import Mock
import export_news as n


def t(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


class TestExport(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name) / "data"
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        CREATE TABLE news_sources(id INTEGER PRIMARY KEY);
        CREATE TABLE news_articles(id INTEGER PRIMARY KEY AUTOINCREMENT,
          url TEXT NOT NULL UNIQUE, title TEXT NOT NULL, description TEXT,
          source TEXT NOT NULL, category TEXT NOT NULL, topic_type TEXT NOT NULL,
          conversation_topic TEXT, published_at TEXT, collected_at TEXT NOT NULL,
          source_id INTEGER REFERENCES news_sources(id));
        CREATE INDEX idx_news_published ON news_articles(published_at);
        CREATE TABLE collection_runs(id INTEGER PRIMARY KEY, started_at TEXT NOT NULL,
          completed_at TEXT, success_count INTEGER, failure_count INTEGER,saved_count INTEGER);
        CREATE TABLE rss_collection_cycles(cycle_at INTEGER PRIMARY KEY,run_id INTEGER UNIQUE,planned INTEGER);
        """)
        self.slot = t("2026-12-06T18:00:00Z")
        self.now = self.slot+dt.timedelta(minutes=12)
        self.add_run(1, self.slot, 59, 1)
        self.cutoff = self.slot+dt.timedelta(seconds=30)
        self.boundary = n.midnight(self.cutoff.astimezone(n.JST).date()).astimezone(n.UTC)
        for i in range(510):
            self.insert(self.boundary-dt.timedelta(milliseconds=i+1), self.cutoff)
        self.insert(self.boundary, self.cutoff, None)
        self.insert(self.boundary, self.cutoff, "概要 & < >")
        self.insert(self.boundary, self.cutoff+dt.timedelta(seconds=1), "not reached")
        self.insert(None, self.cutoff, "日時代替")
        self.insert(self.boundary+n.DAY, self.cutoff, "future publication")

    def q(self, sql, params):
        self.assertIn(sql, n.SQL_ONLY)
        return [dict(r) for r in self.db.execute(sql, params)]

    def insert(self, pub, collected, desc="長い原文、改行も維持。\n詳細" * 150):
        i = self.db.execute("SELECT COUNT(*) FROM news_articles").fetchone()[0]+1
        row = (i,f"https://example.test/{i}","架空見出し",desc,"架空媒体","沖縄ニュース","test",
               None,n.utciso(pub) if pub else None,n.utciso(collected),None)
        self.db.execute("INSERT INTO news_articles VALUES(?,?,?,?,?,?,?,?,?,?,?)",row)

    def add_run(self, i, slot, ok, fail, completed=True):
        end = n.utciso(slot+dt.timedelta(seconds=30)) if completed else None
        self.db.execute("INSERT INTO collection_runs VALUES(?,?,?,?,?,?)",
                        (i,n.utciso(slot),end,ok,fail,10))
        self.db.execute("INSERT INTO rss_collection_cycles VALUES(?,?,?)",
                        (int(slot.timestamp()*1000),i,60))

    def get(self, nm):
        return json.loads((self.out / nm).read_bytes())

    def test_boundaries_full_fields_integrity_and_idempotence(self):
        w, exp, m = n.plan(self.q,self.out,self.slot,self.now)
        self.assertFalse(self.out.exists())
        n.apply(self.out,w,exp)
        self.assertEqual(self.get("yesterday.json")["count"], 510)
        today=self.get("today.json")
        self.assertEqual(today["count"], 3)
        self.assertIn(514,today["date_fallback_article_ids"])
        self.assertEqual(set(today["articles"][0]),set(n.FIELDS))
        self.assertTrue(any(x["description"] is None for x in today["articles"]))
        self.assertGreater(len(self.get("yesterday.json")["articles"][0]["description"]),180)
        self.assertEqual(self.get("latest.json")["count"],513)
        self.assertTrue(m["collection"]["partial"])
        self.assertEqual(n.read_previous(self.out)["snapshot_max_id"],515)
        self.assertEqual(n.plan(self.q,self.out,self.slot,self.now),({},set(),None))

    def test_late_and_failed_runs_do_not_break_previous(self):
        w, exp, m=n.plan(self.q,self.out,self.slot,self.now)
        n.apply(self.out,w,exp)
        before={f.relative_to(self.out).as_posix():f.read_bytes() for f in self.out.rglob("*.json")}
        later=self.slot+dt.timedelta(hours=3)
        self.add_run(2,later,0,60)
        with self.assertRaises(n.ExportError):
            n.plan(self.q,self.out,later,later+dt.timedelta(minutes=12))
        self.assertEqual(before,{f.relative_to(self.out).as_posix():f.read_bytes() for f in self.out.rglob("*.json")})
        self.db.execute("UPDATE collection_runs SET success_count=60,failure_count=0 WHERE id=2")
        late=self.boundary-n.DAY*12
        self.insert(late,later+dt.timedelta(seconds=12),"遅着")
        w, exp, m=n.plan(self.q,self.out,later,later+dt.timedelta(minutes=12))
        oldfile=f"daily/{late.astimezone(n.JST).date()}.json"
        self.assertIn(oldfile,w)
        self.assertEqual(json.loads(w[oldfile])["articles"][0]["description"],"遅着")

    def test_count_mismatch_and_not_complete(self):
        def bad(sql, params):
            return [{"n":-1}] if sql==n.COUNT else self.q(sql, params)
        with self.assertRaisesRegex(n.ExportError,"count"):
            n.plan(bad,self.out,self.slot,self.now)
        self.assertFalse(self.out.exists())
        self.db.execute("UPDATE collection_runs SET completed_at=NULL")
        with self.assertRaisesRegex(n.ExportError,"not complete"):
            n.plan(self.q,self.out,self.slot,self.now)

    def test_keeps_previous_on_raise_and_can_expire_own_files(self):
        w,exp,m=n.plan(self.q,self.out,self.slot,self.now)
        n.apply(self.out,w,exp)
        path=self.out/"manifest.json"
        before=path.read_bytes()
        later=self.slot+dt.timedelta(days=4)
        self.add_run(3,later,60,0)
        with self.assertRaises(n.ExportError):
            n.plan(self.q,self.out,later,later+dt.timedelta(minutes=12),retention=3,max_file=10)
        self.assertEqual(path.read_bytes(),before)
        w,exp,m=n.plan(self.q,self.out,later,later+dt.timedelta(minutes=12),retention=3)
        self.assertTrue(exp and all(n.DATEFILE.fullmatch(x) for x in exp))
        n.apply(self.out,w,exp)
        self.assertTrue(all(not (self.out/f).exists() for f in exp))

    def test_http_client_contract_and_budget(self):
        d=n.D1("a"*32,"b"*8+"-"+"b"*4+"-"+"b"*4+"-"+"b"*4+"-"+"b"*12,"dummy",20)
        def send(req, timeout):
            body=json.loads(req.data)
            self.assertEqual(req.get_method(),"POST")
            self.assertEqual(body["sql"],n.HIGH)
            self.assertEqual(body["params"],[n.utciso(self.cutoff)])
            return io.BytesIO(n.encode({"success":True,"result":[{"success":True,"results":[{"high":5}],
                                "meta":{"rows_written":0,"rows_read":12}}]}))
        d.opener=Mock();d.opener.open.side_effect=send
        with self.assertRaisesRegex(n.ExportError,"SELECT"):
            d("DELETE FROM news_articles")
        self.assertEqual(d(n.HIGH,(n.utciso(self.cutoff),)),[{"high":5}])
        with self.assertRaisesRegex(n.ExportError,"budget"):
            d(n.HIGH,(n.utciso(self.cutoff),))
        self.assertEqual(d.rows,24)


if __name__=="__main__":
    unittest.main()
