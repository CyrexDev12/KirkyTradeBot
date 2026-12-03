"""Signed Polymarket US requests limited to verified Gold 15-minute markets."""
from __future__ import annotations

from decimal import Decimal
import re
import time

import httpx

from ..wti.live_venue import LiveOrder, LiveVenue, MarketRules, VenueError, _amount


GOLD_SLUG = re.compile(r"cpausp-gold-updown-15m-([0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{4}z)")
MARKET_RULES_MAX_AGE = 90.0


class GoldLiveVenue(LiveVenue):
    """Use the same signed transport and reconciliation with a Gold-only write scope."""

    _slug_pattern = GOLD_SLUG
    _symbol = "gold"
    _product = "Gold"
    _asset_class = "ASSET_CLASS_COMMODITY"

    def __init__(self, client: httpx.AsyncClient, key_id: str, secret_key: str, clock=time.time):
        super().__init__(client, key_id, secret_key, clock)
        self._market_rules: tuple[MarketRules, float] | None = None
        self._open_order_slugs: dict[str, str] = {}

    async def market(self, slug: str) -> MarketRules:
        try:
            rules = await super().market(slug)
        except VenueError:
            self._market_rules = None
            raise
        self._market_rules = (rules, self._clock()) if rules.is_open else None
        return rules

    def _remember_order(self, order: LiveOrder) -> LiveOrder:
        if order.terminal:
            self._open_order_slugs.pop(order.id, None)
        else:
            self._open_order_slugs[order.id] = order.slug
        return order

    async def submit_limit(
        self, *, slug: str, side: str, action: str, quantity: Decimal, price: Decimal, key: str,
        expires_at: float | None = None,
    ) -> LiveOrder:
        closes_at = self._window_end(slug)
        now = self._clock()
        if not closes_at - 900 <= now < closes_at or (expires_at is not None and not now < expires_at <= closes_at):
            raise VenueError("Order is outside its Gold market deadline")
        if self._market_rules is None:
            raise VenueError("Current verified Gold market terms are required")
        rules, checked_at = self._market_rules
        if rules.slug != slug or not 0 <= now - checked_at <= MARKET_RULES_MAX_AGE:
            raise VenueError("Current verified Gold market terms are required")
        quantity, price = _amount(quantity), _amount(price)
        if quantity < rules.min_quantity or quantity % rules.min_quantity or price % rules.tick_size:
            raise VenueError("Order does not meet the verified Gold market increments")
        order = await super().submit_limit(slug=slug, side=side, action=action, quantity=quantity, price=price,
                                           key=key, expires_at=expires_at)
        return self._remember_order(order)

    async def order(self, order_id: str) -> LiveOrder:
        order = await super().order(order_id)
        self._window_end(order.slug)
        return self._remember_order(order)

    async def cancel(self, order_id: str, slug: str) -> None:
        self._window_end(slug)
        verified_slug = self._open_order_slugs.get(order_id)
        if verified_slug is None:
            order = await self.order(order_id)
            if order.slug == slug and order.terminal:
                return
            verified_slug = order.slug
        if verified_slug != slug:
            raise VenueError("Order does not belong to the requested Gold market")
        await super().cancel(order_id, slug)
