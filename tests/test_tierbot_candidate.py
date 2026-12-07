#!/usr/bin/env python3
"""Standalone tests for the tier bot's candidate pass (no pytest, no redis,
no network): prove that _candidate_pred (the SQL filter the regular pass
fetches with) picks exactly the rows target_tier would move, and that a
candidate pass and a full pass end in identical states:

    python3 tests/test_tierbot_candidate.py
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
from shared.messages import Section
from shared.tiers import Tier, parse_tier, target_tier, TierConfig
from crawler import tierbot
from crawler.db import Base, PageStat, Partner, SessionLocal, Site, TierEvent, engine

Base.metadata.create_all(engine)
NOW = datetime.now(timezone.utc)


def ago(d):
    return NOW - timedelta(days=d)


LEDE = Section(heading="Introduction", heading_tag="h1", text="kubernetes lede body " * 20)
BODY = Section(heading="Autoscaling details", heading_tag="h2", text="autoscaling detail body " * 20)
fetched: list[str] = []
captured: list = []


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


def build_fixture(db):
    """The same page spread as test_tierbot.py — every interesting state."""
    site = Site(domain="p.test", start_url="https://p.test/", interval_hours=24)
    db.add(site)
    db.flush()
    db.add(Partner(domain="p.test", profile="docs", site_id=site.id, feed_type="crawl"))
    kw = dict(title="Kubernetes guide", description="About kubernetes", keywords="kubernetes guide")
    u = "https://p.test/"
    db.add_all([
        PageStat(url=u + "h1", site_id=site.id, tier="hot", last_indexed_at=ago(20),
                 last_tier_change=ago(20), **kw),                         # hot -> warm
        PageStat(url=u + "h2", site_id=site.id, tier="hot", last_indexed_at=ago(5),
                 last_tier_change=ago(5), **kw),                          # hold (not a candidate)
        PageStat(url=u + "w1", site_id=site.id, tier="warm", last_indexed_at=ago(70),
                 last_tier_change=ago(56), **kw),                         # warm -> cold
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
    ])
    db.commit()
    return site


def snapshot():
    db = SessionLocal()
    tiers = {p.url: p.tier for p in db.query(PageStat).all()}
    evs = sorted((e.url, e.kind, e.from_tier, e.to_tier) for e in db.query(TierEvent).all())
    db.close()
    msgs = sorted((type(m).__name__, m.url, str(getattr(m, "to_tier", ""))) for m in captured)
    return tiers, evs, msgs


def reset():
    db = SessionLocal()
    db.query(TierEvent).delete()
    db.query(PageStat).delete()
    db.query(Partner).delete()
    db.query(Site).delete()
    db.commit()
    db.close()


def main():
    tierbot._fetch = fake_fetch
    tierbot.publish = lambda r, m: captured.append(m)

    # ── 1. grid: the SQL predicate must agree with target_tier on every
    #        (tier code x access x index x change) combination ─────────────────
    grid_tiers = ["hot", "warm", "cold", "t0", "t1", "t2", "t3"]
    acc_days = [None, 0.01, 5, 14, 40, 60, 100]     # includes both thresholds exactly
    idx_days = [None, 5, 14, 60, 70]
    chg_days = [None, 1, 30, 90]

    db = SessionLocal()
    total = 0
    for pi, promote in enumerate((True, False)):
        cfg = TierConfig(warm_after_days=14, cold_after_days=60,
                         promote_on_access=promote)
        site = Site(domain=f"g{pi}.test", start_url=f"https://g{pi}.test/", interval_hours=24)
        db.add(site)
        db.flush()
        db.add(Partner(domain=f"g{pi}.test", profile="docs", site_id=site.id, feed_type="crawl"))
        rows = []
        for tier in grid_tiers:
            for ad in acc_days:
                for idd in idx_days:
                    for cd in chg_days:
                        acc = ago(ad) if ad is not None else None
                        idx = ago(idd) if idd is not None else None
                        chg = ago(cd) if cd is not None else None
                        url = f"https://g{pi}.test/{tier}/{ad}/{idd}/{cd}"
                        rows.append(PageStat(url=url, site_id=site.id, tier=tier,
                                             last_accessed_at=acc, last_indexed_at=idx,
                                             last_tier_change=chg))
        db.add_all(rows)
        db.commit()

        matched = {r[0] for r in db.query(PageStat.url)
                   .filter(PageStat.site_id == site.id, tierbot._candidate_pred(cfg, NOW))}
        mismatches = []
        for tier in grid_tiers:
            for ad in acc_days:
                for idd in idx_days:
                    for cd in chg_days:
                        acc = ago(ad) if ad is not None else None
                        idx = ago(idd) if idd is not None else None
                        chg = ago(cd) if cd is not None else None
                        target, _ = target_tier(parse_tier(tier), cfg, last_accessed_at=acc,
                                                last_indexed_at=idx, last_tier_change=chg, now=NOW)
                        would_move = (target is not parse_tier(tier)) \
                            or tier not in ("hot", "warm", "cold")
                        url = f"https://g{pi}.test/{tier}/{ad}/{idd}/{cd}"
                        if (url in matched) != would_move:
                            mismatches.append((url, "sql" if url in matched else "missed",
                                               would_move, target.value))
        n = len(rows)
        check(f"grid promote={promote}: {n} rows, SQL predicate == "
              f"target_tier movement on every row",
              not mismatches, mismatches[:5])
        total += len(rows)
        db.query(PageStat).delete()
        db.query(Partner).filter(Partner.site_id == site.id).delete()
        db.query(Site).filter(Site.id == site.id).delete()
        db.commit()
    db.close()
    print(f"  (grid covered {total} rows across {len(grid_tiers)} tier codes, "
          f"{len(acc_days)}x{len(idx_days)}x{len(chg_days)} timestamp combos, both "
          f"promote_on_access settings)")

    # ── 2. end to end: candidate pass and full pass reach the same state ──────
    db = SessionLocal()
    build_fixture(db)
    db.close()

    cand_stats = tierbot.evaluate_pass(None, now=NOW)        # candidate (the default)
    cand = snapshot()

    reset()
    captured.clear()
    fetched.clear()
    db = SessionLocal()
    build_fixture(db)
    db.close()

    full_stats = tierbot.evaluate_pass(None, now=NOW, full=True)
    full = snapshot()

    check("full pass made the expected moves",
          full_stats == {"evaluated": 9, "hold": 1, "promoted": 1, "demoted": 4,
                         "fetch_failed": 1, "gone": 2}, full_stats)
    check("candidate pass did all the same moves as the full pass "
          "(hold differs: the full pass counts rows the candidate pass never fetches)",
          all(full_stats[k] == cand_stats[k]
              for k in ("promoted", "demoted", "fetch_failed", "gone")),
          (cand_stats, full_stats))
    check("candidate pass evaluated fewer rows than the full pass",
          cand_stats["evaluated"] < full_stats["evaluated"], (cand_stats, full_stats))
    check("final tiers identical (candidate vs full)", cand[0] == full[0],
          {u: (cand[0].get(u), full[0].get(u)) for u in set(cand[0]) | set(full[0])
           if cand[0].get(u) != full[0].get(u)})
    check("tier_events identical", cand[1] == full[1], (cand[1], full[1]))
    check("indexer messages identical", cand[2] == full[2], (cand[2], full[2]))

    # ── 3. after settling, a candidate pass touches only the movable row ──────
    fetched.clear()
    stats2 = tierbot.evaluate_pass(None, now=NOW + timedelta(minutes=10))
    check("settled candidate pass evaluates ONLY the flaky page (1 of 7)",
          stats2 == {"evaluated": 1, "hold": 0, "promoted": 0, "demoted": 0,
                     "fetch_failed": 1, "gone": 0}, stats2)
    check("it re-fetched only the flaky page", fetched == ["https://p.test/flaky"], fetched)

    os.remove(_DB)
    print("all tierbot candidate tests passed")


if __name__ == "__main__":
    main()
