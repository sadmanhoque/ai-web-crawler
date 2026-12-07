#!/usr/bin/env python3
"""Standalone tests for the tier bot (no pytest, no redis, no network:
fetch and publish are stubbed; the decision logic is shared/tiers.py):

    python3 tests/test_tierbot.py
"""
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

_DB = tempfile.mktemp(suffix=".db")
if os.path.exists(_DB):
    os.remove(_DB)
os.environ["DATABASE_URL"] = f"sqlite:///{_DB}"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from shared.messages import DemoteMsg, PromoteMsg, RetierMsg, Section
from shared.tiers import Tier, as_utc
from crawler import tierbot
from crawler.db import Base, PageStat, Partner, SessionLocal, Site, TierEvent, engine

Base.metadata.create_all(engine)
NOW = datetime.now(timezone.utc)


def ago(d):
    return NOW - timedelta(days=d)


LEDE = Section(heading="Introduction", heading_tag="h1", text="kubernetes lede body " * 20)
BODY = Section(heading="Autoscaling details", heading_tag="h2", text="autoscaling detail body " * 20)
fetched: list[str] = []


def fake_fetch(url):
    fetched.append(url)
    if url.endswith("/gone") or url.endswith("/deadhot"):
        raise tierbot.PageGone("HTTP 404")
    if url.endswith("/flaky"):
        raise RuntimeError("connection reset")
    return "Fresh Title", "A fresh meta description that is long enough to be used.", [LEDE, BODY]


def check(name, cond, extra=None):
    assert cond, f"FAIL: {name} {'' if cond else extra}"
    print(f"ok  {name}")


def rows():
    with SessionLocal() as db:
        return {p.url.rsplit("/", 1)[-1]: p for p in db.query(PageStat).all()}


def main():
    db = SessionLocal()
    site = Site(domain="p.test", start_url="https://p.test/", interval_hours=24)
    other = Site(domain="o.test", start_url="https://o.test/", interval_hours=24)
    db.add_all([site, other])
    db.flush()
    db.add(Partner(domain="p.test", profile="docs", site_id=site.id, feed_type="crawl"))
    kw = dict(title="Kubernetes guide", description="About kubernetes", keywords="kubernetes guide")
    u = "https://p.test/"
    db.add_all([
        PageStat(url=u + "h1", site_id=site.id, tier="hot", last_indexed_at=ago(20),
                 last_tier_change=ago(20), **kw),                         # hot -> warm (no fetch)
        PageStat(url=u + "h2", site_id=site.id, tier="hot", last_indexed_at=ago(5),
                 last_tier_change=ago(5), **kw),                          # hold
        PageStat(url=u + "w1", site_id=site.id, tier="warm", last_indexed_at=ago(70),
                 last_tier_change=ago(56), **kw),                         # warm -> cold (no fetch)
        PageStat(url=u + "c1", site_id=site.id, tier="cold", hits=1, last_accessed_at=ago(0.01),
                 last_indexed_at=ago(90), last_tier_change=ago(10), **kw),  # access -> hot
        PageStat(url=u + "gone", site_id=site.id, tier="cold", last_accessed_at=ago(0.01),
                 last_tier_change=ago(10), **kw),                         # 404 on promote
        PageStat(url=u + "flaky", site_id=site.id, tier="warm", last_accessed_at=ago(0.01),
                 last_indexed_at=ago(30), last_tier_change=ago(10), **kw),  # fetch fails
        PageStat(url=u + "legacy", site_id=site.id, tier="t0", last_indexed_at=ago(20),
                 last_tier_change=ago(20), **kw),                         # legacy code -> warm
        PageStat(url=u + "nokw", site_id=site.id, tier="hot", last_indexed_at=ago(70),
                 last_tier_change=ago(70), title="Old"),                  # -> cold, refresh keywords
        PageStat(url=u + "deadhot", site_id=site.id, tier="hot", last_indexed_at=ago(70),
                 last_tier_change=ago(70)),                               # -> cold, but 404: gone
        PageStat(url="https://o.test/x", site_id=other.id, tier="hot",
                 last_indexed_at=ago(90)),                                # non-partner
    ])
    db.commit()
    db.close()

    tierbot._fetch = fake_fetch
    captured = []
    tierbot.publish = lambda r, m: captured.append(m)

    # --- pass 1 (candidate pass: h2, idle 5d < 14d, is not even evaluated) ---
    stats = tierbot.evaluate_pass(None, now=NOW)
    check("pass 1 stats",
          stats == {"evaluated": 8, "hold": 0, "promoted": 1, "demoted": 4,
                    "fetch_failed": 1, "gone": 2}, stats)
    t = rows()
    check("h1 hot -> warm", t["h1"].tier == "warm", t["h1"].tier)
    check("h2 held hot (idle 5d < 14d)", t["h2"].tier == "hot")
    check("w1 warm -> cold", t["w1"].tier == "cold")
    check("c1 promoted cold -> hot on access", t["c1"].tier == "hot")
    check("flaky kept warm (fetch failed, retried next pass)", t["flaky"].tier == "warm")
    check("legacy t0 code demoted to warm and rewritten", t["legacy"].tier == "warm")
    check("nokw demoted to cold", t["nokw"].tier == "cold")
    check("gone + deadhot dropped (row deleted)", "gone" not in t and "deadhot" not in t, list(t))
    check("non-partner page never evaluated", t["x"].tier == "hot")

    check("demotions with a keyword row need NO live fetch",
          not any(x.endswith(("/h1", "/w1", "/legacy")) for x in fetched), fetched)
    check("legacy row without keywords fetched once for its keyword row",
          fetched.count(u + "nokw") == 1 and "autoscaling" in (t["nokw"].keywords or ""),
          (fetched, t["nokw"].keywords))
    check("promotion refreshed c1's keyword row + index clock",
          t["c1"].title == "Fresh Title" and "fresh meta description" in (t["c1"].description or "")
          and as_utc(t["c1"].last_indexed_at) == NOW, t["c1"].description)

    by = {}
    for m in captured:
        by.setdefault(m.url.rsplit("/", 1)[-1], []).append(m)
    check("h1 -> RetierMsg to warm with a fallback text",
          isinstance(by["h1"][0], RetierMsg) and by["h1"][0].to_tier is Tier.warm
          and "Kubernetes guide" in by["h1"][0].fallback_text, by["h1"])
    check("w1 -> DemoteMsg to cold", isinstance(by["w1"][0], DemoteMsg)
          and by["w1"][0].to_tier is Tier.cold)
    check("c1 -> PromoteMsg to hot with every fetched section",
          isinstance(by["c1"][0], PromoteMsg) and by["c1"][0].to_tier is Tier.hot
          and by["c1"][0].sections == [LEDE, BODY])
    check("gone page: vectors deleted too", isinstance(by["gone"][0], DemoteMsg))
    check("flaky published nothing", "flaky" not in by)

    # --- pass 2: settled; the candidate pass sees only the flaky page ---
    n, fetched_before = len(captured), len(fetched)
    stats2 = tierbot.evaluate_pass(None, now=NOW + timedelta(minutes=10))
    check("pass 2 stats", stats2 == {"evaluated": 1, "hold": 0, "promoted": 0, "demoted": 0,
                                     "fetch_failed": 1, "gone": 0}, stats2)
    check("pass 2 published nothing", len(captured) == n, captured[n:])
    check("pass 2 only re-fetched the flaky page", fetched[fetched_before:] == [u + "flaky"])

    # --- the promoted page cools down again after another idle period ---
    stats3 = tierbot.evaluate_pass(None, now=NOW + timedelta(days=15))
    check("c1 back to warm 15d after its promotion", rows()["c1"].tier == "warm", stats3)
    check("h2 (idle 20d by then) also cooled to warm", rows()["h2"].tier == "warm", stats3)

    # --- manual move (tierctl path) ---
    db = SessionLocal()
    ps, p = db.get(PageStat, u + "h2"), db.query(Partner).first()
    assert ps is not None and p is not None
    result = tierbot.transition_page(db=db, r=None, ps=ps, site=site, partner=p,
                                     to_tier=Tier.cold, via="manual")
    db.close()
    check("manual warm -> cold", result == "demoted" and rows()["h2"].tier == "cold", result)
    db = SessionLocal()
    ps = db.get(PageStat, u + "h2")
    assert ps is not None
    check("manual no-op on same tier",
          tierbot.transition_page(db=db, r=None, ps=ps, site=site, partner=p,
                                  to_tier=Tier.cold) == "hold")
    db.close()

    # --- tier_events audit trail ---
    db = SessionLocal()
    evs = db.query(TierEvent).order_by(TierEvent.id).all()
    db.close()
    kinds = [(e.url.rsplit("/", 1)[-1], e.kind, e.from_tier, e.to_tier, e.via) for e in evs]
    check("c1 promote event cold -> hot with dwell ~240h",
          ("c1", "promote", "cold", "hot", "auto") in kinds
          and any(e.url.endswith("/c1") and e.kind == "promote"
                  and abs((e.dwell_hours or 0) - 240) < 1 for e in evs), kinds)
    check("gone events recorded", ("gone", "gone", "cold", None, "auto") in kinds
          and ("deadhot", "gone", "hot", None, "auto") in kinds, kinds)
    check("manual demote logged via manual", ("h2", "demote", "warm", "cold", "manual") in kinds)
    check("hold / fetch_failed log nothing",
          not any(k[0] in ("flaky",) for k in kinds), kinds)

    os.remove(_DB)
    print("all tierbot tests passed")


if __name__ == "__main__":
    main()
