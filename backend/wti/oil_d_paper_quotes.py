"""One deadline-bound public order-book refresh for Oil D paper."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from math import isfinite
import time

import httpx

from ..trading.venue import PublicRequestDeadline, public_request_scope
from ..updown.feed import Feed, FeedError
from ..updown.strategy import Book
from .live_books import _freshness_reason


def rest_book_consistency(book, slug, snapshot, watermark):
    """Reject a REST view that conflicts with newer WebSocket evidence."""
    if not book.yes_bids or not book.yes_offers:
        return "scalp_two_sided_book_required"
    stream, halted = snapshot(slug)
    if halted:
        return "market_not_open"
    latest = watermark(slug) if watermark else (stream.exchange_at if stream else None)
    if latest is not None and latest > book.exchange_at:
        return "rest_older_than_stream"
    return "usable"


class PaperRestBook:
    """Own one possible REST request and retain its original quote timestamps."""

    def __init__(self, feed: Feed, snapshot: Callable, *, slug: str, ready_at: float, deadline: float,
                 clock: Callable = time.time, watermark: Callable | None = None):
        self.feed, self.snapshot, self.clock = feed, snapshot, clock
        self.slug, self.ready_at, self.deadline = slug, ready_at, deadline
        self.watermark = watermark
        self.attempted = False
        self.started_at = None
        self.reason = "not_attempted"
        self.http_status = None
        self.halted = False
        self._book = None

    def _quote_reason(self, book: Book, now: float) -> str:
        if now >= self.deadline:
            return "signal_expired"
        if book.requested_at is None or not isfinite(book.requested_at):
            return "request_timestamp_missing"
        if book.exchange_at is not None and book.exchange_at >= self.deadline:
            return "frame_after_deadline"
        reason = _freshness_reason(book, now, self.ready_at)
        if reason != "usable":
            return reason
        if self.halted:
            return "market_not_open"
        return rest_book_consistency(book, self.slug, self.snapshot, self.watermark)

    def cached(self) -> Book | None:
        """Retain a successful refresh only while it is still usable for this signal."""
        if self._book is not None and self._quote_reason(self._book, self.clock()) == "usable":
            return self._book
        return None

    async def fetch(self) -> Book | None:
        """Try one refresh, honoring the shared public budget and the signal deadline.

        Production supplies a read-only Feed whose HTTP client has retries disabled.
        """
        if self.attempted:
            return self.cached()
        now = self.clock()
        if now < self.ready_at or now >= self.deadline:
            self.reason = "waiting_for_ready" if now < self.ready_at else "signal_expired"
            return None
        _, halted = self.snapshot(self.slug)
        if halted:
            self.reason = "market_not_open"
            return None

        self.attempted, self.started_at = True, now
        self.reason = "pending"
        try:
            async with asyncio.timeout(self.deadline - now):
                with public_request_scope("wti_signal", self.deadline):
                    book = await self.feed.book(self.slug)
        except asyncio.CancelledError:
            self.reason = "cancelled"
            raise
        except PublicRequestDeadline:
            self.reason = "request_budget_deadline"
        except httpx.HTTPStatusError as exc:
            self.http_status = exc.response.status_code
            self.reason = "rate_limited" if self.http_status == 429 else "http_error"
        except FeedError as exc:
            self.halted = str(exc).startswith("book MARKET_STATE_")
            self.reason = "market_not_open" if self.halted else "invalid_book"
        except (httpx.TimeoutException, TimeoutError):
            self.reason = "request_timeout"
        except (httpx.HTTPError, ValueError, TypeError, AttributeError):
            self.reason = "request_failed"
        else:
            self.http_status = 200
            self.reason = self._quote_reason(book, self.clock())
            if self.reason == "usable":
                self._book = book
                return book
        return None
