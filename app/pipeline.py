"""Orchestrates the full run: sheet -> resolve -> prices -> value -> news,
then batched AI analysis -> score -> LLM order sizing -> save."""
import logging
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests
import yfinance as yf

from . import ai, alerts_export, calendar_data, db, news, portfolio, prices, resolver, scoring, sentiment, sheets
from .config import APPS_SCRIPT_URL, CFG

log = logging.getLogger(__name__)
BKK = ZoneInfo("Asia/Bangkok")


def _refresh_sheet_prices():
    """Hit the sheet's Apps Script web app so updateMINTprices() runs and the
    Current Price / Current Value columns are fresh before we read them."""
    if not APPS_SCRIPT_URL:
        return
    try:
        r = requests.get(APPS_SCRIPT_URL, timeout=120, allow_redirects=True)
        log.info("Apps Script price refresh: HTTP %s", r.status_code)
        time.sleep(3)  # let the sheet finish recalculating
    except Exception as e:
        log.warning("Apps Script price refresh failed: %s", e)


def run_pipeline() -> dict:
    started = time.time()
    log.info("pipeline start")

    _refresh_sheet_prices()
    rows = sheets.read_growth() + sheets.read_dividend()
    fng = sentiment.fetch_fng()

    # Phase 1: per-name market data + news (no AI yet).
    results = []
    for row in rows:
        try:
            results.append(_process(row))
        except Exception as e:
            log.exception("failed on %s: %s", row["dr_code"], e)

    # Calendar events ride along on each row; take them off before saving.
    now = datetime.now(BKK)
    events, fresh = [], {}
    for r in results:
        events += r.pop("_events", [])
        fresh.setdefault(r["dr_code"], set()).update(r.pop("_fresh", set()))
    events = _combine_events(events, results)

    # Phase 2: batched AI analysis (a handful of Gemini calls, not one per name).
    analyses = ai.analyze_batch(results)
    for r in results:
        a = analyses.get(f"{r['book']}:{r['dr_code']}") or ai.fallback(r.get("chg_1d"))
        r["why_moved"] = a["why_moved"]
        r["so_what"] = a["so_what"]
        r["news_sentiment"] = a["sentiment"]
        r["scores"] = scoring.composite(r, fng["score"])

    results.sort(key=lambda r: r["scores"]["composite"], reverse=True)

    # Phase 3: LLM sizes the orders and explains them in one call
    # (rule-based amount + explanation otherwise).
    llm_amounts = ai.decide_amounts(results)
    for r in results:
        d = llm_amounts.get(f"{r['book']}:{r['dr_code']}")
        if d is not None:
            r["scores"]["act_thb"] = _cap_amount(d["amount"], r.get("buy_sell_thb"))
            r["scores"]["act_source"] = "llm"
            r["scores"]["act_price"] = _sane_price(d.get("limit_price"), r.get("price"))
        else:
            r["scores"]["act_source"] = "rule"
        r["scores"]["act_reason"] = (d or {}).get("reason") or scoring.reason_for(r)

    # Phase 4: "today's brief" — one call ranking the most important news.
    # Stories an earlier brief already showed are left out, so each brief is
    # only what's new; the big ones stay findable on the calendar.
    macro = news.fetch_macro_news() if CFG["news_brief"]["include_macro"] else []
    brief = ai.daily_brief(results, macro, seen_keys=db.shown_keys(),
                           recent=db.recent_shown((now - timedelta(days=3)).isoformat()))
    if brief:
        _attach_brief_actions(brief, results)
        db.mark_shown([{"key": it["key"], "headline": it["headline"]}
                       for it in brief["items"] if it.get("key")], now.isoformat())
        events += calendar_data.news_events(brief["items"], now)
    _save_events(events, fresh, now.date().isoformat())

    # Phase 5: Growth / Dividend tabs. Never allowed to stop the brief.
    try:
        port = portfolio.build(results, now.date())
    except Exception as e:
        log.exception("portfolio tabs failed")
        port = {"growth": {"error": str(e)}, "dividend": {"error": str(e)}}

    payload = {
        "brief": brief,
        "portfolio": port,
        "run_at": now.isoformat(),
        "run_at_display": now.strftime("%d %b %Y %H:%M"),
        "fng": fng,
        "rows": results,
        "duration_s": round(time.time() - started, 1),
    }
    prev = db.latest_run()
    run_id = db.save_run(payload)

    # Phase 6: alert data for the scheduled Claude task. Never stops the run.
    try:
        lo, hi = alerts_export.window(now.date())
        alerts_export.push(alerts_export.build_rows(payload, prev, db.events_between(lo, hi)))
    except Exception:
        log.exception("alerts export failed")
    log.info("pipeline done: run %s, %d names, %.0fs", run_id, len(results),
             payload["duration_s"])
    return payload


def _combine_events(events: list[dict], results: list[dict]) -> list[dict]:
    """One event per id. A Thai name held in both books yields the same XD
    twice; its estimated cash must use the shares from both books."""
    shares: dict[str, float] = {}
    for r in results:
        if r.get("is_thai") and r.get("current_shares"):
            shares[r["dr_code"]] = shares.get(r["dr_code"], 0) + r["current_shares"]
    by_id = {e["id"]: e for e in events}
    for e in by_id.values():
        if e["kind"] in ("xd", "pay") and e.get("dps") is not None and shares.get(e["code"]):
            e["est_cash"] = round(e["dps"] * shares[e["code"]], 0)
    return list(by_id.values())


def _save_events(events: list[dict], fresh: dict[str, set], today: str) -> None:
    """Store calendar events; for each stock whose earnings / dividend dates
    were really fetched, drop future dates Yahoo no longer lists."""
    db.upsert_events(events)
    for code, kinds in fresh.items():
        for kind in kinds:
            keep = {e["id"] for e in events if e["code"] == code and e["kind"] == kind}
            db.prune_upcoming(kind, code, today, keep)
    log.info("calendar: %d events stored", len(events))


def _attach_brief_actions(brief: dict, results: list[dict]) -> None:
    """Enrich each brief item with the concrete pending action per ticker
    (label, today's THB amount, limit price) pulled from the scored rows."""
    for it in brief.get("items", []):
        actions = []
        for code in it.get("tickers", []):
            for r in results:
                if r["dr_code"] == code:
                    s = r["scores"]
                    actions.append({
                        "code": code,
                        "book": r["book"],
                        "label": s["label"],
                        "act_thb": s.get("act_thb"),
                        "act_price": s.get("act_price"),
                        "currency": r.get("currency"),
                    })
        it["actions"] = actions


def _sane_price(limit: float | None, current: float | None) -> float | None:
    """Keep the LLM's limit price only if it's within 15% of the live price."""
    if not limit or not current:
        return None
    if abs(limit - current) / current > 0.15:
        return None
    return round(limit, 2)


def _cap_amount(amt: float, gap: float | None) -> float | None:
    """Sanity-cap the LLM's order size at 1.5x the gap to target and round
    to hundreds; tiny/zero -> None (no chip shown)."""
    if gap:
        limit = abs(gap) * 1.5
        amt = max(-limit, min(limit, amt))
    amt = round(amt, -2)
    return amt or None


def _process(row: dict) -> dict:
    ident = resolver.resolve(row["dr_code"], thai=row.get("is_thai", False))
    ticker, company = ident["real_ticker"], ident["company_name"]
    log.info("processing %s -> %s (%s)", row["dr_code"], ticker, company)

    t = yf.Ticker(ticker)
    hist = prices.history(t)
    px = prices.fetch_prices(ticker, t=t, hist=hist)
    val = valuation_safe(ticker, px)
    headlines = news.fetch_news(company, is_thai=row.get("is_thai", False),
                                symbol=row["dr_code"] if row.get("is_thai") else None)
    events, fresh = calendar_data.collect(row, t, hist, datetime.now(BKK).date())
    return {**row, **ident, **px, **val, "news": headlines,
            "_events": events, "_fresh": fresh}


def valuation_safe(ticker: str, px: dict) -> dict:
    from . import valuation
    try:
        return valuation.fetch_valuation(ticker, px)
    except Exception as e:
        log.warning("valuation failed for %s: %s", ticker, e)
        return {"dcf_value": None, "undervalued_pct": None, "value_basis": "error"}
