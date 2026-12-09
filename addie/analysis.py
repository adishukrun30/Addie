"""Stock analysis with TradingAgents (optional feature).

TradingAgents runs a team of Claude agents (technical, news, sentiment and
fundamentals analysts, a bull/bear debate, a trader and a risk team) on one
ticker. It is installed separately: pip install -r requirements-analysis.txt

Privacy: the only inputs a run receives are the ticker symbol, the date and the
API key. Nothing from the encrypted database (transactions, budgets, goals) is
passed to it. The ticker goes to Anthropic, and public market data is fetched
from Yahoo Finance. Results are stored in the encrypted database.
"""
import json
import re
import threading
import warnings
from datetime import date
from typing import Callable

from . import config

TICKER_RE = re.compile(r"^[A-Z0-9][A-Z0-9.\-=^]{0,14}$")
RATINGS = ("BUY", "OVERWEIGHT", "HOLD", "UNDERWEIGHT", "SELL")
KEY_SETTING = "anthropic_api_key"

# Pipeline stages in the order TradingAgents fills them, with UI labels.
STAGES = [
    ("market_report", "ניתוח טכני"),
    ("sentiment_report", "סנטימנט"),
    ("news_report", "חדשות"),
    ("fundamentals_report", "דוחות כספיים"),
    ("investment_plan", "ויכוח שוורים מול דובים"),
    ("trader_investment_plan", "תוכנית המסחר"),
    ("final_trade_decision", "ניהול סיכונים והחלטה"),
]

# run(ticker, trade_date, api_key, on_progress) -> {"rating": str, "reports": dict}
RunFn = Callable[[str, str, str, Callable[[list[str]], None]], dict]


def tradingagents_installed() -> bool:
    try:
        import tradingagents  # noqa: F401
    except ImportError:
        return False
    return True


def normalize_ticker(raw: str) -> str:
    ticker = raw.strip().upper()
    if not TICKER_RE.match(ticker):
        raise ValueError("סימול מניה לא תקין")
    return ticker


def normalize_rating(text: str) -> str | None:
    """The first rating word in the text (the decision leads with it)."""
    match = re.search(r"\b(" + "|".join(RATINGS) + r")\b", (text or "").upper())
    return match.group(1) if match else None


def run_tradingagents(ticker: str, trade_date: str, api_key: str,
                      on_progress: Callable[[list[str]], None]) -> dict:
    """The real run. Takes several minutes and costs API credits."""
    from tradingagents.default_config import DEFAULT_CONFIG
    from tradingagents.graph.trading_graph import TradingAgentsGraph

    class _Graph(TradingAgentsGraph):
        # Pass the key to the LLM clients directly instead of via os.environ.
        def __init__(self, key, **kwargs):
            self._addie_api_key = key
            super().__init__(**kwargs)

        def _get_provider_kwargs(self):
            kwargs = super()._get_provider_kwargs()
            kwargs["api_key"] = self._addie_api_key
            return kwargs

    # Newer Claude models than TradingAgents' built-in list work fine; skip its warning.
    warnings.filterwarnings("ignore", message=r"Model .* is not in the known model list")
    cfg = DEFAULT_CONFIG.copy()
    cfg.update(
        llm_provider="anthropic",
        backend_url=None,
        deep_think_llm=config.ANALYSIS_DEEP_MODEL,
        quick_think_llm=config.ANALYSIS_QUICK_MODEL,
        output_language="Hebrew",
        data_cache_dir=str(config.MARKET_CACHE_DIR),
        results_dir=str(config.MARKET_CACHE_DIR / "results"),
    )
    graph = _Graph(api_key, config=cfg)

    # Same as TradingAgentsGraph.propagate, but streamed for progress and without
    # writing the reports to an unencrypted JSON file in the working directory.
    state = graph.propagator.create_initial_state(ticker, trade_date)
    final = None
    for final in graph.graph.stream(state, **graph.propagator.get_graph_args()):
        on_progress([key for key, _ in STAGES if final.get(key)])
    if final is None or not final.get("final_trade_decision"):
        raise RuntimeError("הניתוח הסתיים בלי החלטה")

    debate = final.get("investment_debate_state") or {}
    risk = final.get("risk_debate_state") or {}
    reports = {
        "market_report": final.get("market_report", ""),
        "sentiment_report": final.get("sentiment_report", ""),
        "news_report": final.get("news_report", ""),
        "fundamentals_report": final.get("fundamentals_report", ""),
        "bull_case": debate.get("bull_history", ""),
        "bear_case": debate.get("bear_history", ""),
        "investment_plan": final.get("investment_plan", ""),
        "trader_investment_plan": final.get("trader_investment_plan", ""),
        "risk_debate": risk.get("history", ""),
        "final_trade_decision": final["final_trade_decision"],
    }
    rating = normalize_rating(graph.process_signal(final["final_trade_decision"]))
    return {"rating": rating or normalize_rating(final["final_trade_decision"]), "reports": reports}


class AnalysisRunner:
    """Runs one analysis at a time in a background thread.

    A run can outlive the session (the app may auto-lock while it works). If the
    database is locked when the run ends, the result waits in memory and is
    written the next time the app is unlocked (see flush).
    """

    def __init__(self, run_fn: RunFn | None = None):
        self.run_fn = run_fn or run_tradingagents
        self._lock = threading.Lock()
        self._job: dict | None = None
        self._thread: threading.Thread | None = None
        self._pending: list[tuple[int, dict]] = []

    @property
    def available(self) -> bool:
        return self.run_fn is not run_tradingagents or tradingagents_installed()

    def current(self) -> dict | None:
        with self._lock:
            if not self._job:
                return None
            done = set(self._job["done"])
            return {"id": self._job["id"], "ticker": self._job["ticker"], "trade_date": self._job["trade_date"],
                    "stages": [{"key": k, "label": label, "done": k in done} for k, label in STAGES]}

    def start(self, db, ticker: str, trade_date: str, api_key: str) -> int:
        with self._lock:
            if self._job:
                raise RuntimeError("busy")
            job_id = db.execute("INSERT INTO stock_analyses(ticker, trade_date, status) VALUES (?, ?, 'running')",
                                (ticker, trade_date))
            self._job = {"id": job_id, "ticker": ticker, "trade_date": trade_date, "done": []}
            self._thread = threading.Thread(target=self._run, args=(db, job_id, ticker, trade_date, api_key),
                                            daemon=True, name=f"analysis-{ticker}")
            self._thread.start()
        return job_id

    def _progress(self, done: list[str]) -> None:
        with self._lock:
            if self._job:
                self._job["done"] = done

    def _run(self, db, job_id: int, ticker: str, trade_date: str, api_key: str) -> None:
        try:
            result = self.run_fn(ticker, trade_date, api_key, self._progress)
            outcome = {"status": "done", "rating": result.get("rating"),
                       "reports": json.dumps(result.get("reports") or {}, ensure_ascii=False), "error": None}
        except Exception as exc:  # report any failure to the UI instead of losing it
            outcome = {"status": "error", "rating": None, "reports": None, "error": describe_error(exc, api_key)}
        with self._lock:
            self._pending.append((job_id, outcome))
            self._job = None
        self.flush(db)

    def flush(self, db) -> None:
        """Write finished results, and close out runs lost to an app restart."""
        with self._lock:
            pending, self._pending = self._pending, []
            running_id = self._job["id"] if self._job else None
        try:
            for job_id, o in pending:
                db.execute("UPDATE stock_analyses SET status = ?, rating = ?, reports = ?, error = ?,"
                           " finished_at = datetime('now') WHERE id = ?",
                           (o["status"], o["rating"], o["reports"], o["error"], job_id))
            db.execute("UPDATE stock_analyses SET status = 'error', error = ?, finished_at = datetime('now')"
                       " WHERE status = 'running' AND id IS NOT ?",
                       ("הניתוח הופסק כי האפליקציה נסגרה באמצעו", running_id))
        except RuntimeError:  # database is locked; the updates are idempotent, retry all at next unlock
            with self._lock:
                self._pending = pending + self._pending

    def wait(self, timeout: float | None = None) -> None:
        thread = self._thread
        if thread:
            thread.join(timeout)


def describe_error(exc: Exception, api_key: str) -> str:
    text = f"{type(exc).__name__}: {exc}"
    if api_key:
        text = text.replace(api_key, "[key]")
    if "authentication" in text.lower() or "401" in text:
        return "מפתח ה-API נדחה. בדקי שהעתקת את המפתח המלא ושהוא פעיל ב-console.anthropic.com."
    if "credit balance" in text.lower():
        return "אין מספיק קרדיט בחשבון ה-API ב-Anthropic."
    return text[:500]


def get_api_key(db) -> tuple[str | None, str | None]:
    """Returns (key, source). The key saved in the app wins over the environment."""
    row = db.one("SELECT value FROM app_settings WHERE key = ?", (KEY_SETTING,))
    if row:
        return row["value"], "app"
    import os
    env = os.environ.get("ADDIE_ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_API_KEY")
    return (env, "env") if env else (None, None)


def default_trade_date() -> str:
    return date.today().isoformat()
