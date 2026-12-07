#!/usr/bin/env python3
"""tierctl — watch and steer the partner content tiering (docs/tiering.md).

Calls the exact same shared/tiers.py + crawler/tierbot.py code the bot
uses, so what you see is what will happen.

Usage (from anywhere; needs DATABASE_URL, crawler side):
    python3 cli/tierctl.py status [--partner DOMAIN]
    python3 cli/tierctl.py explain URL            # (alias: heat) why a page is where it is
    python3 cli/tierctl.py dry-run [--partner DOMAIN] [--full]
    python3 cli/tierctl.py transitions [--since 24h]
    python3 cli/tierctl.py metrics [--partner DOMAIN] [--since 30d]
    python3 cli/tierctl.py config [DOMAIN]        # effective tiering parameters
    python3 cli/tierctl.py promote URL [--tier hot|warm]   # default hot (live fetch)
    python3 cli/tierctl.py demote URL [--tier warm|cold]   # default one step down
    python3 cli/tierctl.py restore URL            # alias: promote --tier hot
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

TIERS = ("hot", "warm", "cold")
# ~KB per page per tier (estimates for status output, see docs/tiering.md):
# hot = every chunk vector + chunk text; warm = one summary vector + text;
# cold = the keyword row only (title, description, keywords).
TIER_KB = {"hot": 9.0, "warm": 3.5, "cold": 0.6}


def _db():
    try:
        from crawler.db import PageStat, Partner, SessionLocal, Site, TierEvent
    except KeyError:
        sys.exit("DATABASE_URL is not set (tierctl runs on the crawler side)")
    except ModuleNotFoundError as e:
        sys.exit(f"missing dependency {e.name!r} — run tierctl inside the crawler "
                 f"environment (deps from crawler/requirements.txt)")
    return PageStat, Site, Partner, SessionLocal, TierEvent


def _parse_since(s: str) -> float:
    """'24h' / '7d' / '90m' -> hours."""
    unit = s[-1].lower()
    val = float(s[:-1])
    return val * {"h": 1.0, "d": 24.0, "m": 1 / 60.0}.get(unit, 1.0)


def _tier(v) -> str:
    from shared.tiers import parse_tier
    return parse_tier(v).value


def _human_kb(kb: float) -> str:
    if kb >= 1024 * 1024:
        return f"{kb / 1024 / 1024:.1f} GB"
    if kb >= 1024:
        return f"{kb / 1024:.1f} MB"
    return f"{kb:.0f} KB"


def _human_hours(h: float | None) -> str:
    if h is None:
        return "-"
    return f"{h / 24:.1f}d" if h >= 48 else f"{h:.1f}h"


def _median(vals: list[float]) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def cmd_config(args):
    """Effective tiering parameters and where each one comes from.
    No argument: the file's defaults block + declared partner blocks.
    With a domain: the effective per-partner config, per-parameter provenance
    (file partner block > DB column > file defaults) and any DB/file drift."""
    from shared.tiers import TierConfig, load_tiers_file, tier_config_for
    tf = load_tiers_file()
    print(f"config file:      {tf.path}")
    names = list(TierConfig.model_fields)
    if not args.partner:
        defaults = TierConfig(**tf.defaults_raw)
        print("\neffective defaults (every partner):")
        for k in names:
            print(f"  {k:<20} {getattr(defaults, k)}")
        declared = sorted(tf.partners)
        print(f"\ndeclared partner blocks: {', '.join(declared) if declared else '(none — all partners use defaults)'}")
        return
    _, _, Partner, SessionLocal, _ = _db()
    db = SessionLocal()
    partner = db.query(Partner).filter(Partner.domain == args.partner).first()
    db.close()
    if not partner:
        sys.exit(f"no partner for domain {args.partner!r}")
    eff = tier_config_for(partner, tf)
    block = tf.partners.get(args.partner, {})
    dbcfg = partner.tier_config or {}
    print(f"\npartner {args.partner} — effective config:")
    for k in names:
        if k in block:
            src = "file: partner block"
        elif k in dbcfg:
            src = "db: partners.tier_config"
        else:
            src = "file: defaults"
        print(f"  {k:<20} {str(getattr(eff, k)):<10} [{src}]")
    for k in dbcfg:
        if k in block and dbcfg[k] != block[k]:
            print(f"  drift: {k} — db says {dbcfg[k]}, file says {block[k]} (file wins)")
    if partner.tier_config and not block:
        print("  note: this partner has no file block; its DB overrides apply "
              "until a block is declared in the file")


def cmd_status(args):
    PageStat, Site, Partner, SessionLocal, _ = _db()
    db = SessionLocal()
    q = db.query(PageStat.tier, Site.domain).join(Site, Site.id == PageStat.site_id)
    if args.partner:
        q = q.filter(Site.domain == args.partner)
    rows = q.all()
    partner_domains = {d for (d,) in db.query(Partner.domain).all()}
    db.close()
    per_site: dict[str, dict] = {}
    for tier, dom in rows:
        d = per_site.setdefault(dom, {t: 0 for t in TIERS})
        d[_tier(tier)] += 1
    print(f"{'domain':<40} {'partner':<8} {'hot':>6} {'warm':>6} {'cold':>6} {'est. KB':>10}")
    total_kb = 0.0
    for dom in sorted(per_site):
        d = per_site[dom]
        kb = sum(d[t] * TIER_KB[t] for t in TIERS)
        total_kb += kb
        mark = "yes" if dom in partner_domains else "-"
        print(f"{dom:<40} {mark:<8} {d['hot']:>6} {d['warm']:>6} {d['cold']:>6} {kb:>10.0f}")
    print(f"{'TOTAL':<40} {'':<8} {'':>6} {'':>6} {'':>6} {total_kb:>10.0f}")
    if not rows:
        print("(no pages yet)")


def cmd_explain(args):
    PageStat, Site, Partner, SessionLocal, _ = _db()
    from datetime import datetime, timezone
    from shared.tiers import as_utc, idle_days, parse_tier, target_tier, tier_config_for
    now = datetime.now(timezone.utc)
    db = SessionLocal()
    ps = db.get(PageStat, args.url)
    if not ps:
        sys.exit(f"no page_stats row for {args.url}")
    partner = db.query(Partner).filter(Partner.site_id == ps.site_id).first()
    db.close()
    cfg = tier_config_for(partner)
    idle = idle_days(ps.last_accessed_at, ps.last_indexed_at, now)
    target, reason = target_tier(parse_tier(ps.tier), cfg, last_accessed_at=ps.last_accessed_at,
                                 last_indexed_at=ps.last_indexed_at,
                                 last_tier_change=ps.last_tier_change, now=now)
    print(f"url:              {args.url}")
    print(f"partner:          {partner.domain if partner else '- (not tiered)'}")
    print(f"tier (current):   {_tier(ps.tier)}")
    print(f"clicks:           {ps.hits}    citations: {ps.citations}    impressions: {ps.impressions}")
    print(f"last accessed:    {as_utc(ps.last_accessed_at) or 'never'}")
    print(f"last indexed:     {as_utc(ps.last_indexed_at) or '-'}")
    print(f"last tier change: {as_utc(ps.last_tier_change) or '-'}")
    print(f"idle:             {f'{idle:.1f}d' if idle is not None else '-'}"
          f"   (warm after {cfg.warm_after_days:g}d, cold after {cfg.cold_after_days:g}d)")
    print(f"keyword row:      title={'yes' if ps.title else 'no'}  "
          f"description={'yes' if ps.description else 'no'}  "
          f"keywords={len((ps.keywords or '').split())} terms")
    print(f"expected tier:    {target.value}  ({reason})")


def cmd_dry_run(args):
    PageStat, Site, Partner, SessionLocal, _ = _db()
    from crawler.tierbot import plan_pass
    from shared.tiers import parse_tier
    db = SessionLocal()
    # default: the candidate rows the bot's next pass will actually evaluate;
    # --full: every partner page (the full reconciliation-sweep row set)
    plan = plan_pass(db, partner_domain=args.partner, full=args.full)
    db.close()
    planned = [(parse_tier(ps.tier).value, t.value, why, site.domain, ps.url)
               for ps, site, _, t, why in plan if t is not parse_tier(ps.tier)]
    for cur, tgt, why, dom, url in sorted(planned):
        print(f"{cur:>4} -> {tgt:<4}  {dom}  {url}  ({why})")
    scope = ("partner pages" if args.full
             else "candidate rows (what the bot's next pass will evaluate)")
    print(f"\n{len(planned)} planned transition(s) out of {len(plan)} {scope}; "
          f"nothing was applied.")


def cmd_transitions(args):
    PageStat, Site, Partner, SessionLocal, TierEvent = _db()
    from datetime import datetime, timedelta, timezone
    db = SessionLocal()
    since = datetime.now(timezone.utc) - timedelta(hours=_parse_since(args.since))
    rows = db.query(TierEvent, Site).join(Site, Site.id == TierEvent.site_id) \
        .filter(TierEvent.ts >= since).order_by(TierEvent.ts.desc()).all()
    db.close()
    for ev, site in rows:
        frm = _tier(ev.from_tier) if ev.from_tier else "-"
        to = _tier(ev.to_tier) if ev.to_tier else "-"
        print(f"{ev.ts:%Y-%m-%d %H:%M} UTC  {ev.kind:<8} {frm:>4} -> {to:<4}  {ev.via:<6} "
              f"{site.domain:<30} {ev.url}")
    if not rows:
        print(f"(no tier events in the last {args.since})")


def cmd_metrics(args):
    """Pages + est. storage per tier per partner (page_stats), transition
    rate and time-to-recall (tier_events within --since), cold depth."""
    PageStat, Site, Partner, SessionLocal, TierEvent = _db()
    from datetime import datetime, timedelta, timezone
    from shared.tiers import as_utc
    now = datetime.now(timezone.utc)
    window_h = _parse_since(args.since)
    since = now - timedelta(hours=window_h)

    db = SessionLocal()
    q = (db.query(Partner.domain, PageStat.tier, PageStat.last_tier_change)
         .join(Site, Site.id == PageStat.site_id)
         .join(Partner, Partner.site_id == Site.id)
         .filter(Partner.enabled.is_(True)))
    if args.partner:
        q = q.filter(Partner.domain == args.partner)
    by_partner: dict[str, dict] = {}
    totals = {t: 0 for t in TIERS}
    cold_ages = []
    for domain, tier, changed in q.all():
        t = _tier(tier)
        c = by_partner.setdefault(domain, {x: 0 for x in TIERS})
        c[t] += 1
        totals[t] += 1
        changed_at = as_utc(changed)
        if t == "cold" and changed_at is not None:
            cold_ages.append((now - changed_at).total_seconds() / 3600.0)

    eq = db.query(TierEvent, Site).join(Site, Site.id == TierEvent.site_id) \
        .filter(TierEvent.ts >= since).order_by(TierEvent.ts)
    if args.partner:
        eq = eq.join(Partner, Partner.site_id == Site.id).filter(Partner.domain == args.partner)
    events = [ev for ev, _site in eq.all()]
    db.close()

    name_w = max([len(d) for d in by_partner] + [len("TOTAL")])
    print(f"pages per tier (current, {args.partner or 'all partners'}):")
    print(f"  {'partner':<{name_w}}  " + "  ".join(f"{t:>5}" for t in TIERS)
          + f"  {'total':>6}  est. storage")
    for domain in sorted(by_partner):
        c = by_partner[domain]
        kb = sum(c[t] * TIER_KB[t] for t in TIERS)
        print(f"  {domain:<{name_w}}  " + "  ".join(f"{c[t]:>5}" for t in TIERS)
              + f"  {sum(c.values()):>6}  {_human_kb(kb)}")
    if by_partner:
        kb_all = sum(totals[t] * TIER_KB[t] for t in TIERS)
        print(f"  {'TOTAL':<{name_w}}  " + "  ".join(f"{totals[t]:>5}" for t in TIERS)
              + f"  {sum(totals.values()):>6}  {_human_kb(kb_all)}")
    else:
        print("  (no partner pages)")

    print("\nstorage per tier (current):")
    for t in TIERS:
        print(f"  {t:<4}  {totals[t]:>5} pages  {_human_kb(totals[t] * TIER_KB[t])}")

    print(f"\ntransitions (last {args.since}, tier_events):")
    by_kind: dict[str, dict] = {}
    for ev in events:
        b = by_kind.setdefault(ev.kind, {"auto": 0, "manual": 0})
        b[ev.via if ev.via in b else "auto"] += 1
    if by_kind:
        for kind in ("demote", "promote", "archive", "gone"):
            if kind in by_kind:
                b = by_kind[kind]
                note = {"archive": "  (at ingest, straight to cold)",
                        "gone": "  (removed upstream, dropped)"}.get(kind, "")
                print(f"  {kind:<8} {sum(b.values()):>5}   (auto {b['auto']}, "
                      f"manual {b['manual']}){note}")
        print(f"  rate:     {len(events) / (window_h / 24.0):.1f} events/day")
    else:
        print("  (no events in window)")

    print(f"\nrecall from cold (last {args.since}, time spent cold before an access promoted it):")
    lat = sorted(ev.dwell_hours for ev in events
                 if ev.kind == "promote" and ev.from_tier and _tier(ev.from_tier) == "cold"
                 and ev.dwell_hours is not None)
    if lat:
        print(f"  n={len(lat)}  min {_human_hours(lat[0])}  "
              f"median {_human_hours(_median(lat))}  max {_human_hours(lat[-1])}")
    else:
        print("  (no promotions from cold in window)")

    print("\ncold (current):")
    if totals["cold"]:
        cold_ages.sort()
        ages = (f", median time cold {_human_hours(_median(cold_ages))}, "
                f"longest {_human_hours(cold_ages[-1])}") if cold_ages else ""
        print(f"  {totals['cold']} cold pages{ages}")
    else:
        print("  (no cold pages)")


def _move(args, direction: str):
    """Manual move: the operator's call (ignores the idle thresholds) through
    the bot's own pipeline — indexer message, page_stats, tier_events."""
    PageStat, Site, Partner, SessionLocal, _ = _db()
    from crawler.tierbot import transition_page
    from shared.messages import get_redis
    from shared.tiers import TIER_ORDER, Tier, parse_tier
    db = SessionLocal()
    ps = db.get(PageStat, args.url)
    if not ps:
        sys.exit(f"no page_stats row for {args.url}")
    site = db.get(Site, ps.site_id)
    partner = (db.query(Partner).filter(Partner.site_id == ps.site_id,
                                        Partner.enabled.is_(True)).first())
    if site is None or partner is None:
        sys.exit("no enabled partner for this page (tiering is partner-only)")
    cur = parse_tier(ps.tier)
    if args.tier:
        target = Tier(args.tier)
    elif direction == "demote":
        if cur is Tier.cold:
            sys.exit("already cold")
        target = TIER_ORDER[TIER_ORDER.index(cur) + 1]
    else:
        target = Tier.hot
    if target is cur:
        sys.exit(f"already {cur.value}")
    result = transition_page(db=db, r=get_redis(), ps=ps, site=site, partner=partner,
                             to_tier=target, via="manual")
    db.close()
    final = {"fetch_failed": cur.value, "gone": "(dropped)"}.get(result, target.value)
    print(f"{direction} {args.url}: {result}, now {final}")


def main():
    ap = argparse.ArgumentParser(description="watch and steer partner content tiering")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("status", help="tier distribution + est. storage per site")
    p.add_argument("--partner", help="filter by partner/site domain")
    p.set_defaults(fn=cmd_status)

    for name in ("explain", "heat"):
        p = sub.add_parser(name, help="why one URL is in its tier, and where it is headed")
        p.add_argument("url")
        p.set_defaults(fn=cmd_explain)

    p = sub.add_parser("dry-run", help="planned transitions, apply nothing")
    p.add_argument("--partner", help="filter by partner/site domain")
    p.add_argument("--full", action="store_true",
                   help="plan every partner page (default: the candidate rows the "
                        "bot's next pass will evaluate)")
    p.set_defaults(fn=cmd_dry_run)

    p = sub.add_parser("transitions", help="recent tier events (tier_events log)")
    p.add_argument("--since", default="24h", help="window: 90m / 24h / 7d (default 24h)")
    p.set_defaults(fn=cmd_transitions)

    p = sub.add_parser("metrics", help="pages/storage per tier, transition rate, recall")
    p.add_argument("--partner", help="filter by partner domain")
    p.add_argument("--since", default="30d", help="window for event metrics (default 30d)")
    p.set_defaults(fn=cmd_metrics)

    p = sub.add_parser("config", help="effective tiering parameters + provenance")
    p.add_argument("partner", nargs="?", help="partner domain (omit for file defaults)")
    p.set_defaults(fn=cmd_config)

    p = sub.add_parser("promote", help="manual promote (default hot; live fetch)")
    p.add_argument("url")
    p.add_argument("--tier", choices=["hot", "warm"], default=None)
    p.set_defaults(fn=lambda a: _move(a, "promote"))

    p = sub.add_parser("demote", help="manual demote (default one step down)")
    p.add_argument("url")
    p.add_argument("--tier", choices=["warm", "cold"], default=None)
    p.set_defaults(fn=lambda a: _move(a, "demote"))

    p = sub.add_parser("restore", help="alias: promote --tier hot")
    p.add_argument("url")
    p.set_defaults(fn=lambda a: _move(argparse.Namespace(url=a.url, tier="hot"), "promote"))

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
