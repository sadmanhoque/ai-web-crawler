#!/usr/bin/env python3
"""Standalone tests for the indexer's tier handlers (indexer/app.py) against
an in-memory fake Qdrant — no Qdrant, no Redis, no model downloads:

    python3 tests/test_indexer_tiers.py
"""
import os
import sys

os.environ["WARM_SUMMARY"] = "extractive"           # no Ollama call
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from indexer import app as idx
from indexer import qdrant_ops
from shared.messages import DemoteMsg, PageMsg, PromoteMsg, RetierMsg, Section


class Pt:
    def __init__(self, id, payload):
        self.id, self.payload = id, payload


class FakeQdrant:
    def __init__(self):
        self.points: dict[str, dict] = {}            # id -> payload

    @staticmethod
    def _url(flt):
        return flt.must[0].match.value

    def collection_exists(self, name):
        return True

    def upsert(self, collection, points):
        for p in points:
            self.points[str(p.id)] = p.payload

    def scroll(self, collection, scroll_filter=None, limit=256, offset=None, **kw):
        url = self._url(scroll_filter)
        hits = [Pt(i, p) for i, p in self.points.items() if p["metadata"]["source_url"] == url]
        return hits, None

    def count(self, collection, count_filter=None, exact=True):
        return type("C", (), {"count": len(self.scroll(collection, count_filter)[0])})()

    def delete(self, collection, points_selector=None, **kw):
        assert points_selector is not None
        url = self._url(points_selector.filter)
        self.points = {i: p for i, p in self.points.items()
                       if p["metadata"]["source_url"] != url}

    def of(self, url):
        return [p for p in self.points.values() if p["metadata"]["source_url"] == url]


fake = FakeQdrant()
qdrant_ops.client = fake
idx.client = fake
idx.ensure_collection = lambda name, prof: None
idx.embed = lambda model, texts: [[0.0] * 4 for _ in texts]


def check(name, cond, extra=None):
    assert cond, f"FAIL: {name} {'' if cond else extra}"
    print(f"ok  {name}")


URL = "https://p.test/guide"
SECS = [Section(heading=f"Part {i}", heading_tag="h2",
                text=f"Part {i} explains topic {i} in depth. " + "Filler sentence here. " * 120)
        for i in range(4)]
base = {"site_id": 1, "domain": "p.test", "profile": "docs", "collection": "docs",
        "url": URL, "title": "Guide"}


def mk(cls, **kw):
    """Message with the shared fields, validated like a stream event."""
    return cls.model_validate({**base, **kw})


class R:                                              # handle_page's redis bookkeeping
    def hincrby(self, *a): pass
    def expire(self, *a): pass
    def hgetall(self, *a): return {}
    def hsetnx(self, *a): return False


idx.handle_page(R(), mk(PageMsg, crawl_id="feed:1:aa", depth="full", sections=SECS))
hot = fake.of(URL)
check("feed page indexed hot, chunk order recorded",
      len(hot) > 4 and all(p["metadata"]["tier"] == "hot" for p in hot)
      and {"section_index", "chunk_index"} <= set(hot[0]["metadata"]), len(hot))

idx.handle_page(R(), mk(PageMsg, crawl_id="feed:1:bb", depth="full", sections=SECS[:1]))
check("re-indexed (shorter) feed page leaves no stale chunks",
      0 < len(fake.of(URL)) < len(hot), len(fake.of(URL)))
idx.handle_page(R(), mk(PageMsg, crawl_id="feed:1:cc", depth="full", sections=SECS))

idx.handle_retier(None, mk(RetierMsg, fallback_text="Guide. fallback"))
warm = fake.of(URL)
check("retier: hot chunks replaced by ONE warm summary point",
      len(warm) == 1 and warm[0]["metadata"]["tier"] == "warm"
      and warm[0]["metadata"]["depth"] == "summary", warm)
check("summary covers every part of the page (topic sentence of each section)",
      all(f"topic {i}" in warm[0]["page_content"] for i in range(4)), warm[0]["page_content"][:300])

idx.handle_retier(None, mk(RetierMsg, fallback_text="Guide. fallback"))
check("retier is idempotent (already warm -> no-op)", fake.of(URL) == warm)

idx.handle_retier(None, mk(RetierMsg, fallback_text="Other. Its description",
                                     url="https://p.test/none"))
check("retier with no points embeds the fallback text",
      [p["page_content"] for p in fake.of("https://p.test/none")] == ["Other. Its description"])

idx.handle_demote(None, DemoteMsg(site_id=1, collection="docs", url=URL))
check("demote to cold removes every vector", fake.of(URL) == [])

idx.handle_promote(None, mk(PromoteMsg, to_tier="hot", sections=SECS))
check("promote back to hot re-embeds every section",
      len(fake.of(URL)) == len(hot) and all(p["metadata"]["tier"] == "hot" for p in fake.of(URL)))

idx.handle_promote(None, mk(PromoteMsg, to_tier="t0", sections=SECS[:1]))
check("legacy t0 code in an in-flight message is read as hot",
      all(p["metadata"]["tier"] == "hot" for p in fake.of(URL)))
try:
    idx.handle_promote(None, mk(PromoteMsg, to_tier="cold", sections=SECS))
    check("promote to cold rejected", False)
except ValueError:
    check("promote to cold rejected", True)

print("\nindexer tier tests passed")
