"""The "Brief alerts" tab: one flat, sheet-safe table per run."""
from app import alerts_export as ax


def _payload():
    return {
        "run_at": "2026-12-26T18:00:00+07:00",
        "fng": {"score": 24, "label": "Extreme Fear"},
        "rows": [
            {"book": "growth", "dr_code": "APPL03", "real_ticker": "APP", "price": 612.0,
             "currency": "USD", "chg_1d": 7.4, "chg_1w": 9.0, "off_high_pct": -2.1,
             "why_moved": "Raised guidance",
             "scores": {"label": "TRIM", "composite": 33.0, "act_thb": -40000}},
            {"book": "dividend", "dr_code": "GULF", "real_ticker": "GULF.BK", "price": 50.0,
             "scores": {"label": "HOLD", "composite": 50.0}},
        ],
        "brief": {"items": [
            {"tickers": ["APPL03"], "tag": "guidance", "implication": "bullish",
             "calendar": True, "headline": "=AppLovin lifts outlook", "why": "w", "action": "a",
             "link": "https://news.example/app"},
            {"tickers": [], "scope": "us", "tag": "macro", "calendar": False,
             "urgency": "watch", "headline": "Fed holds"},
        ]},
    }


def test_rows_carry_labels_prev_labels_and_price_line():
    prev = {"rows": [{"book": "growth", "dr_code": "APPL03", "scores": {"label": "HOLD"}}]}
    events = [
        {"id": "earn:APPL03:2026-12-27", "date": "2026-12-27", "kind": "earnings",
         "code": "APPL03", "timing": "after close", "eps_est": 3.1},
        {"id": "xd:GULF:2026-12-29", "date": "2026-12-29", "kind": "xd", "code": "GULF",
         "dps": 0.6, "est_cash": 12400.0},
        {"id": "news:x", "date": "2026-12-26", "kind": "news", "code": None},
    ]
    rows = ax.build_rows(_payload(), prev, events)
    cols = rows[0]
    assert cols == ax.COLUMNS and all(len(r) == len(cols) for r in rows)
    by = [dict(zip(cols, r)) for r in rows[1:]]

    run = by[0]
    assert run["type"] == "run" and run["score"] == 24
    assert run["url"] == "https://bonisok.github.io/investment-brief/"

    app = next(r for r in by if r["code"] == "APPL03" and r["type"] == "stock")
    assert (app["label"], app["prev_label"]) == ("TRIM", "HOLD")
    assert app["price_line"] == "above 600 HIT"
    assert app["chg_1d"] == 7.4 and app["off_high_pct"] == -2.1

    gulf = next(r for r in by if r["code"] == "GULF" and r["type"] == "stock")
    assert gulf["prev_label"] == "" and gulf["price_line"] == ""

    news = [r for r in by if r["type"] == "news"]
    assert news[0]["flag"] == "very important"
    assert news[0]["url"] == "https://news.example/app" and news[1]["url"] == ""
    assert news[0]["detail"].startswith("'=")       # never runs as a formula
    assert news[1]["code"] == "us" and news[1]["flag"] == "watch"

    ev = [r for r in by if r["type"] == "event"]
    assert [e["label"] for e in ev] == ["earnings", "xd"]  # news events left out
    assert "est. cash THB 12400.0" in ev[1]["detail"]


def test_push_without_url_is_a_quiet_no(monkeypatch):
    monkeypatch.setattr(ax, "APPS_SCRIPT_URL", "")
    assert ax.push([ax.COLUMNS]) is False


def test_push_posts_tab_and_rows(monkeypatch):
    sent = {}

    class Redirect:
        ok, status_code, text, headers = False, 302, "", {"Location": "https://echo.example/x"}

    class Done:
        ok, status_code, text, headers = True, 200, "ok", {}

    def fake_post(url, json=None, allow_redirects=True, **kw):
        sent.update(url=url, body=json, follow=allow_redirects)
        return Redirect()

    def fake_get(url, **kw):
        sent["get"] = url
        return Done()

    monkeypatch.setattr(ax, "APPS_SCRIPT_URL", "https://script.example/exec")
    monkeypatch.setattr(ax.requests, "post", fake_post)
    monkeypatch.setattr(ax.requests, "get", fake_get)
    assert ax.push([ax.COLUMNS]) is True
    assert sent["body"] == {"tab": "Brief alerts", "rows": [ax.COLUMNS]}
    assert sent["follow"] is False and sent["get"] == "https://echo.example/x"
