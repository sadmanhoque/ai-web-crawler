#!/usr/bin/env python3
"""One-time data migration to tiering v2 (hot / warm / cold, docs/tiering.md).

Idempotent — safe to run repeatedly, and safe while the crawler runs (the
running code already reads legacy t0..t3 codes). Steps:

  1. schema   crawler.db.init_db(): adds the new page_stats columns
              (citations, last_indexed_at, description, keywords) and the
              full-text GIN index
  2. codes    page_stats.tier and tier_events from/to: t0 -> hot,
              t1/t2 -> warm, t3 -> cold
  3. vault    every legacy page_archives row becomes a cold page_stats row
              with a keyword row computed from the archived text (the text
              itself is not kept); existing rows missing keywords are filled
  4. clocks   last_indexed_at for hot/warm rows = last_tier_change (else
              updated_at), so their idle time does not start from zero

Optional:
  --refresh-keywords  live-fetch hot/warm partner pages that still have no
                      keyword row (indexed before v2) and compute one, at
                      --delay seconds per page. Without it they get one on
                      their next content change or when they go cold.
  --drop-archives     DROP TABLE page_archives after step 3
  --dry-run           print what would change, write nothing

Usage (crawler side, DATABASE_URL set):
    python3 scripts/migrate_tiering_v2.py [--dry-run] [--refresh-keywords] [--drop-archives]
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import inspect, text  # noqa: E402

from crawler.db import PageStat, Partner, SessionLocal, engine, init_db, utcnow  # noqa: E402
from shared.keywords import keyword_row  # noqa: E402
from shared.messages import Section  # noqa: E402

CODES = {"t0": "hot", "t1": "warm", "t2": "warm", "t3": "cold"}


def migrate_codes(conn, dry: bool) -> dict:
    out = {}
    for old, new in CODES.items():
        n = conn.execute(text("SELECT count(*) FROM page_stats WHERE tier = :o"), {"o": old}).scalar()
        out[f"page_stats {old}->{new}"] = n
        if n and not dry:
            conn.execute(text("UPDATE page_stats SET tier = :n WHERE tier = :o"), {"n": new, "o": old})
        for col in ("from_tier", "to_tier"):
            m = conn.execute(text(f"SELECT count(*) FROM tier_events WHERE {col} = :o"),
                             {"o": old}).scalar()
            if m and not dry:
                conn.execute(text(f"UPDATE tier_events SET {col} = :n WHERE {col} = :o"),
                             {"n": new, "o": old})
            if m:
                out[f"tier_events.{col} {old}->{new}"] = m
    return out


def migrate_archives(dry: bool) -> dict:
    if "page_archives" not in inspect(engine).get_table_names():
        return {"archives": "no page_archives table"}
    created = filled = 0
    cols = {c["name"] for c in inspect(engine).get_columns("page_archives")}
    pick = ", ".join(c if c in cols else f"NULL AS {c}"
                     for c in ("url", "site_id", "content_hash", "text", "title",
                               "sections", "archived_at"))
    if dry:                      # schema may still be pre-v2: count with plain SQL only
        has_kw = "keywords" in {c["name"] for c in inspect(engine).get_columns("page_stats")}
        kw = "ps.keywords IS NULL" if has_kw else "TRUE"
        with engine.connect() as c:
            created = c.execute(text("SELECT count(*) FROM page_archives a WHERE NOT EXISTS "
                                     "(SELECT 1 FROM page_stats ps WHERE ps.url = a.url)")).scalar()
            filled = c.execute(text(f"SELECT count(*) FROM page_archives a JOIN page_stats ps "
                                    f"ON ps.url = a.url WHERE {kw}")).scalar()
        return {"archives -> new cold rows": created, "archives -> keywords filled": filled}
    with SessionLocal() as s:
        archives = s.execute(text(f"SELECT {pick} FROM page_archives")).mappings().all()
        for arch in archives:
            raw = arch["sections"]
            if isinstance(raw, str):                       # JSON column read raw
                raw = json.loads(raw)
            sections = [Section(**x) for x in raw] if raw else None
            row = keyword_row(url=arch["url"], title=arch["title"] or arch["url"],
                              sections=sections, text=arch["text"] or "")
            ps = s.get(PageStat, arch["url"])
            if ps is None:
                created += 1
                s.add(PageStat(url=arch["url"], site_id=arch["site_id"], hits=0,
                               impressions=0, citations=0, tier="cold",
                               title=arch["title"], content_hash=arch["content_hash"],
                               last_tier_change=arch["archived_at"], updated_at=utcnow(),
                               **row))
            elif not ps.keywords:
                filled += 1
                ps.title = ps.title or arch["title"]
                ps.description, ps.keywords = row["description"], row["keywords"]
                ps.content_hash = ps.content_hash or arch["content_hash"]
        s.commit()
    return {"archives -> new cold rows": created, "archives -> keywords filled": filled}


def backfill_clocks(conn, dry: bool) -> dict:
    cols = {c["name"] for c in inspect(conn).get_columns("page_stats")}
    if "last_indexed_at" not in cols:            # dry run on a pre-v2 schema
        n = conn.execute(text("SELECT count(*) FROM page_stats WHERE tier IN "
                              "('hot', 'warm', 't0', 't1', 't2')")).scalar()
        return {"last_indexed_at backfilled": n}
    where = "tier IN ('hot', 'warm') AND last_indexed_at IS NULL"
    n = conn.execute(text(f"SELECT count(*) FROM page_stats WHERE {where}")).scalar()
    if n and not dry:
        conn.execute(text(f"UPDATE page_stats SET last_indexed_at = "
                          f"COALESCE(last_tier_change, updated_at) WHERE {where}"))
    return {"last_indexed_at backfilled": n}


def refresh_keywords(dry: bool, delay: float) -> dict:
    from crawler.tierbot import PageGone, _fetch
    done = failed = 0
    with SessionLocal() as s:
        rows = (s.query(PageStat).join(Partner, Partner.site_id == PageStat.site_id)
                .filter(PageStat.keywords.is_(None), PageStat.tier.in_(["hot", "warm"])).all())
        for ps in rows:
            if dry:
                done += 1
                continue
            try:
                title, desc, sections = _fetch(ps.url)
            except PageGone:
                failed += 1                     # the tier bot drops it on its next access
                continue
            except Exception as e:
                print(f"  fetch failed {ps.url}: {e}")
                failed += 1
                continue
            row = keyword_row(url=ps.url, title=title, sections=sections, meta_description=desc)
            ps.title = ps.title or title
            ps.description, ps.keywords = row["description"], row["keywords"]
            s.commit()
            done += 1
            time.sleep(delay)
    return {"keywords refreshed": done, "refresh failed": failed}


def main():
    ap = argparse.ArgumentParser(description="migrate the crawler DB to tiering v2")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--refresh-keywords", action="store_true")
    ap.add_argument("--delay", type=float, default=1.0, help="seconds between live fetches")
    ap.add_argument("--drop-archives", action="store_true")
    args = ap.parse_args()

    if not args.dry_run:
        init_db()
    report: dict = {}
    with engine.begin() as conn:
        report.update(migrate_codes(conn, args.dry_run))
    report.update(migrate_archives(args.dry_run))
    with engine.begin() as conn:
        report.update(backfill_clocks(conn, args.dry_run))
    if args.refresh_keywords and not args.dry_run:
        report.update(refresh_keywords(False, args.delay))
    elif args.refresh_keywords:
        report["keywords refresh"] = "skipped in --dry-run"
    if args.drop_archives and not args.dry_run \
            and "page_archives" in inspect(engine).get_table_names():
        with engine.begin() as conn:
            conn.execute(text("DROP TABLE page_archives"))
        report["page_archives"] = "dropped"

    print(("DRY RUN — nothing written\n" if args.dry_run else "") +
          "\n".join(f"  {k:<40} {v}" for k, v in report.items()))


if __name__ == "__main__":
    main()
