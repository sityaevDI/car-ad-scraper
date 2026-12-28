from collections.abc import AsyncIterator

from sqlalchemy import select

import app.scraping.pipeline as pipeline_module
import app.sources.registry as registry
from app.models.listing import Listing, ListingStatus
from app.models.market import MarketDirtySegment
from app.models.scrape_rate_limit import ScrapeRateLimit
from app.scraping.fetch_outcome import FetchBlockedError, FetchOutcome, ParserError
from app.scraping.pipeline import _COMMIT_BATCH_SIZE, run_scrape
from app.search.query import SearchQuery
from app.sources.base import SourceListing, SourceListingRef


def _listing(external_id: str, price: int) -> SourceListing:
    return SourceListing(
        external_id=external_id,
        canonical_url=f"https://example.com/{external_id}",
        title="Test listing",
        make="Skoda",
        model="Octavia",
        production_year=2019,
        mileage_km=100_000,
        price=price,
        currency="EUR",
    )


class StubAdapter:
    source_code = "stub_source"
    display_name = "Stub Source"
    domain = "stub.example.com"
    country = "RS"

    def __init__(self, max_pages=5, proxy_provider=None, outcome_sink=None, **kwargs):
        self.outcome_sink = outcome_sink

    async def search_with_data(self, query: SearchQuery) -> AsyncIterator[SourceListing]:
        for external_id in self.external_ids:
            if self.outcome_sink:
                self.outcome_sink(FetchOutcome.SUCCESS)
            yield _listing(external_id, 10_000)

    async def fetch_listing(self, ref: SourceListingRef) -> SourceListing:
        return _listing(ref.external_id, 10_000)


class StubAdapterWithEquipment(StubAdapter):
    """Tracks fetch_listing calls (as a class attribute, since the pipeline instantiates a fresh
    adapter per run_scrape() call — see app/sources/registry.py) so tests can assert equipment is
    backfilled only once per listing (on creation), not re-fetched on every re-crawl. Each test
    gets its own isolated subclass via _make_stub_adapter_with_equipment below.
    """

    fetch_listing_calls: list[str]

    async def fetch_listing(self, ref: SourceListingRef) -> SourceListing:
        self.fetch_listing_calls.append(ref.external_id)
        listing = _listing(ref.external_id, 10_000)
        listing.equipment = ["bluetooth", "apple_carplay"]
        listing.interior_material = "combined_leather"
        listing.air_condition = "automatic"
        listing.drive_type = "awd"
        return listing


def _make_stub_adapter_with_equipment(external_ids: list[str]) -> type[StubAdapterWithEquipment]:
    return type(
        "_ConfiguredStubAdapterWithEquipment",
        (StubAdapterWithEquipment,),
        {"external_ids": external_ids, "fetch_listing_calls": []},
    )


def _make_stub_adapter(external_ids: list[str]) -> type[StubAdapter]:
    return type("_ConfiguredStubAdapter", (StubAdapter,), {"external_ids": external_ids})


class PartitionableStubAdapter:
    """Declares the two capability attributes app/scraping/query_partitioning.py looks for
    (max_crawlable_pages/probe_page_count), so run_scrape actually exercises partitioning instead
    of the no-op path every other stub adapter here takes. Each price bracket "contains" a
    distinct slice of listings, mirroring how a real source's search results depend on the query's
    filters — used to verify run_scrape merges every partition's results into one ScrapeStats
    (see tests below) instead of only ever seeing the last partition crawled.
    """

    source_code = "stub_source"
    display_name = "Stub Source"
    domain = "stub.example.com"
    country = "RS"
    max_crawlable_pages = 10

    _BRACKET_LISTINGS = {
        (0, 2_500_000): ["1", "2"],
        (2_500_001, 5_000_000): ["3"],
    }

    def __init__(self, max_pages=5, proxy_provider=None, outcome_sink=None, **kwargs):
        self.outcome_sink = outcome_sink

    async def probe_page_count(self, query: SearchQuery) -> int:
        if query.price_min is None and query.price_max is None:
            return 1000  # the unfiltered query is too big and needs splitting
        return 5  # any bracket query_partitioning produces here fits in one crawl

    async def search_with_data(self, query: SearchQuery) -> AsyncIterator[SourceListing]:
        for external_id in self._BRACKET_LISTINGS[(query.price_min, query.price_max)]:
            if self.outcome_sink:
                self.outcome_sink(FetchOutcome.SUCCESS)
            yield _listing(external_id, 10_000)

    async def fetch_listing(self, ref: SourceListingRef) -> SourceListing:
        return _listing(ref.external_id, 10_000)


class StubBlockedAdapter:
    source_code = "stub_source"
    display_name = "Stub Source"
    domain = "stub.example.com"
    country = "RS"

    def __init__(self, max_pages=5, proxy_provider=None, outcome_sink=None, **kwargs):
        self.outcome_sink = outcome_sink

    async def search_with_data(self, query: SearchQuery) -> AsyncIterator[SourceListing]:
        if self.outcome_sink:
            self.outcome_sink(FetchOutcome.SUCCESS)
        yield _listing("1", 10_000)
        yield _listing("2", 12_000)
        if self.outcome_sink:
            self.outcome_sink(FetchOutcome.FORBIDDEN)
        raise FetchBlockedError(FetchOutcome.FORBIDDEN)

    async def fetch_listing(self, ref: SourceListingRef) -> SourceListing:
        return _listing(ref.external_id, 10_000)


class StubParserErrorAdapter:
    source_code = "stub_source"
    display_name = "Stub Source"
    domain = "stub.example.com"
    country = "RS"

    def __init__(self, max_pages=5, proxy_provider=None, outcome_sink=None, **kwargs):
        self.outcome_sink = outcome_sink

    async def search_with_data(self, query: SearchQuery) -> AsyncIterator[SourceListing]:
        if self.outcome_sink:
            self.outcome_sink(FetchOutcome.SUCCESS)
        yield _listing("1", 10_000)
        if self.outcome_sink:
            self.outcome_sink(FetchOutcome.PARSER_ERROR)
        raise ParserError("unexpected page shape")

    async def fetch_listing(self, ref: SourceListingRef) -> SourceListing:
        return _listing(ref.external_id, 10_000)


async def test_run_scrape_persists_partial_results_when_blocked_mid_crawl(session, monkeypatch):
    monkeypatch.setitem(registry.SOURCE_REGISTRY, "stub_source", StubBlockedAdapter)

    stats = await run_scrape(session, source_code="stub_source", query=SearchQuery(), max_pages=1)

    assert stats.listings_seen == 2
    assert stats.listings_created == 2
    assert stats.listings_updated == 0
    assert stats.blocked is True
    assert stats.outcome_counts == {"success": 1, "forbidden": 1}
    assert stats.error_detail == "Fetch blocked: forbidden"

    persisted = (await session.execute(select(Listing))).scalars().all()
    assert len(persisted) == 2


async def test_run_scrape_persists_partial_results_on_parser_error_mid_crawl(session, monkeypatch):
    monkeypatch.setitem(registry.SOURCE_REGISTRY, "stub_source", StubParserErrorAdapter)

    stats = await run_scrape(session, source_code="stub_source", query=SearchQuery(), max_pages=1)

    assert stats.listings_seen == 1
    assert stats.blocked is True
    assert stats.outcome_counts == {"success": 1, "parser_error": 1}
    assert stats.error_detail == "Parser error: unexpected page shape"

    persisted = (await session.execute(select(Listing))).scalars().all()
    assert len(persisted) == 1


class StubPageSkippedAdapter:
    """Mirrors PolovniAutomobiliSource._iter_search_pages after a page fails to parse twice: it
    records PARSER_ERROR/PAGE_SKIPPED via the outcome sink but keeps crawling and yielding
    listings instead of raising — run_scrape should still treat the run as incomplete (skip
    mark_removed, end up PARTIAL) without losing the listings gathered after the skipped page.
    """

    source_code = "stub_source"
    display_name = "Stub Source"
    domain = "stub.example.com"
    country = "RS"

    def __init__(self, max_pages=5, proxy_provider=None, outcome_sink=None, **kwargs):
        self.outcome_sink = outcome_sink

    async def search_with_data(self, query: SearchQuery) -> AsyncIterator[SourceListing]:
        if self.outcome_sink:
            self.outcome_sink(FetchOutcome.SUCCESS)
        yield _listing("1", 10_000)
        if self.outcome_sink:
            self.outcome_sink(FetchOutcome.PARSER_ERROR)
            self.outcome_sink(FetchOutcome.PARSER_ERROR)
            self.outcome_sink(FetchOutcome.PAGE_SKIPPED)
            self.outcome_sink(FetchOutcome.SUCCESS)
        yield _listing("2", 12_000)

    async def fetch_listing(self, ref: SourceListingRef) -> SourceListing:
        return _listing(ref.external_id, 10_000)


async def test_run_scrape_marks_blocked_when_a_page_was_skipped(session, monkeypatch):
    monkeypatch.setitem(registry.SOURCE_REGISTRY, "stub_source", StubPageSkippedAdapter)

    stats = await run_scrape(session, source_code="stub_source", query=SearchQuery(), mark_removed=True)

    # Unlike a hard abort, the crawl ran to completion — both listings persisted — but the run is
    # still not a clean full pass, so it's flagged the same way as an aborted one.
    assert stats.listings_seen == 2
    assert stats.blocked is True
    assert stats.listings_removed == 0
    assert stats.error_detail is None
    assert stats.outcome_counts["page_skipped"] == 1

    persisted = (await session.execute(select(Listing))).scalars().all()
    assert len(persisted) == 2


async def test_run_scrape_marks_missing_listings_removed_when_mark_removed_is_true(session, monkeypatch):
    monkeypatch.setitem(registry.SOURCE_REGISTRY, "stub_source", _make_stub_adapter(["1", "2", "3"]))
    await run_scrape(session, source_code="stub_source", query=SearchQuery(), mark_removed=True)

    monkeypatch.setitem(registry.SOURCE_REGISTRY, "stub_source", _make_stub_adapter(["1", "2"]))
    stats = await run_scrape(session, source_code="stub_source", query=SearchQuery(), mark_removed=True)

    assert stats.listings_removed == 1
    rows = (await session.execute(select(Listing))).scalars().all()
    persisted = {listing.external_id: listing.status for listing in rows}
    assert persisted == {"1": ListingStatus.ACTIVE, "2": ListingStatus.ACTIVE, "3": ListingStatus.REMOVED}


async def test_run_scrape_does_not_mark_removed_by_default(session, monkeypatch):
    monkeypatch.setitem(registry.SOURCE_REGISTRY, "stub_source", _make_stub_adapter(["1", "2", "3"]))
    await run_scrape(session, source_code="stub_source", query=SearchQuery())

    monkeypatch.setitem(registry.SOURCE_REGISTRY, "stub_source", _make_stub_adapter(["1"]))
    stats = await run_scrape(session, source_code="stub_source", query=SearchQuery())

    assert stats.listings_removed == 0
    statuses = {listing.status for listing in (await session.execute(select(Listing))).scalars().all()}
    assert statuses == {ListingStatus.ACTIVE}


async def test_run_scrape_skips_mark_removed_when_blocked_mid_crawl(session, monkeypatch):
    monkeypatch.setitem(registry.SOURCE_REGISTRY, "stub_source", _make_stub_adapter(["1", "2", "3"]))
    await run_scrape(session, source_code="stub_source", query=SearchQuery(), mark_removed=True)

    monkeypatch.setitem(registry.SOURCE_REGISTRY, "stub_source", StubBlockedAdapter)
    stats = await run_scrape(session, source_code="stub_source", query=SearchQuery(), max_pages=1, mark_removed=True)

    assert stats.blocked is True
    assert stats.listings_removed == 0
    statuses = {listing.status for listing in (await session.execute(select(Listing))).scalars().all()}
    assert statuses == {ListingStatus.ACTIVE}


async def test_run_scrape_merges_results_from_every_partition(session, monkeypatch):
    """A query too big for one crawl (see query_partitioning.py) gets split into several — this
    asserts run_scrape actually crawls every one of them, not just the first or last.
    """
    monkeypatch.setitem(registry.SOURCE_REGISTRY, "stub_source", PartitionableStubAdapter)

    stats = await run_scrape(session, source_code="stub_source", query=SearchQuery(), max_pages=20)

    assert stats.listings_seen == 3
    assert stats.listings_created == 3
    assert stats.seen_external_ids == {"1", "2", "3"}

    persisted = {listing.external_id for listing in (await session.execute(select(Listing))).scalars().all()}
    assert persisted == {"1", "2", "3"}


async def test_run_scrape_mark_removed_uses_the_union_of_every_partition(session, monkeypatch):
    """mark_removed must only fire once, after every partition has been crawled, using what all of
    them saw combined — calling it per-partition would be wrong: bracket A's crawl would see
    bracket B's listings as "missing" (and vice versa) and wrongly mark them removed (see
    ListingRepository.mark_missing_as_removed's docstring on why a filtered query can't safely
    drive it on its own).
    """
    monkeypatch.setitem(registry.SOURCE_REGISTRY, "stub_source", _make_stub_adapter(["1", "2", "3", "4"]))
    await run_scrape(session, source_code="stub_source", query=SearchQuery(), mark_removed=True)

    # "4" doesn't appear in either of PartitionableStubAdapter's brackets — it should end up
    # removed precisely because it's missing from all of them combined, not from just one.
    monkeypatch.setitem(registry.SOURCE_REGISTRY, "stub_source", PartitionableStubAdapter)
    stats = await run_scrape(session, source_code="stub_source", query=SearchQuery(), max_pages=20, mark_removed=True)

    assert stats.listings_removed == 1
    rows = (await session.execute(select(Listing))).scalars().all()
    persisted = {listing.external_id: listing.status for listing in rows}
    assert persisted == {
        "1": ListingStatus.ACTIVE,
        "2": ListingStatus.ACTIVE,
        "3": ListingStatus.ACTIVE,
        "4": ListingStatus.REMOVED,
    }


async def test_run_scrape_expunges_processed_listings_periodically(session, monkeypatch):
    """The whole point of _MEMORY_RELEASE_BATCH_SIZE: a long crawl must not keep every touched
    Listing resident in the session's identity map for its entire duration (2026-09-18 backend
    memory investigation — see pipeline.py's comment on _MEMORY_RELEASE_BATCH_SIZE). Shrinks both
    batch sizes to the same small value so this is observable without a five-hundred-listing crawl.
    """
    monkeypatch.setattr(pipeline_module, "_COMMIT_BATCH_SIZE", 2)
    monkeypatch.setattr(pipeline_module, "_MEMORY_RELEASE_BATCH_SIZE", 2)
    external_ids = [str(i) for i in range(5)]
    monkeypatch.setitem(registry.SOURCE_REGISTRY, "stub_source", _make_stub_adapter(external_ids))

    await run_scrape(session, source_code="stub_source", query=SearchQuery())

    # Checked against the identity map directly, before any further query — re-querying would
    # just re-attach everything and defeat the point of this assertion. Only whatever was upserted
    # after the last expunge_all() (the final, incomplete batch) should still be resident; the
    # rest were released by an earlier batch's release point.
    listings_still_attached = [obj for obj in session.identity_map.values() if isinstance(obj, Listing)]
    assert len(listings_still_attached) < 5

    rows = (await session.execute(select(Listing))).scalars().all()
    assert len(rows) == 5


async def test_run_scrape_backfills_equipment_once_on_creation(session, monkeypatch):
    """Search-page results don't carry equipment, interior_material, air_condition, or drive_type
    (see mapper.py), so a new listing gets one detail-page fetch to backfill all four — but only
    once, not on every re-crawl of the same listing.
    """
    adapter_cls = _make_stub_adapter_with_equipment(["1"])
    monkeypatch.setitem(registry.SOURCE_REGISTRY, "stub_source", adapter_cls)

    await run_scrape(session, source_code="stub_source", query=SearchQuery())
    listing = (await session.execute(select(Listing))).scalar_one()
    assert listing.equipment == ["bluetooth", "apple_carplay"]
    assert listing.interior_material == "combined_leather"
    assert listing.air_condition == "automatic"
    assert listing.drive_type == "awd"
    assert adapter_cls.fetch_listing_calls == ["1"]


async def test_run_scrape_survives_equipment_fetch_timeout(session, monkeypatch):
    """Regression test alongside the polovni adapter's own (2026-09-15 incident): the equipment
    backfill fetch for a brand-new listing is best-effort, so a RuntimeError from it (the
    catch-all raise_for_blocked uses for TIMEOUT/SERVER_ERROR — see fetch_strategy.py) must not
    fail the whole crawl, same as the already-handled FetchBlockedError/ParserError cases.
    """

    class _TimingOutEquipmentAdapter(StubAdapter):
        external_ids = ["1"]

        async def fetch_listing(self, ref: SourceListingRef) -> SourceListing:
            raise RuntimeError(f"Fetch failed for {ref.url}: timeout (ReadTimeout: read timeout=15)")

    monkeypatch.setitem(registry.SOURCE_REGISTRY, "stub_source", _TimingOutEquipmentAdapter)

    stats = await run_scrape(session, source_code="stub_source", query=SearchQuery())

    assert stats.blocked is False
    listing = (await session.execute(select(Listing))).scalar_one()
    assert not listing.equipment
    assert listing.interior_material is None
    assert listing.air_condition is None
    assert listing.drive_type is None


async def test_run_scrape_passes_admin_configured_rate_limit_to_adapter(session, monkeypatch):
    """The delay/jitter/network_error_retry_delay an admin sets via /api/v1/scrape/rate-limit
    (app/scraping/rate_limit.py's ScrapeRateLimit row) must reach the adapter constructor, not
    just app/config.py's static defaults.
    """
    session.add(
        ScrapeRateLimit(
            request_delay_seconds=0.11,
            request_jitter_seconds=0.05,
            network_error_retry_delay_seconds=1.5,
        )
    )
    await session.flush()

    received_kwargs: dict = {}

    class RecordingStubAdapter(StubAdapter):
        external_ids = ["1"]

        def __init__(self, **kwargs):
            received_kwargs.update(kwargs)
            super().__init__(**kwargs)

    monkeypatch.setitem(registry.SOURCE_REGISTRY, "stub_source", RecordingStubAdapter)

    await run_scrape(session, source_code="stub_source", query=SearchQuery())

    assert received_kwargs["delay"] == 0.11
    assert received_kwargs["jitter"] == 0.05
    assert received_kwargs["network_error_retry_delay"] == 1.5


async def test_run_scrape_commits_periodically_during_a_long_crawl(session, monkeypatch):
    """A long crawl shouldn't hold everything in one uncommitted transaction until the very end —
    see the module docstring on _COMMIT_BATCH_SIZE for why (long-held row locks, and losing an
    entire run's work to an exception the caller doesn't treat as partial-success).
    """
    external_ids = [str(i) for i in range(_COMMIT_BATCH_SIZE * 2 + 3)]
    monkeypatch.setitem(registry.SOURCE_REGISTRY, "stub_source", _make_stub_adapter(external_ids))

    commit_count = 0
    original_commit = session.commit

    async def _counting_commit():
        nonlocal commit_count
        commit_count += 1
        await original_commit()

    monkeypatch.setattr(session, "commit", _counting_commit)

    stats = await run_scrape(session, source_code="stub_source", query=SearchQuery())

    assert stats.listings_created == len(external_ids)
    # Two mid-crawl commits (at _COMMIT_BATCH_SIZE and 2 * _COMMIT_BATCH_SIZE listings seen) plus
    # the final commit at the end of run_scrape.
    assert commit_count == 3

    persisted = (await session.execute(select(Listing))).scalars().all()
    assert len(persisted) == len(external_ids)


async def test_run_scrape_marks_segment_dirty_for_new_listing(session, monkeypatch):
    monkeypatch.setitem(registry.SOURCE_REGISTRY, "stub_source", _make_stub_adapter(["1"]))

    await run_scrape(session, source_code="stub_source", query=SearchQuery())

    dirty = (await session.execute(select(MarketDirtySegment))).scalars().all()
    assert len(dirty) == 1
    assert dirty[0].make == "skoda"
    assert dirty[0].model == "octavia"


async def test_run_scrape_marks_segment_dirty_on_price_change_not_on_no_op_recrawl(session, monkeypatch):
    monkeypatch.setitem(registry.SOURCE_REGISTRY, "stub_source", _make_stub_adapter(["1"]))
    await run_scrape(session, source_code="stub_source", query=SearchQuery())
    # The first crawl's dirty mark is consumed by the recompute cron in real operation — simulate
    # that here by clearing it, so this test only observes marks from the second crawl below.
    await session.execute(MarketDirtySegment.__table__.delete())
    await session.commit()

    class PriceDropAdapter(StubAdapter):
        external_ids = ["1"]

        async def search_with_data(self, query):
            yield _listing("1", 9_000)

    monkeypatch.setitem(registry.SOURCE_REGISTRY, "stub_source", PriceDropAdapter)
    await run_scrape(session, source_code="stub_source", query=SearchQuery())

    dirty = (await session.execute(select(MarketDirtySegment))).scalars().all()
    assert len(dirty) == 1


async def test_run_scrape_does_not_count_a_no_op_recrawl_as_updated(session, monkeypatch):
    """A re-crawl that re-encounters an already-known listing with unchanged data must NOT bump
    listings_updated — otherwise every SAVED_SEARCH_REFRESH tick reports "updated" listings and
    app/notifications/matching.py fires a NEW_MATCH notification even though nothing changed.
    """
    monkeypatch.setitem(registry.SOURCE_REGISTRY, "stub_source", _make_stub_adapter(["1"]))
    await run_scrape(session, source_code="stub_source", query=SearchQuery())

    stats = await run_scrape(session, source_code="stub_source", query=SearchQuery())

    assert stats.listings_seen == 1
    assert stats.listings_created == 0
    assert stats.listings_updated == 0
    assert stats.updated_listing_ids == []


async def test_run_scrape_passes_newest_first_to_the_adapter_only_when_asked(session, monkeypatch):
    received_kwargs: list[dict] = []

    class RecordingStubAdapter(StubAdapter):
        external_ids = ["1"]

        def __init__(self, **kwargs):
            received_kwargs.append(kwargs)
            super().__init__(**kwargs)

    monkeypatch.setitem(registry.SOURCE_REGISTRY, "stub_source", RecordingStubAdapter)

    await run_scrape(session, source_code="stub_source", query=SearchQuery())
    await run_scrape(session, source_code="stub_source", query=SearchQuery(), newest_first=True)

    assert "newest_first" not in received_kwargs[0]
    assert received_kwargs[1]["newest_first"] is True


async def test_run_scrape_records_which_listings_were_updated(session, monkeypatch):
    """matching.py re-filters updated listings against the saved search's own query, so it needs
    their ids, not just the listings_updated count.
    """
    monkeypatch.setitem(registry.SOURCE_REGISTRY, "stub_source", _make_stub_adapter(["1", "2"]))
    await run_scrape(session, source_code="stub_source", query=SearchQuery())

    class PriceChangeAdapter(StubAdapter):
        external_ids = ["1", "2"]

        async def search_with_data(self, query):
            yield _listing("1", 9_000)
            yield _listing("2", 10_000)

    monkeypatch.setitem(registry.SOURCE_REGISTRY, "stub_source", PriceChangeAdapter)
    stats = await run_scrape(session, source_code="stub_source", query=SearchQuery())

    changed = (await session.execute(select(Listing).where(Listing.external_id == "1"))).scalar_one()
    assert stats.listings_updated == 1
    assert stats.updated_listing_ids == [changed.id]


async def test_run_scrape_marks_segment_dirty_for_removed_listing(session, monkeypatch):
    monkeypatch.setitem(registry.SOURCE_REGISTRY, "stub_source", _make_stub_adapter(["1", "2"]))
    await run_scrape(session, source_code="stub_source", query=SearchQuery(), mark_removed=True)
    await session.execute(MarketDirtySegment.__table__.delete())
    await session.commit()

    monkeypatch.setitem(registry.SOURCE_REGISTRY, "stub_source", _make_stub_adapter(["1"]))
    stats = await run_scrape(session, source_code="stub_source", query=SearchQuery(), mark_removed=True)

    assert stats.listings_removed == 1
    dirty = (await session.execute(select(MarketDirtySegment))).scalars().all()
    assert len(dirty) == 1



class _SizedStubAdapter(StubAdapter):
    """A StubAdapter that also reports the source's own total (probe_result_count) and how many
    results it was served — the pair run_scrape compares before marking anything removed.
    """

    expected_total: int | None = None
    probe_raises: bool = False

    def __init__(self, max_pages=5, proxy_provider=None, outcome_sink=None, **kwargs):
        super().__init__(max_pages=max_pages, proxy_provider=proxy_provider, outcome_sink=outcome_sink, **kwargs)
        self.results_served = 0

    async def probe_result_count(self, query: SearchQuery) -> int | None:
        if self.probe_raises:
            raise ParserError("page 1 unparseable")
        return self.expected_total

    async def search_with_data(self, query: SearchQuery) -> AsyncIterator[SourceListing]:
        async for listing in super().search_with_data(query):
            self.results_served += 1
            yield listing


def _make_sized_stub_adapter(external_ids, expected_total, probe_raises=False):
    return type(
        "_ConfiguredSizedStubAdapter",
        (_SizedStubAdapter,),
        {"external_ids": external_ids, "expected_total": expected_total, "probe_raises": probe_raises},
    )


async def _seed_active(session, monkeypatch, external_ids):
    monkeypatch.setitem(registry.SOURCE_REGISTRY, "stub_source", _make_stub_adapter(external_ids))
    await run_scrape(session, source_code="stub_source", query=SearchQuery())


async def _statuses(session):
    rows = (await session.execute(select(Listing))).scalars().all()
    return {listing.external_id: listing.status for listing in rows}


async def test_mark_removed_is_skipped_when_the_crawl_saw_far_fewer_results_than_the_source_has(
    session, monkeypatch
):
    """Production through 2026-12-25: the site silently capped every search at 300 pages, so a full
    refresh saw ~7,500 of ~74,850 listings with no error at all — and marked the other ~90% removed
    every 6 hours. A crawl served under _MIN_REMOVAL_COVERAGE of the source's own total must not.
    """
    await _seed_active(session, monkeypatch, [str(i) for i in range(10)])

    adapter_cls = _make_sized_stub_adapter(["0", "1"], expected_total=10)
    monkeypatch.setitem(registry.SOURCE_REGISTRY, "stub_source", adapter_cls)
    stats = await run_scrape(session, source_code="stub_source", query=SearchQuery(), mark_removed=True)

    assert stats.listings_removed == 0
    assert stats.blocked is True
    assert "served 2 of the 10" in stats.error_detail
    assert set((await _statuses(session)).values()) == {ListingStatus.ACTIVE}


async def test_mark_removed_runs_when_the_crawl_covered_the_source(session, monkeypatch):
    await _seed_active(session, monkeypatch, [str(i) for i in range(10)])

    seen = [str(i) for i in range(9)]  # 9 of the 10 the source reports: exactly the 90% floor
    monkeypatch.setitem(registry.SOURCE_REGISTRY, "stub_source", _make_sized_stub_adapter(seen, expected_total=10))
    stats = await run_scrape(session, source_code="stub_source", query=SearchQuery(), mark_removed=True)

    assert stats.blocked is False
    assert stats.listings_removed == 1
    assert (await _statuses(session))["9"] == ListingStatus.REMOVED
    removed = (await session.execute(select(Listing).where(Listing.external_id == "9"))).scalar_one()
    assert stats.removed_listing_ids == [removed.id]  # feeds LISTING_REMOVED (issue #22)


async def test_mark_removed_is_skipped_when_the_source_total_cant_be_read(session, monkeypatch):
    await _seed_active(session, monkeypatch, ["1", "2"])

    monkeypatch.setitem(
        registry.SOURCE_REGISTRY, "stub_source", _make_sized_stub_adapter(["1"], expected_total=None, probe_raises=True)
    )
    stats = await run_scrape(session, source_code="stub_source", query=SearchQuery(), mark_removed=True)

    assert stats.listings_removed == 0
    assert stats.blocked is True
    assert (await _statuses(session))["2"] == ListingStatus.ACTIVE


async def test_max_detail_fetches_caps_enrichment_of_new_listings(session, monkeypatch):
    adapter_cls = _make_stub_adapter_with_equipment(["1", "2", "3", "4"])
    monkeypatch.setitem(registry.SOURCE_REGISTRY, "stub_source", adapter_cls)

    stats = await run_scrape(session, source_code="stub_source", query=SearchQuery(), max_detail_fetches=2)

    assert stats.listings_created == 4  # every new listing is still saved
    assert adapter_cls.fetch_listing_calls == ["1", "2"]  # only the first two got a detail fetch
