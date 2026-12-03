import asyncio
from base64 import b64decode, b64encode
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import httpx
import pytest

from backend.gold.live_venue import GoldLiveVenue, MARKET_RULES_MAX_AGE
from backend.wti.live_venue import LiveVenue, VenueError


CAPTURE = json.loads((Path(__file__).parent / "fixtures/gold_capture_2026-11-20.json").read_text())
GOLD_MARKET = CAPTURE["event_15m"]["events"][0]["markets"][0]
SLUG = GOLD_MARKET["slug"]
WTI_SLUG = "cpwtif-wti-updown-15m-2026-11-20-1800z"
START = datetime(2026, 11, 20, 18, tzinfo=timezone.utc).timestamp()
NOW = START + 120
SEED = bytes(range(32))
SECRET = b64encode(SEED).decode("ascii")


def open_market():
    # The historical event fixture is trimmed and settled. The market endpoint
    # includes the current status and unrounded minimum trade quantity.
    return {**deepcopy(GOLD_MARKET), "status": "MARKET_STATUS_OPEN", "minimumTradeQty": "0.01"}


def check_signed(request):
    assert request.url.host == "api.polymarket.us"
    assert request.headers["X-PM-Access-Key"] == "test-key"
    assert request.headers["X-PM-Timestamp"] == str(int(NOW * 1000))
    message = f"{int(NOW * 1000)}{request.method}{request.url.path}".encode()
    key = Ed25519PrivateKey.from_private_bytes(SEED)
    key.public_key().verify(b64decode(request.headers["X-PM-Signature"]), message)


def market_response(request, market):
    assert request.method == "GET" and request.url.path == f"/v1/market/slug/{SLUG}"
    assert request.url.host == "gateway.polymarket.us"
    assert "X-PM-Access-Key" not in request.headers
    return httpx.Response(200, json={"market": market})


async def submit(venue, *, slug=SLUG, quantity="1.00", price="0.41", expires_at=None):
    return await venue.submit_limit(slug=slug, side="DOWN", action="buy", quantity=Decimal(quantity),
                                    price=Decimal(price), key="gold-entry", expires_at=expires_at)


def test_verified_gold_window_can_submit_and_cancel_a_gold_only_order():
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path))
        if request.method == "GET":
            return market_response(request, open_market())
        check_signed(request)
        body = json.loads(request.content)
        assert body["marketSlug"] == SLUG
        if request.url.path == "/v1/orders":
            assert request.headers["Idempotency-Key"] == "gold-entry"
            assert body["price"] == {"value": "0.59", "currency": "USD"}
            assert body["intent"] == "ORDER_INTENT_BUY_SHORT"
            assert body["tif"] == "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL"
            return httpx.Response(200, json={"id": "gold-order"})
        assert body == {"marketSlug": SLUG}
        return httpx.Response(204)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            venue = GoldLiveVenue(client, "test-key", SECRET, clock=lambda: NOW)
            rules = await venue.market(SLUG)
            assert rules.is_open and rules.closes_at == START + 900
            assert rules.min_quantity == rules.tick_size == Decimal("0.01")
            order = await submit(venue)
            assert order.slug == SLUG and order.id == "gold-order"
            await venue.cancel(order.id, SLUG)

    asyncio.run(run())
    assert calls == [("GET", f"/v1/market/slug/{SLUG}"), ("POST", "/v1/orders"),
                     ("POST", "/v1/order/gold-order/cancel")]


@pytest.mark.parametrize("adapter,slug", [
    (GoldLiveVenue, WTI_SLUG),
    (GoldLiveVenue, "cpausp-gold-updown-1h-2026-11-20-1800z"),
    (GoldLiveVenue, "cpausp-gold-updown-15m-2026-11-20-1801z"),
    (GoldLiveVenue, "cpausp-gold-updown-15m-2026-02-30-1800z"),
    (GoldLiveVenue, "cpausp-gold-updown-15m-2026-11-20-1800z/"),
    (LiveVenue, SLUG),
])
def test_each_signed_adapter_rejects_slugs_outside_its_scope_before_requests(adapter, slug):
    def handler(_):
        pytest.fail("The adapter should reject an out-of-scope slug before any HTTP request")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            venue = adapter(client, "test-key", SECRET, clock=lambda: NOW)
            with pytest.raises(VenueError):
                await venue.market(slug)
            with pytest.raises(VenueError):
                await submit(venue, slug=slug)
            with pytest.raises(VenueError):
                await venue.cancel("gold-order", slug)

    asyncio.run(run())


@pytest.mark.parametrize("keys,value", [
    (("slug",), WTI_SLUG),
    (("assetPriceTerms", "asset", "symbol"), "wti"),
    (("assetPriceTerms", "asset", "assetClass"), "ASSET_CLASS_CRYPTO"),
    (("assetPriceTerms", "marketType"), "ASSET_PRICE_MARKET_TYPE_OTHER"),
    (("assetPriceTerms", "horizon"), "1h"),
    (("assetPriceTerms", "windowStart"), "2026-11-20T17:55:00Z"),
    (("assetPriceTerms", "windowEnd"), "2026-11-20T18:20:00Z"),
    (("minimumTradeQty",), "0"),
    (("orderPriceMinTickSize",), "1"),
])
def test_invalid_gold_metadata_revokes_any_verified_submission_terms(keys, value):
    market = open_market()

    async def run():
        transport = httpx.MockTransport(lambda request: market_response(request, market))
        async with httpx.AsyncClient(transport=transport) as client:
            venue = GoldLiveVenue(client, "test-key", SECRET, clock=lambda: NOW)
            assert (await venue.market(SLUG)).is_open
            node = market
            for key in keys[:-1]:
                node = node[key]
            node[keys[-1]] = value
            with pytest.raises(VenueError):
                await venue.market(SLUG)
            with pytest.raises(VenueError, match="verified Gold market terms"):
                await submit(venue)

    asyncio.run(run())


def test_gold_submissions_require_current_open_venue_terms_increments_and_deadline():
    now = [NOW]
    market = open_market()

    async def run():
        transport = httpx.MockTransport(lambda request: market_response(request, market))
        async with httpx.AsyncClient(transport=transport) as client:
            venue = GoldLiveVenue(client, "test-key", SECRET, clock=lambda: now[0])
            with pytest.raises(VenueError, match="verified Gold market terms"):
                await submit(venue)
            await venue.market(SLUG)
            with pytest.raises(VenueError, match="increments"):
                await submit(venue, quantity="1.005")
            with pytest.raises(VenueError, match="increments"):
                await submit(venue, price="0.415")
            with pytest.raises(VenueError, match="deadline"):
                await submit(venue, expires_at=NOW)
            with pytest.raises(VenueError, match="deadline"):
                await submit(venue, expires_at=START + 901)
            now[0] = NOW + MARKET_RULES_MAX_AGE + 1
            with pytest.raises(VenueError, match="verified Gold market terms"):
                await submit(venue)
            market["status"] = "MARKET_STATUS_CLOSED"
            assert not (await venue.market(SLUG)).is_open
            with pytest.raises(VenueError, match="verified Gold market terms"):
                await submit(venue)
            now[0] = START + 900
            with pytest.raises(VenueError, match="deadline"):
                await submit(venue)

    asyncio.run(run())


@pytest.mark.parametrize("order_slug", [WTI_SLUG, SLUG.replace("1800z", "1815z"), SLUG])
def test_gold_cancel_after_restart_verifies_order_market_before_signed_write(order_slug):
    calls = []

    def handler(request):
        check_signed(request)
        calls.append(request.method)
        if request.method == "GET":
            assert request.url.path == "/v1/order/existing-order"
            return httpx.Response(200, json={"order": {
                "id": "existing-order", "marketSlug": order_slug, "quantity": 1.0, "cumQuantity": 0,
                "leavesQuantity": 1.0, "price": {"value": "0.59", "currency": "USD"},
                "intent": "ORDER_INTENT_BUY_SHORT", "state": "ORDER_STATE_NEW",
            }})
        assert request.url.path == "/v1/order/existing-order/cancel"
        assert json.loads(request.content) == {"marketSlug": SLUG}
        return httpx.Response(204)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            venue = GoldLiveVenue(client, "test-key", SECRET, clock=lambda: NOW)
            if order_slug == SLUG:
                await venue.cancel("existing-order", SLUG)
            else:
                with pytest.raises(VenueError):
                    await venue.cancel("existing-order", SLUG)

    asyncio.run(run())
    assert calls == (["GET", "POST"] if order_slug == SLUG else ["GET"])
