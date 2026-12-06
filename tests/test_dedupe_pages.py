#!/usr/bin/env python3
"""Standalone tests for the dedupe planning core (scripts/dedupe_pages.py,
plan_merges) — no DB, no Qdrant.

    python3 tests/test_dedupe_pages.py
"""
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

from dedupe_pages import plan_merges, plan_relabels  # noqa: E402


def check(name, cond, extra=None):
    assert cond, f"FAIL: {name} {'' if cond else extra}"
    print(f"ok  {name}")


def row(url, site_id=1, hits=0, impressions=0, citations=0, tier="hot",
        accessed=None, indexed=None, ltc=None, title=None, desc=None):
    return {"url": url, "site_id": site_id, "hits": hits, "impressions": impressions,
            "citations": citations, "tier": tier,
            "last_accessed_at": accessed, "last_indexed_at": indexed,
            "last_tier_change": ltc, "title": title, "description": desc,
            "keywords": None, "content_hash": None, "summary": None}


T1 = datetime(2026, 12, 1, tzinfo=timezone.utc)
T2 = datetime(2026, 12, 5, tzinfo=timezone.utc)

# ── no duplicates ────────────────────────────────────────────────────────────
rows = [row("https://a.example/1"), row("https://a.example/2"), row("https://b.example/1", 2)]
check("singletons -> nothing", plan_merges(rows) == [])
check("empty -> nothing", plan_merges([]) == [])

# ── the real-world glossary pair ─────────────────────────────────────────────
rows = [
    row("https://docs.aws.amazon.com/general/latest/gr/glos-chap.html",
        hits=3, impressions=4, citations=1, accessed=T2, indexed=T1, ltc=T1,
        title="AWS Glossary - AWS Glossary"),
    row("http://docs.aws.amazon.com/general/latest/gr/glos-chap.html",
        hits=2, impressions=4, citations=0, accessed=T1, indexed=T1),
    row("https://docs.aws.amazon.com/vpc/latest/userguide/index.html",
        impressions=2),
]
m = plan_merges(rows)
check("one group found", len(m) == 1, extra=str(m))
g = m[0]
check("keeps the canonical https row",
      g["keep"] == "https://docs.aws.amazon.com/general/latest/gr/glos-chap.html")
check("drops the http variant",
      g["drop"] == ["http://docs.aws.amazon.com/general/latest/gr/glos-chap.html"])
check("metering summed", (g["merged"]["hits"], g["merged"]["impressions"],
                          g["merged"]["citations"]) == (5, 8, 1), extra=str(g["merged"]))
check("newest timestamps win",
      g["merged"]["last_accessed_at"] == T2 and g["merged"]["last_indexed_at"] == T1)
check("title carried over", g["merged"]["title"] == "AWS Glossary - AWS Glossary")

# ── variant chosen by usage when neither url is the canonical form ──────────
rows = [
    row("https://a.example/p", hits=10, title="P"),
    row("https://a.example/p?icmpid=nav", hits=2),   # tracking-param variant
    row("https://a.example/q", hits=1),
]
m = plan_merges(rows)
check("variant pair grouped", len(m) == 1 and m[0]["canonical"] == "https://a.example/p")
check("keeps the higher-usage row", m[0]["keep"] == "https://a.example/p")
check("singleton untouched", all("q" not in g["drop"] for g in m))

# ── hottest tier wins ────────────────────────────────────────────────────────
rows = [
    row("https://a.example/p", tier="cold", title="P"),
    row("https://a.example/p#frag", tier="warm", ltc=T1),
]
m = plan_merges(rows)
check("hottest tier in the group wins", m[0]["merged"]["tier"] == "warm")
check("tier change follows the tier source", m[0]["merged"]["last_tier_change"] == T1)

# ── separate sites never merge ───────────────────────────────────────────────
rows = [
    row("https://a.example/p", site_id=1),
    row("http://a.example/p", site_id=2),
]
check("different sites stay separate", plan_merges(rows) == [])

# ── idempotence: the merged output replans to nothing ────────────────────────
rows = [
    row("https://a.example/p", hits=3, impressions=2, citations=1),
    row("http://a.example/p", hits=1, impressions=5, citations=0),
    row("https://a.example/q"),
]
first = plan_merges(rows)
after = [
    row("https://a.example/p", hits=4, impressions=7, citations=1,
        title="P"),                       # what apply() would have written
    row("https://a.example/q"),
]
check("second run is a no-op", plan_merges(after) == [] and len(first) == 1)

# ── relabels: singleton rows with non-canonical URLs ─────────────────────────
rows = [
    row("https://docs.aws.amazon.com/vpc/?icmpid=docs_homepage_featuredsvcs",
        impressions=2),
    row("https://a.example/1"),                        # already canonical
    row("http://a.example/2"),                         # singleton, http scheme
]
r = plan_relabels(rows)
check("icmpid row relabeled",
      (1, "https://docs.aws.amazon.com/vpc/?icmpid=docs_homepage_featuredsvcs",
       "https://docs.aws.amazon.com/vpc/") in r)
check("http scheme row relabeled", (1, "http://a.example/2",
                                    "https://a.example/2") in r)
check("canonical row untouched",
      all(old != "https://a.example/1" for _s, old, _n in r))
check("relabeled output replans to nothing",
      plan_relabels([row("https://docs.aws.amazon.com/vpc/"),
                     row("https://a.example/1"), row("https://a.example/2")]) == [])
check("group members never relabeled",
      plan_relabels([row("http://a.example/2"), row("https://a.example/2")]) == [])
check("relabel + merge agree on the same table",
      plan_relabels(rows) and not plan_merges(rows))

print("\nall dedupe planning tests passed")
