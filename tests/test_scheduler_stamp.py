#!/usr/bin/env python3
"""Standalone tests for the crawl-time keyword-row stamp
(crawler/scheduler.py, _stamp_row) — every crawled page keeps one
page_stats row (title/description/keywords/content hash), the same rule
the feed watcher applies to feed items. Metering and tier must survive
re-stamps. SQLite, no network:

    python3 tests/test_scheduler_stamp.py
"""
import os
import sys
import tempfile
from datetime import timedelta

_DB = tempfile.mktemp(suffix=".db")
if os.path.exists(_DB):
    os.remove(_DB)
os.environ["DATABASE_URL"] = f"sqlite:///{_DB}"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from crawler import scheduler
from crawler.db import Base, PageStat, SessionLocal, Site, engine, utcnow
from shared.messages import Section

Base.metadata.create_all(engine)


def check(name, cond, extra=None):
    assert cond, f"FAIL: {name} {'' if cond else extra}"
    print(f"ok  {name}")


db = SessionLocal()
site = Site(domain="c.test", start_url="https://c.test/", interval_hours=24)
db.add(site)
db.commit()
site_id = site.id
db.close()

URL = "https://c.test/rds/what-is.html"
SECTIONS = [Section(heading="Amazon RDS", heading_tag="h1",
                    text="Amazon RDS lets you run relational databases in the cloud."),
            Section(heading="Pricing", heading_tag="h2",
                    text="You pay only for what you use.")]
BODY = "\n".join(s.text for s in SECTIONS)
META = ("Amazon RDS is a managed relational database service that lets you run "
        "and scale relational databases in the cloud.")

# ── fresh page gets a full keyword row ───────────────────────────────────────
scheduler._stamp_row(URL, site_id, body=BODY, title="Amazon RDS - What Is Amazon RDS?",
                     sections=SECTIONS, meta_description=META)
with SessionLocal() as s:
    ps = s.get(PageStat, URL)
check("row created", ps is not None)
check("title stored", ps.title == "Amazon RDS - What Is Amazon RDS?", ps.title)
check("description from the meta tag", "managed relational database service" in ps.description,
      ps.description)
check("keywords built from the page", "rds" in ps.keywords and "databases" in ps.keywords, ps.keywords)
check("content hash of the body",
      ps.content_hash and ps.last_indexed_at is not None)
check("metering starts at zero", ps.hits == 0 and ps.impressions == 0 and ps.citations == 0)

# ── re-stamp (next crawl, same content) keeps metering + tier ────────────────
now = utcnow()
db = SessionLocal()
db.merge(PageStat(url=URL, site_id=site_id, hits=7, impressions=3, citations=1,
                  tier="cold", last_tier_change=now - timedelta(days=2),
                  summary="old summary"))
db.commit()
db.close()
scheduler._stamp_row(URL, site_id, body=BODY, title="Amazon RDS - What Is Amazon RDS?",
                     sections=SECTIONS, meta_description=META)
with SessionLocal() as s:
    ps = s.get(PageStat, URL)
check("metering untouched by the stamp", ps.hits == 7 and ps.impressions == 3 and ps.citations == 1,
      (ps.hits, ps.impressions, ps.citations))
check("tier untouched by the stamp", ps.tier == "cold", ps.tier)
check("stale summary NOT clobbered when none passed", ps.summary == "old summary", ps.summary)

# ── summary is written when passed ───────────────────────────────────────────
scheduler._stamp_row(URL, site_id, body=BODY, title="Amazon RDS - What Is Amazon RDS?",
                     sections=SECTIONS, meta_description=None, summary="new summary")
with SessionLocal() as s:
    ps = s.get(PageStat, URL)
check("summary stored when provided", ps.summary == "new summary", ps.summary)

# ── changed content re-hashes ────────────────────────────────────────────────
import hashlib
BODY2 = BODY + " New section text."
scheduler._stamp_row(URL, site_id, body=BODY2, title="Amazon RDS", sections=SECTIONS,
                     meta_description=None)
with SessionLocal() as s:
    ps = s.get(PageStat, URL)
check("hash is the body's sha256",
      ps.content_hash == hashlib.sha256(BODY2.encode()).hexdigest(), ps.content_hash)

# ── http/https variants stamp the same row (canonical URL) ──────────────────
n_before = 0
with SessionLocal() as s:
    n_before = s.query(PageStat).count()
scheduler._stamp_row("http://c.test/rds/what-is.html", site_id, body=BODY, title="Amazon RDS",
                     sections=SECTIONS, meta_description=None)
with SessionLocal() as s:
    n_after = s.query(PageStat).count()
    variants = s.query(PageStat).filter(PageStat.url != URL).count()
check("variant url reuses the canonical row", n_after == n_before and variants == 0,
      (n_before, n_after))

os.remove(_DB)
print("\nscheduler stamp tests passed")
