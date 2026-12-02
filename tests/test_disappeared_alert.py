"""The daily 'disappeared' alert must use the same >30 day rule as vw_disappeared."""

import datetime as dt

from sqlalchemy import create_engine, text

import run_pipeline as rp

TODAY = dt.date(2026, 10, 29)


def _db(last_seen_days_ago):
    eng = create_engine("sqlite://")
    with eng.begin() as c:
        c.execute(text("CREATE TABLE products (brand TEXT, model TEXT, category TEXT, product_name TEXT,"
                       " last_seen DATE, skroutz_link TEXT)"))
        for i, d in enumerate(last_seen_days_ago):
            c.execute(text("INSERT INTO products VALUES ('b','m','smartwatch',:n,:ls,'l')"),
                      {"n": f"p{i}", "ls": (TODAY - dt.timedelta(days=d)).isoformat()})
    return eng


def test_short_gaps_are_not_disappeared():
    # The Oct 29 false alarm: 1-2 day gaps (partial scrape), not gone products.
    with _db([1, 1, 2, 2, 5, 30]).connect() as c:
        assert rp.newly_disappeared_rows(c, TODAY) == []


def test_product_crossing_30_days_is_reported_once():
    with _db([30, 31, 32, 60]).connect() as c:
        rows = rp.newly_disappeared_rows(c, TODAY)
    assert [r.product_name for r in rows] == ["p1"]


def test_rule_matches_view():
    assert rp.DISAPPEARED_DAYS == 30
    with open("sql/vw_disappeared.sql", encoding="utf-8") as f:
        assert "30 days" in f.read()


def test_disappeared_email_mentions_30_days_not_1_2_days(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    row = SimpleNamespace(
        brand="Apple",
        model="Watch",
        category="smartwatch",
        product_name="Apple Watch",
        last_seen=dt.date(2026, 9, 28),
        days_since_last_seen=31,
        skroutz_link="https://www.skroutz.gr/s/1/x.html",
    )
    eng = MagicMock()
    eng.connect.return_value.__enter__.return_value = MagicMock()
    sent = {}

    monkeypatch.setattr(rp, "GMAIL_APP_PASSWORD", "x")
    monkeypatch.setattr(rp, "get_engine", lambda: eng)
    monkeypatch.setattr(rp, "newly_disappeared_rows", lambda conn, today: [row])
    monkeypatch.setattr(rp._notif, "tg_disappeared", lambda rows: None)
    monkeypatch.setattr(rp, "_send_html_email", lambda **kw: sent.update(kw))

    rp.send_disappeared_alert()

    assert "30 days" in sent["html"]
    assert "30 days" in sent["plain"]
    assert "1\u20132 days" not in sent["html"]
    assert "last 2 days" not in sent["plain"]
