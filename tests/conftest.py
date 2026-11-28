import sys, time
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cryptopilot.config import Settings  # noqa: E402
from cryptopilot.db import DB  # noqa: E402
from cryptopilot.engine import Engine  # noqa: E402
from cryptopilot.market import synthetic_ohlcv  # noqa: E402


@pytest.fixture
def settings(tmp_path):
    return Settings(db_path=str(tmp_path / "t.db"), data_source="synthetic", symbols=("BTC/EUR", "ETH/EUR"),
                    autostart=False, llm_enabled=False, history_bars=1500)


@pytest.fixture
def engine(settings):
    e = Engine(settings, DB(settings.db_path))
    for s in settings.symbols:
        e.market.update(s)
    return e


def arrays(symbol="BTC/EUR", n=3000):
    now = int(time.time())
    rows = synthetic_ohlcv(symbol, 3600, now - n * 3600, now)
    return {k: np.array([r[j] for r in rows]) for j, k in enumerate(("ts", "open", "high", "low", "close", "volume"))}
