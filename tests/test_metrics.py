#!/usr/bin/env python3
"""Standalone tests for tiering metrics: the tier_events audit log,
record_event, and tierctl metrics/transitions/status. No redis, no network
(fetch + publish stubbed):

    python3 tests/test_metrics.py
"""
import argparse
import contextlib
import io
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

_DB = tempfile.mktemp(suffix=".db")
if os.path.exists(_DB):
    os.remove(_DB)
os.environ["DATABASE_URL"] = f"sqlite:///{_DB}"
ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "cli"))

from shared.messages import Section
from shared.tiers import Tier
from crawler import tierbot
from crawler.db import (Base, PageStat, Partner, SessionLocal, Site, TierEvent, engine,
                        record_event)

Base.metadata.create_all(engine)
NOW = datetime.now(timezone.utc)
OLD = NOW - timedelta(days=30)

LEDE = Section(heading="Intro", heading_tag="h1", text="lede text " * 20)


def check(name, cond, extra=None):
    assert cond, f"FAIL: {name} {'' if cond else extra}"
    print(f"ok  {name}")


def run(fn, **kw):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        fn(argparse.Namespace(**kw))
    return buf.getvalue()


def main():
    tierbot._fetch = lambda url: ("Fake Title", "", [LEDE])
    tierbot.publish = lambda r, m: None

    # --- seed: two partners, a spread across the tiers ---------------------
    db = SessionLocal()
    sa = Site(domain="a.test", start_url="https://a.test/", interval_hours=24)
    sb = Site(domain="b.test", start_url="https://b.test/", interval_hours=24)
    db.add_all([sa, sb])
    db.flush()
    db.add(Partner(domain="a.test", profile="docs", site_id=sa.id, feed_type="crawl"))
    db.add(Partner(domain="b.test", profile="news", site_id=sb.id, feed_type="rss"))
    db.add_all([
        # a.test: 2 hot, 1 warm, 1 cold (+1 legacy t3 code = cold)
        PageStat(url="https://a.test/hot1", site_id=sa.id, tier="hot", last_tier_change=OLD,
                 keywords="k"),
        PageStat(url="https://a.test/hot2", site_id=sa.id, tier="hot"),
        PageStat(url="https://a.test/warm", site_id=sa.id, tier="warm"),
        PageStat(url="https://a.test/cold", site_id=sa.id, tier="cold",
                 last_tier_change=NOW - timedelta(days=20), keywords="k"),
        PageStat(url="https://a.test/legacy", site_id=sa.id, tier="t3",
                 last_tier_change=NOW - timedelta(days=40)),
        # b.test: 1 hot, 2 cold
        PageStat(url="https://b.test/one", site_id=sb.id, tier="hot"),
        PageStat(url="https://b.test/v1", site_id=sb.id, tier="cold"),
        PageStat(url="https://b.test/v2", site_id=sb.id, tier="cold"),
    ])
    db.commit()
    db.close()

    # --- the real machinery writes the log ----------------------------------
    db = SessionLocal()
    partner = db.query(Partner).filter(Partner.domain == "a.test").first()
    site = db.get(Site, sa.id)
    assert partner is not None and site is not None
    ps = db.get(PageStat, "https://a.test/hot1")
    assert ps is not None
    check("auto demote applied", tierbot.transition_page(
        db=db, r=None, ps=ps, site=site, partner=partner, to_tier=Tier.warm) == "demoted")
    ps = db.get(PageStat, "https://a.test/cold")
    assert ps is not None
    check("manual promote from cold applied", tierbot.transition_page(
        db=db, r=None, ps=ps, site=site, partner=partner, to_tier=Tier.hot,
        via="manual") == "promoted")
    db.close()
    record_event("https://b.test/old-post", sb.id, "archive", to_tier="cold")
    db = SessionLocal()
    db.add(PageStat(url="https://b.test/old-post", site_id=sb.id, tier="cold"))
    db.commit()
    evs = db.query(TierEvent).order_by(TierEvent.id).all()
    db.close()
    check("3 events: demote (auto) + promote (manual) + archive",
          [(e.kind, e.via) for e in evs]
          == [("demote", "auto"), ("promote", "manual"), ("archive", "auto")],
          [(e.kind, e.via) for e in evs])
    check("demote event hot -> warm with 720h dwell",
          evs[0].from_tier == "hot" and evs[0].to_tier == "warm"
          and abs((evs[0].dwell_hours or 0) - 720.0) < 1, evs[0].dwell_hours)
    check("promote event cold -> hot records the time spent cold (~20d)",
          evs[1].from_tier == "cold" and evs[1].to_tier == "hot"
          and abs((evs[1].dwell_hours or 0) - 480.0) < 1, evs[1].dwell_hours)

    import tierctl  # type: ignore[import]
    out = run(tierctl.cmd_metrics, partner=None, since="30d")
    a_line = next(line for line in out.splitlines() if line.strip().startswith("a.test"))
    check("metrics: a.test is 2 hot / 2 warm / 1 cold (legacy t3 code counted as cold)",
          a_line.split()[:5] == ["a.test", "2", "2", "1", "5"], a_line)
    b_line = next(line for line in out.splitlines() if line.strip().startswith("b.test"))
    check("metrics: b.test is 1 hot / 0 warm / 3 cold",
          b_line.split()[:5] == ["b.test", "1", "0", "3", "4"], b_line)
    check("metrics: storage + transitions sections",
          "storage per tier (current):" in out and "manual 1" in out
          and "(at ingest, straight to cold)" in out and "events/day" in out, out)
    check("metrics: recall from cold n=1 ~20d",
          "n=1  min 20.0d  median 20.0d  max 20.0d" in out, out)
    check("metrics: cold depth", "4 cold pages" in out, out)

    out_a = run(tierctl.cmd_metrics, partner="a.test", since="30d")
    check("metrics --partner: only a.test", "a.test" in out_a and "b.test" not in out_a, out_a)

    out_t = run(tierctl.cmd_transitions, since="30d")
    check("transitions: kind/from->to/via/domain",
          "demote    hot -> warm  auto   a.test" in out_t
          and "promote  cold -> hot   manual a.test" in out_t
          and "archive     - -> cold  auto   b.test" in out_t, out_t)
    record_event("https://b.test/ancient", sb.id, "demote", from_tier="t1",
                 to_tier="t2", via="auto", ts=NOW - timedelta(days=60))
    check("transitions: 60d-old event outside 30d",
          "ancient" not in run(tierctl.cmd_transitions, since="30d"))
    out_90 = run(tierctl.cmd_transitions, since="90d")
    check("transitions: legacy codes shown as v2 tiers, newest first",
          "warm -> warm" in out_90 and out_90.splitlines()[0].endswith("https://b.test/old-post"),
          out_90)

    out_s = run(tierctl.cmd_status, partner=None)
    check("status: hot/warm/cold columns", "hot" in out_s.splitlines()[0]
          and "a.test" in out_s, out_s)

    os.remove(_DB)
    print("\nmetrics tests passed")


if __name__ == "__main__":
    main()
