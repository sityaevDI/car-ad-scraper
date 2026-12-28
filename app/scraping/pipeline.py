"""Persists a source's search results into Postgres. Runs either directly (app/scraping/cli.py,
for local dev) or from an arq job (app/scraping/worker.py).
"""

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.listings.repository import ListingRepository
from app.market.config import get_market_config
from app.market.repository import MarketRepository
from app.market.segment import segment_criteria_for_listing
from app.models.listing import Listing
from app.models.source import Source
from app.scraping.detail_only_fields import DETAIL_ONLY_FIELDS
from app.scraping.fetch_outcome import FetchBlockedError, FetchOutcome, OutcomeCounter, ParserError
from app.scraping.proxy import ProxyProvider
from app.scraping.query_partitioning import partition_query
from app.scraping.rate_limit import get_scrape_rate_limit
from app.search.query import SearchQuery
from app.sources.base import CarSource, SourceListing, SourceListingRef
from app.sources.registry import get_source_adapter

# Commit every N upserted listings instead of once at the end of the whole crawl. A full crawl can
# span many minutes of network I/O (page fetches, per-listing detail fetches); holding one
# transaction open across all of it holds row locks on every updated Listing for the run's entire
# duration and loses all already-scraped work if something later in the run raises an exception
# the caller doesn't treat as a partial-success case (see app/scraping/worker.py's except clause).
_COMMIT_BATCH_SIZE = 50

# Every N upserted listings, drop the session's identity map (session.expunge_all()) instead of
# holding every touched Listing/ListingSnapshot in memory for the whole run. SQLAlchemy never
# releases an object it's loaded/created until it's expunged or the session ends — and this
# session's expire_on_commit=False (app/db/session.py) means commit() alone doesn't even mark them
# stale — so without this, a FULL_SOURCE_REFRESH touching tens of thousands of listings keeps all
# of them resident in Python for the entire run (see 2026-09-18 backend memory investigation).
# A separate, coarser cadence than _COMMIT_BATCH_SIZE: expunging is only safe right after a commit
# (anything still pending would be discarded, not just detached), so this must stay a multiple of
# _COMMIT_BATCH_SIZE — and expunging too often throws away the identity-map's benefit for a
# listing genuinely re-encountered later in the same crawl (see build_search_url's renew_date_asc
# comment on why re-encounters happen at all).
_MEMORY_RELEASE_BATCH_SIZE = 500
assert _MEMORY_RELEASE_BATCH_SIZE % _COMMIT_BATCH_SIZE == 0

# A FULL_SOURCE_REFRESH only marks listings removed when it was served at least this share of the
# results the source itself says the whole query has (an adapter's probe_result_count). Before this
# check, a crawl the source silently cut short — production through 2026-12-25: the site started
# capping every search at 300 pages, so each 6-hourly refresh read ~7,500 of ~74,850 listings
# without any skipped page or error — marked every listing it didn't reach as REMOVED, roughly 90%
# of the source, every run. Not 1.0: listings come and go between page 1 and the last page of an
# hour-long crawl, and the stable renew_date_asc order still lets a few slip between pages.
_MIN_REMOVAL_COVERAGE = 0.9


@dataclass
class ScrapeStats:
    listings_seen: int = 0
    listings_created: int = 0
    listings_updated: int = 0
    listings_removed: int = 0
    outcome_counts: dict[str, int] = field(default_factory=dict)
    blocked: bool = False
    # Set when `blocked` was caused by a hard abort (FetchBlockedError/ParserError bubbling out of
    # the adapter) — the message that explains why, since `outcome_counts` alone only says how many
    # of which outcome, not what actually happened. Unset for a skipped-page-only partial run,
    # where per-page detail already reads out of outcome_counts (parser_error/page_skipped counts).
    error_detail: str | None = None
    seen_external_ids: set[str] = field(default_factory=set)
    # Per-listing detail the aggregate counts above don't carry — consumed by
    # app/notifications/matching.py (issues #21/#26) to generate NEW_MATCH/PRICE_DROP events
    # without re-querying "what changed this run".
    new_listing_ids: list[uuid.UUID] = field(default_factory=list)
    updated_listing_ids: list[uuid.UUID] = field(default_factory=list)
    price_drops: list[tuple[uuid.UUID, int, int]] = field(default_factory=list)  # (listing_id, previous, current)
    # Listings this run marked REMOVED (FULL_SOURCE_REFRESH only) — drives LISTING_REMOVED for
    # their followers (app/notifications/matching.py, issue #22).
    removed_listing_ids: list[uuid.UUID] = field(default_factory=list)


async def get_or_create_source(session: AsyncSession, code: str, name: str, domain: str, country: str) -> Source:
    result = await session.execute(select(Source).where(Source.code == code))
    source = result.scalar_one_or_none()
    if source is None:
        source = Source(code=code, name=name, domain=domain, country=country)
        session.add(source)
        await session.flush()
    return source


async def _search_listings(adapter: CarSource, query: SearchQuery) -> AsyncIterator[SourceListing]:
    """Prefer an adapter's optional search_with_data() — a source whose search results already
    carry full listing data (like Polovni Automobili) skips a per-listing detail fetch this way.
    Not part of the CarSource Protocol itself, since not every source can offer it; adapters
    without it fall back to search() + fetch_listing() per ref.
    """
    search_with_data = getattr(adapter, "search_with_data", None)
    if search_with_data is not None:
        async for listing in search_with_data(query):
            yield listing
        return
    async for ref in adapter.search(query):
        yield await adapter.fetch_listing(ref)


async def _enrich_with_detail(adapter: CarSource, repository: ListingRepository, listing: Listing) -> None:
    """Search-page results don't reliably carry any of app/scraping/detail_only_fields.py's
    DETAIL_ONLY_FIELDS (see mapper.py's docstring on the search vs. detail page JSON shapes), so a
    brand-new listing gets one extra detail-page fetch here to backfill all of them. Only done
    once, on creation — none of these fields change over a listing's lifetime, so re-crawls of an
    already-known listing skip this and stay cheap.
    """
    ref = SourceListingRef(external_id=listing.external_id, url=listing.canonical_url)
    try:
        detail = await adapter.fetch_listing(ref)
    except (FetchBlockedError, ParserError, RuntimeError):
        # RuntimeError alongside the already-handled pair: raise_for_blocked's catch-all for a
        # single detail-page TIMEOUT/SERVER_ERROR (see PolovniAutomobiliSource._fetch_search_page
        # for the same fix on the search-page path, and the 2026-09-15 incident that motivated
        # it). This fetch is a best-effort backfill on an otherwise-successful new listing, not
        # worth failing the whole crawl over one slow request.
        return
    for detail_field in DETAIL_ONLY_FIELDS.values():
        value = detail_field.get(detail)
        if value:
            detail_field.set(repository, listing, value)


async def run_scrape(
    session: AsyncSession,
    source_code: str,
    query: SearchQuery,
    max_pages: int = 5,
    proxy_provider: ProxyProvider | None = None,
    mark_removed: bool = False,
    newest_first: bool = False,
    max_detail_fetches: int | None = None,
) -> ScrapeStats:
    """`mark_removed` transitions listings absent from this crawl to REMOVED (see
    ListingRepository.mark_missing_as_removed) — only safe when `query` covers the whole source,
    since anything filtered out would otherwise look "missing" and get marked removed too. Callers
    only pass it for FULL_SOURCE_REFRESH jobs (see app/scraping/worker.py), and it's skipped here
    whenever the crawl was cut short by FetchBlockedError/ParserError, since a partial crawl can't
    tell a genuinely removed listing from one it just didn't get to yet.

    `newest_first` asks the source to order results newest/most-recently-renewed first. Right for a
    crawl capped at `max_pages` well below the result list's length (it should read what changed
    since last time, not the stalest pages); wrong for a full one, which wants the stable order
    PolovniAutomobiliSource.build_search_url explains. Passed to the adapter only when set, so an
    adapter that doesn't take it is unaffected.

    `max_detail_fetches` caps how many brand-new listings get the extra detail-page fetch
    (_enrich_with_detail) in this run; None means every one does. A FULL_SOURCE_REFRESH that finds
    tens of thousands of new listings at once (the first run after the 300-page cap fix) would
    otherwise spend a day on detail fetches alone. Listings past the cap keep their detail-only
    fields empty until `python -m app.scraping.backfill` fills them.
    """
    counter = OutcomeCounter()
    rate_limit = await get_scrape_rate_limit(session)
    market_config = await get_market_config(session)
    # Captured as plain values, not read off market_config/source again below: both are ORM
    # objects that the periodic session.expunge_all() further down detaches from the session, and
    # while expire_on_commit=False keeps their already-loaded attributes readable even detached,
    # reading through the ORM objects post-expunge is a landmine for whoever edits this next (an
    # attribute genuinely not yet loaded on a detached instance raises DetachedInstanceError).
    mileage_bucket_km = market_config.mileage_bucket_km
    market_repo = MarketRepository(session)
    # delay/jitter/network_error_retry_delay are adapter-specific kwargs only PolovniAutomobiliSource
    # accepts today (see its __init__ docstring) — fine while it's the only registered source, but
    # a second adapter without matching kwargs would need this call to become source-aware.
    adapter_kwargs: dict[str, object] = {"newest_first": True} if newest_first else {}
    adapter = get_source_adapter(
        source_code,
        max_pages=max_pages,
        proxy_provider=proxy_provider,
        outcome_sink=counter.record,
        delay=rate_limit.request_delay_seconds,
        jitter=rate_limit.request_jitter_seconds,
        network_error_retry_delay=rate_limit.network_error_retry_delay_seconds,
        **adapter_kwargs,
    )
    source = await get_or_create_source(
        session, code=adapter.source_code, name=adapter.display_name, domain=adapter.domain, country=adapter.country
    )
    source_id = source.id
    repository = ListingRepository(session)

    # A no-op ([query]) for a source that hasn't hit this problem (see query_partitioning.py's
    # module docstring) — only bothers probing/splitting once max_pages would actually risk paging
    # past the source's known crawl depth.
    # Read before the crawl, not after: it's the source's own size for the very query this crawl
    # is about to cover, and the crawl itself is what can go wrong (see _MIN_REMOVAL_COVERAGE).
    expected_results: int | None = None
    probe_result_count = getattr(adapter, "probe_result_count", None) if mark_removed else None
    if probe_result_count is not None:
        try:
            expected_results = await probe_result_count(query)
        except (FetchBlockedError, ParserError, RuntimeError):
            expected_results = None

    partitions = await partition_query(adapter, query, max_pages)

    stats = ScrapeStats()
    detail_fetches = 0
    try:
        for sub_query in partitions:
            async for source_listing in _search_listings(adapter, sub_query):
                stats.listings_seen += 1
                stats.seen_external_ids.add(source_listing.external_id)
                listing, is_new, changed, previous_price = await repository.upsert_listing(source_id, source_listing)
                if is_new:
                    stats.listings_created += 1
                    stats.new_listing_ids.append(listing.id)
                    if max_detail_fetches is None or detail_fetches < max_detail_fetches:
                        detail_fetches += 1
                        await _enrich_with_detail(adapter, repository, listing)
                elif changed:
                    # Only a genuine price/mileage/title change counts as "updated" — a listing
                    # merely re-encountered this crawl with identical data (e.g. the same ad
                    # appearing on more than one page, or a routine re-crawl of an already-known
                    # listing) must NOT bump this, or app/notifications/matching.py's
                    # _notify_new_matches fires a NEW_MATCH notification on every single
                    # SAVED_SEARCH_REFRESH tick even when nothing actually changed.
                    stats.listings_updated += 1
                    stats.updated_listing_ids.append(listing.id)
                    if previous_price is not None and previous_price > listing.price:
                        stats.price_drops.append((listing.id, previous_price, listing.price))

                # A brand-new listing or a real price change is worth re-scoring its segment for.
                # Deliberately *not* triggered by a mileage-only change with no price change —
                # crossing a mileage_bucket_km boundary (20k km default) between two crawls of the
                # same listing is rare enough on this scraper's cadence to not be worth marking
                # dirty for.
                if is_new or previous_price is not None:
                    criteria = segment_criteria_for_listing(listing, mileage_bucket_km=mileage_bucket_km)
                    await market_repo.mark_dirty(criteria)

                if stats.listings_seen % _COMMIT_BATCH_SIZE == 0:
                    await session.commit()
                    # Only ever right after a commit — expunging a pending (not yet flushed)
                    # object would discard it instead of just detaching it. See
                    # _MEMORY_RELEASE_BATCH_SIZE's comment for why this exists at all.
                    if stats.listings_seen % _MEMORY_RELEASE_BATCH_SIZE == 0:
                        session.expunge_all()
    except (FetchBlockedError, ParserError) as exc:
        # Stop pagination early but keep whatever was already upserted this run — a partial
        # result is more useful than losing it. This ends the whole partitioned crawl, not just
        # the bracket that was mid-flight: an error here means the source itself is unhappy, and
        # every remaining bracket would likely hit the same wall. FetchBlockedError means the
        # source just told us to back off (burning further proxy/direct requests would be
        # wasteful); ParserError here means the adapter itself gave up on retrying (see
        # PolovniAutomobiliSource._fetch_listing/fetch_listing, which still raise immediately —
        # only the search-page loop retries and skips instead of raising).
        stats.blocked = True
        stats.error_detail = str(exc)

    if counter.as_dict().get(FetchOutcome.PAGE_SKIPPED.value, 0) > 0:
        # A skipped page means this run isn't a complete picture of the source even though the
        # crawl otherwise ran to completion — same reasoning as the abort-mid-crawl case above.
        stats.blocked = True

    if mark_removed and not stats.blocked and probe_result_count is not None:
        # An adapter that can report the source's size must prove this crawl saw (nearly) all of
        # it before anything gets marked removed — see _MIN_REMOVAL_COVERAGE for the incident.
        served = getattr(adapter, "results_served", None)
        served = served if served is not None else stats.listings_seen
        if expected_results is None:
            stats.blocked = True
            stats.error_detail = "couldn't read the source's total listing count — not marking anything removed"
        elif served < expected_results * _MIN_REMOVAL_COVERAGE:
            stats.blocked = True
            stats.error_detail = (
                f"crawl was served {served} of the {expected_results} listings the source reports "
                f"(under {_MIN_REMOVAL_COVERAGE:.0%}) — not marking anything removed"
            )

    if mark_removed and not stats.blocked and stats.listings_seen > 0:
        removed_listings = await repository.mark_missing_as_removed(source_id, stats.seen_external_ids)
        stats.listings_removed = len(removed_listings)
        stats.removed_listing_ids = [listing.id for listing in removed_listings]
        for listing in removed_listings:
            await market_repo.mark_dirty(
                segment_criteria_for_listing(listing, mileage_bucket_km=mileage_bucket_km)
            )

    stats.outcome_counts = counter.as_dict()
    await session.commit()
    return stats
