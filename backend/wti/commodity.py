"""The energy futures the desk trades. Everything else (models, news rules, worker, API,
Discord) is shared; a commodity only changes its market, news calendar and thresholds."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import os
from pathlib import Path

from ..updown.strategy import Settings, futures_products
from .events import NATGAS_JUMP, NATGAS_RECURRING, WTI_RECURRING, cl_last_trade, ng_last_trade


@dataclass(frozen=True)
class Commodity:
    key: str  # index symbol, slug prefix and data folder: "wti" | "natgas"
    name: str  # "WTI crude" | "Natural gas"
    short: str  # Discord desk name: "Oil" | "Gas"
    emoji: str
    env: str  # settings prefix: WTI_* | NATGAS_*
    tracker: str  # Chief Beef Kirkey desk ids: oil-A.. | gas-A..
    api: str  # /api/<api>
    recurring: tuple = field(repr=False)
    jumps: dict | None = None  # std of the move a release adds, by impact (None = crude defaults)
    roll_jump: float = 0.008  # 1-minute jump with no news treated as a possible contract switch
    expiry: object = cl_last_trade
    decimals: int = 2
    default_models: str = "A,B,C,D,E"
    default_lead: str = "E"

    def settings(self) -> Settings:
        return Settings.from_env(prefix=self.env)

    def model_settings(self, model_id: str, base: Settings | None = None, env=None) -> Settings:
        """A model's own settings. Every model shares the desk's, except the cuck rule, which trades
        only hourly windows in their last minutes, needs a large edge, and holds to settlement."""
        from .models import CUCK, CUCK_DEFAULTS
        base = base or self.settings()
        if model_id.upper() != CUCK:
            return base
        env = os.environ if env is None else env
        get = lambda name: env.get(f"{self.env}_CUCK_{name}", CUCK_DEFAULTS[name])  # noqa: E731
        lo, hi = (float(x) for x in str(get("PRICE_RANGE")).split("-", 1))
        last, stop = int(get("LAST_SECONDS")), int(get("STOP_BEFORE_END"))
        if not (0 < lo < hi < 1 and 0 < stop < last < 3600):
            raise ValueError("Invalid cuck rule settings")
        return replace(base, products=futures_products(self.key, ("1h",), self.decimals),
                       min_edge=float(get("MIN_EDGE")), price_min=lo, price_max=hi,
                       entry_after_seconds=3600 - last, entry_before_end_seconds=stop,
                       take_profit_target=0.0, stop_loss=0.0)

    def models(self) -> tuple:
        return tuple(m.strip().upper() for m in os.getenv(f"{self.env}_MODELS", self.default_models).split(",")
                     if m.strip())

    def lead(self) -> str:
        return os.getenv(f"{self.env}_LEAD_MODEL", self.default_lead).upper()

    def directory(self) -> Path:
        default = Path(__file__).resolve().parents[2] / "data"
        return Path(os.getenv("NFL_DATA_DIR", default)) / self.key

    def price(self, value) -> str:
        return f"${value:,.{self.decimals}f}"


# The cuck rule (docs/CUCK_RULE.md) was found and validated on WTI, so it runs on crude only and leads the oil desk.
WTI = Commodity("wti", "WTI crude", "Oil", "🛢️", "WTI", "oil", "wti", WTI_RECURRING,
                default_models="A,B,C,D,E,CUCK", default_lead="CUCK")
NATGAS = Commodity("natgas", "Natural gas", "Gas", "🔥", "NATGAS", "gas", "natgas", NATGAS_RECURRING,
                   jumps=NATGAS_JUMP, roll_jump=0.015, expiry=ng_last_trade, decimals=4)
COMMODITIES = {c.key: c for c in (WTI, NATGAS)}
