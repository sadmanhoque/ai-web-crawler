#!/usr/bin/env python3
"""Standalone tests for the keyword leg (search/keyword.py) and the keyword
rows it searches (shared/keywords.py). No network, no redis — one SQLite DB
(the Python scoring path; Postgres uses the same weights via FTS):

    python3 tests/test_keyword.py
"""
import os
import sys
import tempfile

_DB = tempfile.mktemp(suffix=".db")
if os.path.exists(_DB):
    os.remove(_DB)
os.environ["DATABASE_URL"] = f"sqlite:///{_DB}"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from crawler.db import Base, PageStat, Partner, SessionLocal, Site, engine
from shared.keywords import extract_keywords, keyword_row, make_description, url_terms
from shared.messages import Section

Base.metadata.create_all(engine)
from search.keyword import keyword_search


def check(name, cond, extra=None):
    assert cond, f"FAIL: {name} {'' if cond else extra}"
    print(f"ok  {name}")


# --- keyword rows ------------------------------------------------------------
kw = extract_keywords(title="Horizontal Pod Autoscaling in Kubernetes",
                      headings=["How the HPA works", "Scaling on custom metrics"],
                      text=("The horizontal pod autoscaler adjusts replicas. " * 5)
                      + "It reads metrics from the metrics server. node.js and c++ apps too.",
                      url="https://docs.example.com/guides/pod-autoscaling")
terms = kw.split()
check("title terms rank first", terms[:3] and {"horizontal", "pod", "autoscaling"} <= set(terms[:6]), kw)
check("stopwords dropped", not ({"the", "and", "how", "in"} & set(terms)), kw)
check("technical tokens kept intact", "node.js" in terms and "c++" in terms, kw)
check("url path words contribute", "guides" in terms, kw)
check("recurring phrase kept as a bigram", "horizontal pod" in kw or "pod autoscaler" in kw, kw)
check("url_terms drops the TLD and splits the path",
      url_terms("https://www.docs.example.com/a/kube-dns") == ["docs", "example", "kube", "dns"],
      url_terms("https://www.docs.example.com/a/kube-dns"))
check("description prefers a real meta description",
      make_description("A meta description that is clearly long enough.", "body") ==
      "A meta description that is clearly long enough.")
long = make_description("", "word " * 200)
check("description falls back to the body, cut on a word", long.endswith("…") and len(long) <= 302, long)
row = keyword_row(url="https://x.test/a", title="T",
                  sections=[Section(heading="Introduction", heading_tag="h1", text="alpha beta gamma"),
                            Section(heading="Deep dive", heading_tag="h2", text="delta")])
check("keyword_row from sections", "deep" in row["keywords"] and row["description"].startswith("alpha"),
      row)

# --- the leg -----------------------------------------------------------------
db = SessionLocal()
site = Site(domain="p.test", start_url="https://p.test/", profile="docs", interval_hours=24)
other = Site(domain="n.test", start_url="https://n.test/", interval_hours=24)
db.add_all([site, other])
db.flush()
db.add(Partner(domain="p.test", profile="docs", site_id=site.id, feed_type="crawl"))
db.add_all([
    PageStat(url="https://p.test/scheduling-guide", site_id=site.id, tier="hot", hits=5,
             title="Kubernetes scheduling guide", description="How the scheduler places pods",
             keywords="kubernetes scheduling scheduler pods nodes"),
    PageStat(url="https://p.test/hpa", site_id=site.id, tier="warm", hits=1,
             title="Horizontal pod autoscaling", description="Scale replicas on CPU",
             keywords="autoscaling hpa replicas kubernetes metrics"),
    PageStat(url="https://p.test/2018/pod-security", site_id=site.id, tier="cold",
             title="Pod security policies", description="Deprecated pod security policies",
             keywords="pod security policies psp admission kubernetes"),
    PageStat(url="https://p.test/legacy", site_id=site.id, tier="t3",          # pre-migration code
             title="Legacy kubernetes networking", keywords=None),
    PageStat(url="https://n.test/kubernetes-in-practice", site_id=other.id, tier="hot", hits=9,
             title="Kubernetes in practice"),                                   # non-partner
])
db.commit()
db.close()

res = keyword_search("kubernetes")
urls = [r["url"] for r in res]
check("finds pages in EVERY tier (hot, warm, cold)",
      {"hot", "warm", "cold"} <= {r["tier"] for r in res}, res)
check("cold page is found even though it has no vectors",
      "https://p.test/2018/pod-security" in urls, urls)
check("legacy t3 code reported as cold", next(r for r in res if r["url"].endswith("/legacy"))["tier"]
      == "cold", res)
check("title match outranks keyword-only match",
      urls.index("https://p.test/scheduling-guide") < urls.index("https://p.test/hpa"), urls)
check("result carries snippet, domain and partner collection",
      next(r for r in res if r["url"].endswith("/hpa"))["snippet"] == "Scale replicas on CPU"
      and res[0]["domain"] in ("p.test", "n.test")
      and next(r for r in res if r["url"].endswith("/hpa"))["collection"] == "docs", res)
check("more matched terms rank higher",
      keyword_search("pod security policies")[0]["url"] == "https://p.test/2018/pod-security")
check("url words match", keyword_search("scheduling")[0]["url"] == "https://p.test/scheduling-guide")
check("partner filter", all(r["domain"] == "p.test" for r in keyword_search("kubernetes", partner="p.test")))
check("no match -> empty", keyword_search("zzzqqq") == [])
check("stopword-only query -> empty", keyword_search("the and of") == [])
check("limit respected", len(keyword_search("kubernetes", limit=2)) == 2)

os.remove(_DB)
print("\nkeyword tests passed")
