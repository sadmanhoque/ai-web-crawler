#!/usr/bin/env python3
"""Standalone tests for shared/urls.py — canonical page URLs.

    python3 tests/test_urls.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from shared.urls import canonical_url  # noqa: E402


def check(name, cond, extra=None):
    assert cond, f"FAIL: {name} {'' if cond else extra}"
    print(f"ok  {name}")


# scheme + host
check("http -> https",
      canonical_url("http://docs.aws.amazon.com/a/b.html") ==
      "https://docs.aws.amazon.com/a/b.html")
check("https unchanged",
      canonical_url("https://docs.aws.amazon.com/a/b.html") ==
      "https://docs.aws.amazon.com/a/b.html")
check("host lowercased",
      canonical_url("http://Docs.Example.COM/x") == "https://docs.example.com/x")

# fragment
check("fragment dropped",
      canonical_url("https://x.example/page#section-3") == "https://x.example/page")

# tracking params
check("icmpid dropped",
      canonical_url("https://docs.aws.amazon.com/vpc/?icmpid=docs_homepage_featuredsvcs") ==
      "https://docs.aws.amazon.com/vpc/")
check("utm_* dropped",
      canonical_url("https://x.example/p?utm_source=nl&utm_medium=email&id=7") ==
      "https://x.example/p?id=7")
check("content params kept, sorted",
      canonical_url("https://x.example/glossary?term=vpc&lang=en") ==
      "https://x.example/glossary?lang=en&term=vpc")
check("tracking match is case-insensitive",
      canonical_url("https://x.example/p?UTM_SOURCE=nl&q=1") == "https://x.example/p?q=1")
check("mixed tracking + content",
      canonical_url("https://x.example/p?ref_=nav&b=2&a=1") == "https://x.example/p?a=1&b=2")

# non-http untouched
check("local file path unchanged",
      canonical_url("/data/html/local.html") == "/data/html/local.html")
check("empty unchanged", canonical_url("") == "")
check("non-http scheme unchanged", canonical_url("ftp://x.example/a") == "ftp://x.example/a")

# the real-world pair from the dev DB: one page, two URLs -> one canonical
a = canonical_url("https://docs.aws.amazon.com/general/latest/gr/glos-chap.html")
b = canonical_url("http://docs.aws.amazon.com/general/latest/gr/glos-chap.html")
check("glossary http/https pair collapses", a == b)

print("\nall url tests passed")
