#!/usr/bin/env python3
"""scripts/dedupe_pages.py — merge URL-variant duplicates in page_stats.

The same webpage can exist under more than one URL (http vs https
variants, fragments, tracking parameters — see shared/urls.py). Stored
as separate pages they split the metering (two rows for one page) and
show up as duplicate result cards.

This script groups page_stats rows by (site, canonical URL) and, for
every group with more than one row:

  1. re-points the variant URLs' Qdrant points to the canonical URL
     (payload update only — vectors, point ids and all other payload
     fields are untouched),
  2. sums hits / impressions / citations into the canonical row
     (last_accessed_at / last_indexed_at = the newest across the group,
     tier = the hottest tier in the group),
  3. deletes the variant rows.

Singleton rows whose stored URL is not the canonical form (e.g. an old
`.../vpc/?icmpid=...` row) are additionally re-labeled to their
canonical URL, so after a run every row in page_stats carries a
canonical URL.

Idempotent: a second run finds nothing to merge. The Qdrant re-point
happens BEFORE the DB write, so a crash in between just leaves a
re-runnable plan (re-pointing already-re-pointed points is a no-op).

Run inside the crawler pod (it has the DB + Qdrant env):
    kubectl -n localmind exec deploy/localmind-crawler -- \
        python3 scripts/dedupe_pages.py            # dry run: show the plan
    kubectl -n localmind exec deploy/localmind-crawler -- \
        python3 scripts/dedupe_pages.py --apply    # execute
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from sqlalchemy import create_engine, text  # noqa: E402
from shared.urls import canonical_url  # noqa: E402
from shared.tiers import TIER_ORDER, parse_tier  # noqa: E402


# ── pure planning core (unit-tested, no I/O) ─────────────────────────────────

def plan_merges(rows: list[dict]) -> list[dict]:
    """Merge plans for every (site_id, canonical url) group with 2+ rows.

    rows: page_stats rows as dicts (url, site_id, hits, impressions,
    citations, last_accessed_at, last_indexed_at, tier, title,
    description, keywords, content_hash, summary, last_tier_change).
    Each result: {"site_id", "canonical", "merged" (update values for the
    canonical row), "keep" (canonical row's url), "drop" (variant urls)}.
    """
    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        groups.setdefault((r["site_id"], canonical_url(r["url"])), []).append(r)

    def newest(vals):
        vals = [v for v in vals if v]
        return max(vals) if vals else None

    merges = []
    for (site_id, canonical), members in sorted(groups.items()):
        if len(members) < 2:
            continue
        # Which row becomes canonical: prefer the one whose url IS the
        # canonical form, then the one with the most metered usage, then
        # the lexicographically smallest url.
        members.sort(key=lambda r: (r["url"] != canonical,
                                    -(r["hits"] + r["impressions"] + r["citations"]),
                                    r["url"]))
        keep = members[0]
        tier_src = min(members, key=lambda r: TIER_ORDER.index(parse_tier(r["tier"])))
        merged = {
            "hits": sum(r["hits"] for r in members),
            "impressions": sum(r["impressions"] for r in members),
            "citations": sum(r["citations"] for r in members),
            "last_accessed_at": newest([r["last_accessed_at"] for r in members]),
            "last_indexed_at": newest([r["last_indexed_at"] for r in members]),
            "tier": tier_src["tier"],
            "last_tier_change": tier_src["last_tier_change"],
        }
        # Keyword-row content: the canonical row's, else the first variant's.
        for col in ("title", "description", "keywords", "content_hash", "summary"):
            val = keep[col] if keep[col] is not None else \
                next((r[col] for r in members if r[col] is not None), None)
            merged[col] = val
        merges.append({"site_id": site_id, "canonical": canonical, "merged": merged,
                       "keep": keep["url"], "drop": [r["url"] for r in members[1:]]})
    return merges


def plan_relabels(rows: list[dict]) -> list[tuple]:
    """Singleton rows whose stored URL is not the canonical form get
    re-labeled: [(site_id, old_url, new_url), ...]. (A group of 2+ is a
    merge, handled by plan_merges — the relabel of its keep-row is
    implicit there.)"""
    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        groups.setdefault((r["site_id"], canonical_url(r["url"])), []).append(r)
    return [(site_id, members[0]["url"], canonical)
            for (site_id, canonical), members in sorted(groups.items())
            if len(members) == 1 and members[0]["url"] != canonical]


# ── I/O ──────────────────────────────────────────────────────────────────────

def _collection_for(engine, site_id: int) -> str | None:
    from shared.config import load_profiles
    row = engine.connect().execute(
        text("SELECT profile, collection_override FROM sites WHERE id = :id"),
        {"id": site_id}).first()
    if not row:
        return None
    prof = row._mapping
    return prof["collection_override"] or load_profiles()[prof["profile"]].collection


def repoint_pairs(engine, pairs: list[tuple]) -> int:
    """Re-point Qdrant points: each (site_id, old_url, new_url) moves the
    points whose payload source_url == old_url to new_url (payload update
    only — vectors, point ids and all other payload fields untouched).
    Returns how many points moved. Skips sites whose collection it cannot
    resolve (their points, if any, simply stay put)."""
    from qdrant_client import QdrantClient, models
    client = QdrantClient(url=os.getenv("QDRANT_URL", "http://localhost:6333"),
                          api_key=os.getenv("QDRANT_API_KEY") or None, prefer_grpc=False)
    moved = 0
    for site_id, old_url, new_url in pairs:
        collection = _collection_for(engine, site_id)
        if not collection:
            print(f"  ! no collection for site {site_id} ({old_url}): points stay put")
            continue
        flt = models.Filter(must=[models.FieldCondition(
            key="metadata.source_url", match=models.MatchValue(value=old_url))])
        offset, batch = None, []
        while True:
            pts, offset = client.scroll(collection, scroll_filter=flt, limit=256,
                                        offset=offset, with_payload=False,
                                        with_vectors=False)
            batch.extend(p.id for p in pts)
            if offset is None:
                break
        if batch:
            client.set_payload(collection,
                               payload={"metadata.source_url": new_url},
                               points=batch)
            moved += len(batch)
    return moved


def apply(engine, merges: list[dict], relabels: list[tuple]) -> None:
    """DB half of the plan: one transaction per merge group, then one per
    relabel (relabel after the merges — a merged variant is gone by then)."""
    for m in merges:
        with engine.begin() as conn:
            sets = ", ".join(f"{k} = :{k}" for k in
                             ("hits", "impressions", "citations", "last_accessed_at",
                              "last_indexed_at", "tier", "last_tier_change",
                              "title", "description", "keywords", "content_hash",
                              "summary"))
            params = dict(m["merged"])
            params.update(url=m["keep"])
            conn.execute(text(f"UPDATE page_stats SET {sets}, updated_at = now() "
                              "WHERE url = :url"), params)
            for variant in m["drop"]:
                conn.execute(text("DELETE FROM page_stats WHERE url = :u"), {"u": variant})
    for _site_id, old_url, new_url in relabels:
        with engine.begin() as conn:
            conn.execute(text("UPDATE page_stats SET url = :new, updated_at = now() "
                              "WHERE url = :old"), {"new": new_url, "old": old_url})


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Merge URL-variant duplicates in page_stats (see module docstring)")
    ap.add_argument("--apply", action="store_true", help="execute (default: dry run)")
    args = ap.parse_args()

    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    rows = [dict(r._mapping) for r in
            engine.connect().execute(text(
                "SELECT url, site_id, hits, impressions, citations, last_accessed_at, "
                "last_indexed_at, tier, last_tier_change, title, description, keywords, "
                "content_hash, summary FROM page_stats"))]

    merges = plan_merges(rows)
    relabels = plan_relabels(rows)
    if not merges and not relabels:
        print("nothing to do: every page already has exactly one row, "
              "all URLs canonical")
        return 0

    if merges:
        print(f"{len(merges)} duplicate page group(s):")
        for m in merges:
            print(f"  keep  {m['keep']}")
            for d in m["drop"]:
                print(f"  drop  {d}  ->  {m['canonical']}")
    if relabels:
        print(f"{len(relabels)} non-canonical URL(s):")
        for _s, old, new in relabels:
            print(f"  relabel  {old}  ->  {new}")

    if not args.apply:
        print("\ndry run — re-run with --apply to execute")
        return 0

    pairs = [(m["site_id"], v, m["canonical"]) for m in merges for v in m["drop"]]
    pairs += relabels
    moved = repoint_pairs(engine, pairs)
    apply(engine, merges, relabels)
    print(f"done: {len(merges)} group(s) merged, {len(relabels)} URL(s) re-labeled, "
          f"{moved} Qdrant point(s) re-pointed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
