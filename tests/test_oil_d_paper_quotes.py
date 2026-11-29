import asyncio
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest

from backend.trading.venue import BASE, ReadOnlyVenueClient
from backend.updown.feed import Feed, FeedError
from backend.updown.strategy import Book
from backend.wti.oil_d_paper_quotes import PaperRestBook


SLUG = "wti-15m-paper"
BOOK = Book(((.49, 20),), ((.50, 20),), 11., 10.5, 10.25)


def fallback(feed, clock=lambda: 11., snapshot=lambda _: (None, False), *, watermark=None, deadline=14.):
    return PaperRestBook(feed, snapshot, slug=SLUG, ready_at=10., deadline=deadline,
                         clock=clock, watermark=watermark)


def test_paper_quote_refresh_is_single_shared_budget_request_on_http_429():
    calls = []
    acquired = []
    cooldowns = []

    async def acquire(priority, deadline):
        acquired.append((priority, deadline))
        return True

    def observe_rate_limit(retry_after, priority):
        cooldowns.append((retry_after, priority))

    def respond(request):
        calls.append((request.method, request.url.path))
        return httpx.Response(429, headers={"retry-after": "4"})

    async def exercise():
        async with httpx.AsyncClient(base_url=BASE, transport=httpx.MockTransport(respond)) as client:
            venue = ReadOnlyVenueClient(client, max_retries=0)
            venue.budget = SimpleNamespace(acquire=acquire, clock=lambda: 11.,
                                           observe_rate_limit=observe_rate_limit)
            attempt = fallback(Feed(venue, client, clock=lambda: 11.))
            assert await attempt.fetch() is None
            assert await attempt.fetch() is None
            assert attempt.attempted and attempt.started_at == 11.
            assert attempt.http_status == 429 and attempt.reason == "rate_limited"

    asyncio.run(exercise())
    assert calls == [("GET", f"/v1/markets/{SLUG}/book")]
    assert acquired == [("wti_signal", 14.)]
    assert cooldowns == [("4", "wti_signal")]


def test_paper_quote_refresh_preserves_clock_and_expires_after_a_newer_trade_or_age():
    now, latest = [11.], [10.]
    calls = []

    async def book(slug):
        calls.append(slug)
        return BOOK

    async def exercise():
        attempt = fallback(SimpleNamespace(book=book), clock=lambda: now[0], watermark=lambda _: latest[0],
                           deadline=20.)
        assert await attempt.fetch() is BOOK
        assert await attempt.fetch() is BOOK
        assert attempt.http_status == 200 and attempt.cached() is BOOK
        latest[0] = 10.6
        assert attempt.cached() is None
        latest[0] = 10.
        now[0] = 14.001
        assert attempt.cached() is None

    asyncio.run(exercise())
    assert calls == [SLUG]


@pytest.mark.parametrize(("book", "reason"), [
    (replace(BOOK, requested_at=None), "request_timestamp_missing"),
    (replace(BOOK, requested_at=9.), "request_before_ready"),
    (replace(BOOK, exchange_at=5.), "exchange_stale"),
    (replace(BOOK, yes_bids=()), "scalp_two_sided_book_required"),
])
def test_paper_quote_refresh_rejects_unverified_or_unusable_books(book, reason):
    async def receive(_):
        return book

    attempt = fallback(SimpleNamespace(book=receive))
    assert asyncio.run(attempt.fetch()) is None
    assert attempt.reason == reason
    assert attempt.cached() is None


def test_paper_quote_refresh_cannot_bypass_a_halt():
    calls = []

    async def receive(slug):
        calls.append(slug)
        raise FeedError("book MARKET_STATE_HALTED")

    blocked = fallback(SimpleNamespace(book=receive), snapshot=lambda _: (None, True))
    assert asyncio.run(blocked.fetch()) is None
    assert not blocked.attempted and blocked.reason == "market_not_open"

    detected = fallback(SimpleNamespace(book=receive))
    assert asyncio.run(detected.fetch()) is None
    assert detected.halted and detected.reason == "market_not_open"
    assert calls == [SLUG]


def test_pending_paper_quote_refresh_is_cancelable_and_cannot_retry():
    entered = None
    calls = []

    async def receive(slug):
        calls.append(slug)
        entered.set()
        await asyncio.Event().wait()

    async def exercise():
        nonlocal entered
        entered = asyncio.Event()
        attempt = fallback(SimpleNamespace(book=receive))
        task = asyncio.create_task(attempt.fetch())
        await entered.wait()
        assert await attempt.fetch() is None
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert attempt.reason == "cancelled"
        assert await attempt.fetch() is None

    asyncio.run(exercise())
    assert calls == [SLUG]
