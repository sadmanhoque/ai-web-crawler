#!/usr/bin/env python3
"""Standalone tests for POST /hits metering (crawler/app.py) and its effect
on tiering: clicks and citations are accesses (they promote), impressions
are not. FastAPI TestClient, no lifespan (no worker threads), SQLite:

    python3 tests/test_hits.py
"""
import os
import sys
import tempfile
from datetime import timedelta

_DB = tempfile.mktemp(suffix=".db")
if os.path.exists(_DB):
    os.remove(_DB)
os.environ["DATABASE_URL"] = f"sqlite:///{_DB}"
os.environ["ADMIN_TOKEN"] = "t0ken"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient

from crawler import app as crawler_app
from crawler import tierbot
from crawler.db import Base, PageStat, Partner, SessionLocal, Site, engine, utcnow
from shared.messages import Section

Base.metadata.create_all(engine)
client = TestClient(crawler_app.app)          # not a context manager: lifespan not run
AUTH = {"Authorization": "Bearer t0ken"}


def check(name, cond, extra=None):
    assert cond, f"FAIL: {name} {'' if cond else extra}"
    print(f"ok  {name}")


def row(url) -> PageStat:
    with SessionLocal() as s:
        ps = s.get(PageStat, url)
        assert ps is not None, f"no page_stats row for {url}"
        return ps


def has_row(url) -> bool:
    with SessionLocal() as s:
        return s.get(PageStat, url) is not None


now = utcnow()
db = SessionLocal()
site = Site(domain="p.test", start_url="https://p.test/", interval_hours=24)
db.add(site)
db.flush()
db.add(Partner(domain="p.test", profile="docs", site_id=site.id, feed_type="crawl"))
db.add(PageStat(url="https://p.test/cold", site_id=site.id, tier="cold", title="Cold page",
                keywords="cold", last_tier_change=now - timedelta(days=5)))
db.add(PageStat(url="https://p.test/warm", site_id=site.id, tier="warm", title="Warm page",
                keywords="warm", last_tier_change=now - timedelta(days=5)))
db.commit()
db.close()

check("auth required", client.post("/hits", json=[]).status_code == 401)

r = client.post("/hits", headers=AUTH, json=[
    {"url": "https://p.test/cold", "count": 0, "impressions": 3},
    {"url": "https://p.test/warm", "count": 0, "citations": 1},
])
check("batch accepted", r.status_code == 200 and r.json() == {"ok": 2, "applied": 2}, r.text)
c, w = row("https://p.test/cold"), row("https://p.test/warm")
check("impressions metered but NOT an access", c.impressions == 3 and c.last_accessed_at is None, c)
check("a citation IS an access", w.citations == 1 and w.last_accessed_at is not None, w)

client.post("/hits", headers=AUTH, json=[{"url": "https://p.test/cold"}])   # default count=1
client.post("/hits", headers=AUTH, json=[{"url": "https://p.test/cold", "count": 2}])
c = row("https://p.test/cold")
check("clicks increment atomically and stamp last_accessed_at",
      c.hits == 3 and c.last_accessed_at is not None, (c.hits, c.last_accessed_at))

r = client.post("/hits", headers=AUTH, json=[
    {"url": "https://www.p.test/new-page", "count": 1},       # host -> site, www-insensitive
    {"url": "https://unknown.test/x", "count": 1},            # no site -> ignored
])
check("unknown url on a known site creates a row; unknown site ignored",
      r.json()["applied"] == 1 and has_row("https://www.p.test/new-page")
      and not has_row("https://unknown.test/x"), r.json())

# the tier bot acts on those accesses: impressions alone don't promote
tierbot._fetch = lambda url: ("T", "", [Section(heading="h", heading_tag="h1", text="body text")])
tierbot.publish = lambda r, m: None
stats = tierbot.evaluate_pass(None)
check("clicked cold page and cited warm page promoted to hot",
      row("https://p.test/cold").tier == "hot" and row("https://p.test/warm").tier == "hot", stats)

os.remove(_DB)
print("\nhits tests passed")
