"""Export the alert data a scheduled Claude task reads after each run.

After the pipeline saves a run, one flat table goes to the "Brief alerts" tab
of the same Google Sheet, through a doPost() in the sheet's Apps Script web
app (the APPS_SCRIPT_URL that already refreshes prices). The tab is rewritten
whole on every run, so it always holds the latest run only.

Row types (column "type"):
  run    one row: run time, CNN Fear & Greed, url = the brief's own page
  stock  one per holding: label now and at the previous run, score, THB
         amount, price, 1D / 1W moves, % below the 52-week high, price line
  news   one per brief item; flag "very important" = the brief's strict
         calendar bar (guidance, M&A, CEO exit, 5%+ move ...); url = the
         source article
  event  earnings / XD / pay dates from 7 days back to 14 days ahead
"""
import logging
from datetime import date, timedelta

import requests

from .config import APPS_SCRIPT_URL, CFG

log = logging.getLogger(__name__)

TAB = "Brief alerts"
COLUMNS = ["type", "date", "code", "book", "ticker", "label", "prev_label",
           "score", "act_thb", "price", "currency", "chg_1d", "chg_1w",
           "off_high_pct", "price_line", "flag", "detail", "url"]


def _cell(v):
    """Sheet-safe value: None -> "", text that would parse as a formula is
    quoted so a headline can never run as one."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "yes" if v else ""
    if isinstance(v, (int, float)):
        return v
    s = str(v).replace("\n", " ").strip()
    return "'" + s if s[:1] in ("=", "+", "-", "@") else s


def _row(**kw) -> list:
    return [_cell(kw.get(c)) for c in COLUMNS]


def _price_line(ticker: str | None, price: float | None) -> str | None:
    """'above 600' / 'above 600 HIT' from config.yaml alerts.price_lines."""
    lines = (CFG.get("alerts") or {}).get("price_lines") or {}
    rule = lines.get((ticker or "").upper())
    if not rule:
        return None
    parts = []
    if rule.get("above") is not None:
        hit = price is not None and price >= rule["above"]
        parts.append(f"above {rule['above']}" + (" HIT" if hit else ""))
    if rule.get("below") is not None:
        hit = price is not None and price <= rule["below"]
        parts.append(f"below {rule['below']}" + (" HIT" if hit else ""))
    return "; ".join(parts) or None


def _event_detail(e: dict) -> str:
    bits = []
    if e["kind"] == "earnings":
        for key, name in (("timing", ""), ("eps_est", "EPS est "),
                          ("eps_actual", "EPS actual "), ("surprise_pct", "surprise % "),
                          ("move_pct", "move % ")):
            if e.get(key) is not None:
                bits.append(f"{name}{e[key]}")
    else:
        for key, name in (("dps", "per share "), ("est_cash", "est. cash THB "),
                          ("pay_date", "pay "), ("xd_date", "XD ")):
            if e.get(key) is not None:
                bits.append(f"{name}{e[key]}")
    return " · ".join(bits)


def build_rows(payload: dict, prev: dict | None, events: list[dict]) -> list[list]:
    """Pure: the whole tab (header first) from this run, the previous run and
    the stored calendar events."""
    prev_labels = {f"{r['book']}:{r['dr_code']}": (r.get("scores") or {}).get("label")
                   for r in (prev or {}).get("rows", [])}
    fng = payload.get("fng") or {}
    out = [COLUMNS, _row(type="run", date=payload.get("run_at"), score=fng.get("score"),
                         label=fng.get("label"), detail="CNN Fear & Greed",
                         url=(CFG.get("alerts") or {}).get("site_url"))]
    for r in payload.get("rows", []):
        s = r.get("scores") or {}
        out.append(_row(
            type="stock", code=r["dr_code"], book=r.get("book"), ticker=r.get("real_ticker"),
            label=s.get("label"), prev_label=prev_labels.get(f"{r['book']}:{r['dr_code']}"),
            score=s.get("composite"), act_thb=s.get("act_thb"), price=r.get("price"),
            currency=r.get("currency"), chg_1d=r.get("chg_1d"), chg_1w=r.get("chg_1w"),
            off_high_pct=r.get("off_high_pct"),
            price_line=_price_line(r.get("real_ticker"), r.get("price")),
            detail=r.get("why_moved")))
    for it in (payload.get("brief") or {}).get("items", []):
        out.append(_row(
            type="news", code="+".join(it.get("tickers") or []) or it.get("scope"),
            label=it.get("tag"), prev_label=it.get("implication"),
            flag="very important" if it.get("calendar") else it.get("urgency"),
            url=it.get("link"),
            detail=" | ".join(x for x in (it.get("headline"), it.get("why"),
                                          it.get("action")) if x)))
    for e in events:
        if e.get("kind") not in ("earnings", "xd", "pay"):
            continue
        out.append(_row(type="event", date=e["date"], code=e.get("code"), label=e["kind"],
                        flag=e.get("result"), detail=_event_detail(e)))
    return out


def window(today: date) -> tuple[str, str]:
    return ((today - timedelta(days=7)).isoformat(),
            (today + timedelta(days=14)).isoformat())


def push(rows: list[list]) -> bool:
    """POST the table to the Apps Script web app. Never raises.

    Apps Script runs doPost() on the POST itself, then answers 302 with the
    output on script.googleusercontent.com, which must be fetched with GET.
    Letting requests follow it can re-POST there (307/308) and get a 401, so
    the redirect is followed by hand."""
    if not APPS_SCRIPT_URL:
        log.info("alerts export skipped: no APPS_SCRIPT_URL")
        return False
    try:
        r = requests.post(APPS_SCRIPT_URL, json={"tab": TAB, "rows": rows},
                          timeout=120, allow_redirects=False)
        hops = [r.status_code]
        if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("Location"):
            r = requests.get(r.headers["Location"], timeout=60)
            hops.append(r.status_code)
        ok = r.ok and r.text.strip()[:10].lower() == "ok"
        log.info("alerts export: HTTP %s, %d rows, %s", "->".join(map(str, hops)),
                 len(rows), "ok" if ok else r.text[:120])
        return ok
    except Exception as e:
        log.warning("alerts export failed: %s", e)
        return False


def main() -> int:
    """Re-send the latest stored run without running the pipeline:
    python -m app.alerts_export"""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from . import db
    logging.basicConfig(level=logging.INFO)
    runs = db.run_history(limit=2)
    if not runs:
        print("no run in DB", flush=True)
        return 1
    with db._conn() as c:
        data = [c.execute("SELECT data FROM runs WHERE id=?", (r["id"],)).fetchone()["data"]
                for r in runs]
    import json
    snap = json.loads(data[0])
    prev = json.loads(data[1]) if len(data) > 1 else None
    lo, hi = window(datetime.now(ZoneInfo("Asia/Bangkok")).date())
    return 0 if push(build_rows(snap, prev, db.events_between(lo, hi))) else 1


if __name__ == "__main__":
    raise SystemExit(main())
