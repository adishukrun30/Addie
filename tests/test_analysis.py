import threading

import pytest
from fastapi.testclient import TestClient

from addie import analysis
from addie.api import create_app
from addie.security import SessionManager

PASSWORD = "correct horse battery"
KEY = "sk-ant-api03-" + "x" * 80 + "ABCD"


class FakeRun:
    """Stands in for TradingAgents: records its inputs, can be held mid-run."""

    def __init__(self, fail=None):
        self.calls = []
        self.release = threading.Event()
        self.release.set()
        self.fail = fail

    def __call__(self, ticker, trade_date, api_key, on_progress):
        self.calls.append((ticker, trade_date, api_key))
        on_progress(["market_report"])
        self.release.wait(5)
        if self.fail:
            raise self.fail
        return {"rating": "HOLD", "reports": {"market_report": "מגמה צדדית", "final_trade_decision": "**Rating: Hold**"}}


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ADDIE_ANTHROPIC_API_KEY", raising=False)
    fake = FakeRun()
    runner = analysis.AnalysisRunner(fake)
    client = TestClient(create_app(tmp_path / "a.db", tmp_path / "a.salt", 15, analysis_runner=runner))
    client.headers["X-Session"] = client.post("/api/setup", json={"password": PASSWORD}).json()["token"]
    return client, runner, fake, tmp_path


def test_key_is_stored_encrypted_and_never_returned(setup):
    c, _, _, tmp_path = setup
    assert c.get("/api/analysis/status").json()["has_key"] is False
    assert c.put("/api/analysis/key", json={"api_key": "not-a-key"}).status_code == 422
    assert c.put("/api/analysis/key", json={"api_key": KEY}).status_code == 200
    st = c.get("/api/analysis/status")
    assert st.json()["has_key"] and st.json()["key_hint"] == "…ABCD"
    assert KEY not in st.text
    assert KEY.encode() not in (tmp_path / "a.db").read_bytes()
    c.delete("/api/analysis/key")
    assert c.get("/api/analysis/status").json()["has_key"] is False


def test_run_gets_only_ticker_date_and_key(setup):
    c, runner, fake, _ = setup
    assert c.post("/api/analysis", json={"ticker": "nvda"}).status_code == 400  # no key yet
    c.put("/api/analysis/key", json={"api_key": KEY})
    c.post("/api/accounts", json={"name": "חשבון סודי", "type": "CHECKING"})
    aid = c.post("/api/analysis", json={"ticker": " nvda ", "trade_date": "2026-12-04"}).json()["id"]
    runner.wait(5)

    assert fake.calls == [("NVDA", "2026-12-04", KEY)]
    rows = c.get("/api/analysis").json()
    assert [(r["id"], r["ticker"], r["status"], r["rating"]) for r in rows] == [(aid, "NVDA", "done", "HOLD")]
    detail = c.get(f"/api/analysis/{aid}").json()
    assert detail["reports"]["market_report"] == "מגמה צדדית"
    assert c.delete(f"/api/analysis/{aid}").status_code == 200
    assert c.get("/api/analysis").json() == []


def test_one_run_at_a_time_with_progress(setup):
    c, runner, fake, _ = setup
    c.put("/api/analysis/key", json={"api_key": KEY})
    fake.release.clear()
    aid = c.post("/api/analysis", json={"ticker": "AAPL"}).json()["id"]
    try:
        assert c.post("/api/analysis", json={"ticker": "MSFT"}).status_code == 409
        assert c.delete(f"/api/analysis/{aid}").status_code == 409
        running = c.get("/api/analysis/progress").json()["running"]
        assert running["ticker"] == "AAPL"
        assert [s["done"] for s in running["stages"]][:2] == [True, False]
    finally:
        fake.release.set()
        runner.wait(5)
    assert c.get("/api/analysis/status").json()["running"] is None


def test_result_survives_auto_lock_during_run(setup):
    c, runner, fake, _ = setup
    c.put("/api/analysis/key", json={"api_key": KEY})
    fake.release.clear()
    aid = c.post("/api/analysis", json={"ticker": "TEVA.TA"}).json()["id"]
    c.post("/api/lock")
    fake.release.set()
    runner.wait(5)

    c.headers["X-Session"] = c.post("/api/unlock", json={"password": PASSWORD}).json()["token"]
    row = next(r for r in c.get("/api/analysis").json() if r["id"] == aid)
    assert row["status"] == "done" and row["rating"] == "HOLD"


def test_errors_are_saved_without_the_key(setup):
    c, runner, fake, _ = setup
    c.put("/api/analysis/key", json={"api_key": KEY})
    fake.fail = RuntimeError(f"boom with {KEY}")
    c.post("/api/analysis", json={"ticker": "NVDA"})
    runner.wait(5)
    row = c.get("/api/analysis").json()[0]
    assert row["status"] == "error" and KEY not in row["error"] and "[key]" in row["error"]


def test_input_validation(setup):
    c, _, _, _ = setup
    c.put("/api/analysis/key", json={"api_key": KEY})
    assert c.post("/api/analysis", json={"ticker": "NV DA"}).status_code == 400
    assert c.post("/api/analysis", json={"ticker": "<script>"}).status_code == 400
    assert c.post("/api/analysis", json={"ticker": "NVDA", "trade_date": "2999-01-01"}).status_code == 400


def test_unavailable_without_tradingagents(tmp_path, monkeypatch):
    monkeypatch.setattr(analysis, "tradingagents_installed", lambda: False)
    c = TestClient(create_app(tmp_path / "a.db", tmp_path / "a.salt", 15))
    c.headers["X-Session"] = c.post("/api/setup", json={"password": PASSWORD}).json()["token"]
    c.put("/api/analysis/key", json={"api_key": KEY})
    assert c.get("/api/analysis/status").json()["available"] is False
    assert c.post("/api/analysis", json={"ticker": "NVDA"}).status_code == 503


def test_rating_parsing():
    assert analysis.normalize_rating("underweight") == "UNDERWEIGHT"
    assert analysis.normalize_rating("**1. Rating: Underweight** ... not a Sell") == "UNDERWEIGHT"
    assert analysis.normalize_rating("no idea") is None


def test_polling_does_not_postpone_auto_lock():
    class DB:
        def close(self):
            pass

    sm = SessionManager(DB(), auto_lock_seconds=60)
    token = sm.start()
    before = sm._last_seen
    assert sm.check(token, touch=False) and sm._last_seen == before
    assert sm.check(token) and sm._last_seen >= before
