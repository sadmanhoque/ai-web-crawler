"""Tier bot: S3 Intelligent-Tiering for partner pages (docs/tiering.md).

Each pass decides partner pages' tiers with shared/tiers.target_tier
(days since last access; any access promotes back to hot) and applies the
moves:

  hot  -> warm   RetierMsg: the indexer summarizes the page from its own hot
                 chunks and replaces them with one summary vector (no fetch)
  *    -> cold   DemoteMsg: the indexer deletes the vectors; the keyword row
                 in page_stats stays, so the page is still searchable
  warm/cold -> hot
                 live fetch -> PromoteMsg with every section; the keyword row
                 is refreshed from the fresh copy. 404/410 means the partner
                 removed the page: its vectors and row are dropped ("gone").
                 Any other fetch failure keeps the page where it is and the
                 next pass retries.

Demotions never need the live site, so pages a partner deleted still cool
down and stop costing vector storage. page_stats is committed after the
message is out (a crash in between re-runs the move next pass; every
indexer handler is idempotent).

Regular passes are *candidate* passes: the SQL filter (_candidate_pred) is a
mirror of target_tier's movement conditions, so only rows that can actually
change tier are fetched (per partner, riding the site_id index) — the pass
scales with the pages that can move, not with the corpus. As a safety net
the worker also runs a full every-page reconciliation sweep once every
TIER_FULL_SWEEP_HOURS (default 24h, 0 disables). tierctl's dry-run mirrors the
next pass (candidate rows by default, `--full` for every page); the sweep
inspects the full row set. tests/test_tierbot_candidate.py
proves the filter equivalent to target_tier.

Runs as one thread in the crawler app; with several crawler replicas a
Postgres advisory lock makes sure only one pass runs at a time.
"""
import logging
import os
import threading
from contextlib import contextmanager
from datetime import timedelta

import requests
from bs4 import BeautifulSoup
from sqlalchemy import and_, case, or_, text

from shared.config import load_profiles
from shared.extract import extract_headline, extract_meta_description, extract_sections
from shared.keywords import keyword_row
from shared.messages import DemoteMsg, PromoteMsg, RetierMsg, Section, get_redis, publish
from shared.summarize import summarize
from shared.tiers import (LEGACY_TIERS, TIER_ORDER, Tier, TierConfig, as_utc, parse_tier,
                          target_tier, tier_config_for)
from .db import PageStat, Partner, SessionLocal, Site, engine, record_event, utcnow
from .fetch import TIMEOUT, UA

log = logging.getLogger("tierbot")
EVAL_INTERVAL_MIN = float(os.getenv("TIER_EVAL_MINUTES", "10"))
# A full (every-page) reconciliation sweep in addition to the candidate passes,
# so any divergence between the SQL candidate filter and target_tier self-heals
# within a day. 0 disables the sweep.
FULL_SWEEP_HOURS = float(os.getenv("TIER_FULL_SWEEP_HOURS", "24"))
_LOCK_KEY = 0x6C6D7462            # pg advisory lock: one tier pass cluster-wide


class PageGone(Exception):
    """The partner removed the page (HTTP 404 / 410)."""


def _collection_for(partner: Partner) -> str:
    return partner.collection or load_profiles()[partner.profile].collection


def _fetch(url: str) -> tuple[str, str, list[Section]]:
    """(title, meta description, sections) for a live page. Raises PageGone
    on 404/410, anything else on other failures."""
    resp = requests.get(url, headers={"User-Agent": UA}, timeout=TIMEOUT)
    if resp.status_code in (404, 410):
        raise PageGone(f"HTTP {resp.status_code}")
    resp.raise_for_status()
    if "text/html" not in resp.headers.get("content-type", "").lower():
        raise ValueError(f"not text/html: {url}")
    soup = BeautifulSoup(resp.text, "html.parser")
    title, _ = extract_headline(soup)             # before extract_sections mutates the soup
    desc = extract_meta_description(soup)
    sections = [s for s in extract_sections(soup) if s.text.strip()]
    if not sections:
        raise ValueError(f"no extractable sections: {url}")
    return title or url, desc, sections


@contextmanager
def single_runner():
    """Yields True when this process may run a pass. Postgres: a
    non-blocking session advisory lock (other replicas skip the pass);
    other databases (tests): always True."""
    if engine.dialect.name != "postgresql":
        yield True
        return
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        got = bool(conn.execute(text("SELECT pg_try_advisory_lock(:k)"),
                                {"k": _LOCK_KEY}).scalar())
        try:
            yield got
        finally:
            if got:
                conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": _LOCK_KEY})


def _dwell_hours(ps: PageStat, now) -> float | None:
    prev = as_utc(ps.last_tier_change)
    return (now - prev).total_seconds() / 3600.0 if prev else None


def _drop_gone(*, db, r, ps: PageStat, site: Site, collection: str, cur: Tier,
               now, via: str, why: str) -> str:
    """The page no longer exists upstream: delete its vectors (if any) and
    its row, so it stops appearing in results."""
    log.info("%s gone upstream (%s): dropping it", ps.url, why)
    publish(r, DemoteMsg(site_id=site.id, collection=collection, url=ps.url))
    url, dwell = ps.url, _dwell_hours(ps, now)
    db.delete(ps)
    db.commit()
    record_event(url, site.id, "gone", from_tier=cur.value, to_tier=None,
                 via=via, dwell_hours=dwell, ts=now)
    return "gone"


def transition_page(*, db, r, ps: PageStat, site: Site, partner: Partner,
                    to_tier: Tier, now=None, via: str = "auto", reason: str = "") -> str:
    """Move one page to `to_tier` end to end: indexer message, page_stats
    update, tier_events row. Commits itself. Returns 'promoted', 'demoted',
    'hold', 'fetch_failed' or 'gone'. Manual moves (tierctl, via='manual')
    use the same path with any target."""
    now = now or utcnow()
    cur = parse_tier(ps.tier)
    if to_tier is cur:
        if ps.tier != cur.value:                  # normalize a legacy t0..t3 code
            ps.tier = cur.value
            db.commit()
        return "hold"
    collection = _collection_for(partner)
    going_up = TIER_ORDER.index(to_tier) < TIER_ORDER.index(cur)

    if going_up:
        try:
            title, desc, sections = _fetch(ps.url)
        except PageGone as e:
            return _drop_gone(db=db, r=r, ps=ps, site=site, collection=collection,
                              cur=cur, now=now, via=via, why=str(e))
        except Exception as e:
            log.warning("promote %s -> %s skipped (fetch failed: %s); keeping %s",
                        ps.url, to_tier.value, e, cur.value)
            return "fetch_failed"
        if to_tier is Tier.hot:
            secs = sections
            ps.last_indexed_at = now
        else:                                     # manual cold -> warm
            body = "\n".join(s.text for s in sections)
            secs = [Section(heading=title, heading_tag="summary", text=summarize(title, body))]
        publish(r, PromoteMsg(site_id=site.id, domain=site.domain, profile=partner.profile,
                              collection=collection, url=ps.url, title=title,
                              to_tier=to_tier, sections=secs))
        row = keyword_row(url=ps.url, title=title, sections=sections, meta_description=desc)
        ps.title, ps.description, ps.keywords = title, row["description"], row["keywords"]
    elif to_tier is Tier.warm:                    # hot -> warm: the indexer summarizes
        publish(r, RetierMsg(site_id=site.id, domain=site.domain, profile=partner.profile,
                             collection=collection, url=ps.url, title=ps.title or ps.url,
                             fallback_text=". ".join(x for x in (ps.title, ps.description) if x)))
    else:                                         # -> cold: drop vectors, keep keyword row
        if not ps.keywords:                       # row predates keyword rows: refresh once
            try:
                title, desc, sections = _fetch(ps.url)
                row = keyword_row(url=ps.url, title=title, sections=sections,
                                  meta_description=desc)
                ps.title = ps.title or title
                ps.description, ps.keywords = row["description"], row["keywords"]
            except PageGone as e:
                return _drop_gone(db=db, r=r, ps=ps, site=site, collection=collection,
                                  cur=cur, now=now, via=via, why=str(e))
            except Exception as e:                # best effort: title + URL still match
                log.info("keyword refresh for %s failed (%s); demoting anyway", ps.url, e)
        publish(r, DemoteMsg(site_id=site.id, collection=collection, url=ps.url))

    dwell = _dwell_hours(ps, now)
    ps.tier, ps.last_tier_change, ps.updated_at = to_tier.value, now, now
    db.commit()
    result = "promoted" if going_up else "demoted"
    record_event(ps.url, site.id, "promote" if going_up else "demote",
                 from_tier=cur.value, to_tier=to_tier.value, via=via,
                 dwell_hours=dwell, ts=now)
    if reason:
        log.info("%s %s %s -> %s (%s)", ps.url, result, cur.value, to_tier.value, reason)
    return result


def _idle_start():
    """SQL mirror of shared.tiers.idle_since: the later of last_accessed_at
    and last_indexed_at, None when both are null. Written as a CASE because
    SQLite's GREATEST yields null for a single null argument while
    Postgres's does not."""
    acc, idx = PageStat.last_accessed_at, PageStat.last_indexed_at
    return case(
        (and_(acc.is_(None), idx.is_(None)), None),
        (acc.is_(None), idx),
        (idx.is_(None), acc),
        (acc >= idx, acc),
        else_=idx)


_CODES = ("hot", "warm", "cold", *LEGACY_TIERS)
_PROMOTABLE = tuple(c for c in _CODES if parse_tier(c) is not Tier.hot)   # 1. access -> hot
_TO_COLD = tuple(c for c in _CODES if parse_tier(c) in (Tier.hot, Tier.warm))  # 2. idle -> cold
_TO_WARM = tuple(c for c in _CODES if parse_tier(c) is Tier.hot)          # 3. idle -> warm


def _candidate_pred(cfg: TierConfig, now):
    """SQL mirror of target_tier's movement conditions: true exactly for the
    rows whose tier CAN change right now (plus rows still holding a legacy
    t0..t3 code, which the pass normalizes). Regular passes fetch only these,
    so I/O and memory scale with the pages that can actually move instead of
    the whole corpus. tests/test_tierbot_candidate.py proves the predicate
    equivalent to target_tier over a grid of every timestamp combination."""
    start = _idle_start()
    conds: list = [PageStat.tier.in_(tuple(LEGACY_TIERS))]
    if cfg.promote_on_access:
        conds.append(and_(PageStat.tier.in_(_PROMOTABLE),
                          PageStat.last_accessed_at.isnot(None),
                          or_(PageStat.last_tier_change.is_(None),
                              PageStat.last_accessed_at > PageStat.last_tier_change)))
    if cfg.cold_after_days:
        conds.append(and_(PageStat.tier.in_(_TO_COLD),
                          start.isnot(None),
                          start <= now - timedelta(days=cfg.cold_after_days)))
    if cfg.warm_after_days:
        conds.append(and_(PageStat.tier.in_(_TO_WARM),
                          start.isnot(None),
                          start <= now - timedelta(days=cfg.warm_after_days)))
    return or_(*conds)


def _plan_partner(db, partner: Partner, cfg: TierConfig, now, full: bool) -> list[tuple]:
    """[(page_stat, site, partner, target, reason)] for one partner's pages:
    candidate rows only unless full (the daily sweep / tierctl dry-run)."""
    q = (db.query(PageStat, Site, Partner)
         .join(Site, Site.id == PageStat.site_id)
         .join(Partner, Partner.site_id == Site.id)
         .filter(Partner.id == partner.id, Partner.enabled))
    if not full:
        q = q.filter(_candidate_pred(cfg, now))
    plan = []
    for ps, site, p in q.yield_per(1000):
        target, reason = target_tier(parse_tier(ps.tier), cfg,
                                     last_accessed_at=ps.last_accessed_at,
                                     last_indexed_at=ps.last_indexed_at,
                                     last_tier_change=ps.last_tier_change, now=now)
        plan.append((ps, site, p, target, reason))
    return plan


def plan_pass(db, now=None, partner_domain: str | None = None, full: bool = False) -> list[tuple]:
    """[(page_stat, site, partner, target, reason)] for the pages a pass
    evaluates — per partner, so each query rides the site_id index instead of
    scanning the whole table. full=False (the bot's regular pass) plans only
    candidate rows; full=True (daily sweep, tierctl) plans every page of every
    enabled partner."""
    now = now or utcnow()
    pq = db.query(Partner).filter(Partner.enabled)
    if partner_domain:
        pq = pq.filter(Partner.domain == partner_domain)
    plan = []
    for p in pq:
        plan.extend(_plan_partner(db, p, tier_config_for(p), now, full))
    return plan


def evaluate_pass(r, now=None, partner_domain: str | None = None, full: bool = False) -> dict:
    """One pass over the partner pages. Candidate pass by default (only rows
    that can move); full=True sweeps every page (the daily reconciliation,
    tierctl)."""
    now = now or utcnow()
    stats = {"evaluated": 0, "hold": 0, "promoted": 0, "demoted": 0,
             "fetch_failed": 0, "gone": 0}
    with single_runner() as mine:
        if not mine:
            stats["skipped"] = 1                  # another replica is running a pass
            return stats
        with SessionLocal() as db:
            pq = db.query(Partner).filter(Partner.enabled)
            if partner_domain:
                pq = pq.filter(Partner.domain == partner_domain)
            for p in pq.all():
                for ps, site, p2, target, reason in _plan_partner(db, p, tier_config_for(p),
                                                                  now, full):
                    stats["evaluated"] += 1
                    result = transition_page(db=db, r=r, ps=ps, site=site, partner=p2,
                                             to_tier=target, now=now, reason=reason)
                    stats[result] += 1
                db.expunge_all()   # keep the identity map from growing across the corpus
    return stats


def tier_worker_loop(stop: threading.Event):
    log.info("tier bot started (candidate pass every %g min%s)", EVAL_INTERVAL_MIN,
             f", full sweep every {FULL_SWEEP_HOURS:g} h" if FULL_SWEEP_HOURS else "")
    last_sweep = utcnow()
    while not stop.is_set():
        try:
            due = (FULL_SWEEP_HOURS > 0
                   and (utcnow() - last_sweep) >= timedelta(hours=FULL_SWEEP_HOURS))
            stats = evaluate_pass(get_redis(), full=due)
            if due:
                last_sweep = utcnow()
            if stats["evaluated"] and (stats["promoted"] or stats["demoted"] or stats["gone"]):
                log.info("tier pass (%s): %s", "full" if due else "candidate", stats)
        except Exception:
            log.exception("tier pass failed")
        stop.wait(EVAL_INTERVAL_MIN * 60)
