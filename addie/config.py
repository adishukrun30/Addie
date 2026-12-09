"""Runtime configuration. Personal data lives outside the repository by default."""
import os
from pathlib import Path

DATA_DIR = Path(os.environ.get("ADDIE_DATA_DIR", Path.home() / ".addie")).expanduser()
DB_PATH = DATA_DIR / "addie.db"
SALT_PATH = DATA_DIR / "addie.salt"

HOST = "127.0.0.1"  # never listen on a network interface
PORT = int(os.environ.get("ADDIE_PORT", "8765"))

AUTO_LOCK_MINUTES = int(os.environ.get("ADDIE_AUTO_LOCK_MINUTES", "15"))
MIN_PASSWORD_LENGTH = 12
MAX_UPLOAD_BYTES = 10 * 1024 * 1024

# Stock analysis (optional, see addie/analysis.py). Claude models used by TradingAgents.
ANALYSIS_DEEP_MODEL = os.environ.get("ADDIE_ANALYSIS_DEEP_MODEL", "claude-sonnet-5-5")
ANALYSIS_QUICK_MODEL = os.environ.get("ADDIE_ANALYSIS_QUICK_MODEL", "claude-haiku-5-5")
# Public market data downloaded during an analysis (prices only, no personal data).
MARKET_CACHE_DIR = DATA_DIR / "market_cache"
