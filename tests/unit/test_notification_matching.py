import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.db.base import Base
from app.models.follow import Follow
from app.models.listing import Listing, ListingStatus
from app.models.notification import Notification, NotificationType
from app.models.saved_search import SavedSearch
from app.models.scrape_job import ScrapeJob, ScrapeJobStatus, ScrapeJobType
from app.models.source import Source
from app.notifications.matching import generate_notifications_for_job
from app.scraping.pipeline import ScrapeStats
from app.scraping.schemas import encode_job_query
from app.search.query import SearchQuery


@pytest.fixture
async def session_factory():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


async def _seed_source_and_listing(
    session, source_id: uuid.UUID | None = None, **overrides
) -> tuple[uuid.UUID, uuid.UUID]:
    if source_id is None:
        source = Source(code="polovniautomobili", name="Polovni Automobili", domain="x.rs", country="RS")
        session.add(source)
        await session.flush()
        source_id = source.id

    now = datetime.now(timezone.utc)
    defaults = dict(
        source_id=source_id,
        external_id="1",
        canonical_url="https://x.rs/1",
        title="Skoda Octavia",
        make="Skoda",
        model="Octavia",
        production_year=2019,
        mileage_km=100_000,
        price=10_000,
        currency="EUR",
        status=ListingStatus.ACTIVE,
        first_seen_at=now,
        last_seen_at=now,
        last_checked_at=now,
    )
    defaults.update(overrides)
    listing = Listing(**defaults)
    session.add(listing)
    await session.flush()
    return source_id, listing.id


async def test_price_drop_notifies_followers(session_factory):
    async with session_factory() as session:
        _, listing_id = await _seed_source_and_listing(session)
        follower_id = uuid.uuid4()
        session.add(Follow(user_id=follower_id, listing_id=listing_id))
        job = ScrapeJob(source_id=uuid.uuid4(), job_type=ScrapeJobType.SEARCH, status=ScrapeJobStatus.RUNNING)
        session.add(job)
        await session.commit()

        stats = ScrapeStats(price_drops=[(listing_id, 12_000, 10_000)])
        await generate_notifications_for_job(session, job, stats)
        await session.commit()

        notifications = (await session.execute(select(Notification))).scalars().all()
        assert len(notifications) == 1
        assert notifications[0].user_id == follower_id
        assert notifications[0].type == NotificationType.PRICE_DROP
        assert notifications[0].payload["previous_price"] == 12_000
        assert notifications[0].payload["current_price"] == 10_000


async def test_price_drop_without_followers_creates_nothing(session_factory):
    async with session_factory() as session:
        _, listing_id = await _seed_source_and_listing(session)
        job = ScrapeJob(source_id=uuid.uuid4(), job_type=ScrapeJobType.SEARCH, status=ScrapeJobStatus.RUNNING)
        session.add(job)
        await session.commit()

        stats = ScrapeStats(price_drops=[(listing_id, 12_000, 10_000)])
        await generate_notifications_for_job(session, job, stats)
        await session.commit()

        notifications = (await session.execute(select(Notification))).scalars().all()
        assert notifications == []


async def test_listing_removed_notifies_followers_of_removed_listing(session_factory):
    """Issue #22: a followed listing that a full refresh marks REMOVED tells each follower once."""
    async with session_factory() as session:
        _, listing_id = await _seed_source_and_listing(session, status=ListingStatus.REMOVED, price=9_500)
        follower_ids = [uuid.uuid4(), uuid.uuid4()]
        for follower_id in follower_ids:
            session.add(Follow(user_id=follower_id, listing_id=listing_id))
        job = ScrapeJob(
            source_id=uuid.uuid4(), job_type=ScrapeJobType.FULL_SOURCE_REFRESH, status=ScrapeJobStatus.RUNNING
        )
        session.add(job)
        await session.commit()

        stats = ScrapeStats(removed_listing_ids=[listing_id])
        await generate_notifications_for_job(session, job, stats)
        await session.commit()

        notifications = (await session.execute(select(Notification))).scalars().all()
        assert sorted(n.user_id for n in notifications) == sorted(follower_ids)
        assert {n.type for n in notifications} == {NotificationType.LISTING_REMOVED}
        assert {n.listing_id for n in notifications} == {listing_id}
        assert notifications[0].payload == {"listing_title": "Skoda Octavia", "last_price": 9_500, "currency": "EUR"}


async def test_listing_removed_ignores_listings_nobody_follows(session_factory):
    async with session_factory() as session:
        _, followed_id = await _seed_source_and_listing(session, status=ListingStatus.REMOVED)
        source_id = (await session.get(Listing, followed_id)).source_id
        _, unfollowed_id = await _seed_source_and_listing(
            session, source_id=source_id, external_id="2", status=ListingStatus.REMOVED
        )
        follower_id = uuid.uuid4()
        session.add(Follow(user_id=follower_id, listing_id=followed_id))
        job = ScrapeJob(
            source_id=uuid.uuid4(), job_type=ScrapeJobType.FULL_SOURCE_REFRESH, status=ScrapeJobStatus.RUNNING
        )
        session.add(job)
        await session.commit()

        stats = ScrapeStats(removed_listing_ids=[followed_id, unfollowed_id])
        await generate_notifications_for_job(session, job, stats)
        await session.commit()

        notifications = (await session.execute(select(Notification))).scalars().all()
        assert [(n.user_id, n.listing_id) for n in notifications] == [(follower_id, followed_id)]


async def test_listing_removed_respects_the_cooldown(session_factory):
    """Removed, relisted and removed again within a day: the follower hears about it once."""
    async with session_factory() as session:
        _, listing_id = await _seed_source_and_listing(session, status=ListingStatus.REMOVED)
        session.add(Follow(user_id=uuid.uuid4(), listing_id=listing_id))
        job = ScrapeJob(
            source_id=uuid.uuid4(), job_type=ScrapeJobType.FULL_SOURCE_REFRESH, status=ScrapeJobStatus.RUNNING
        )
        session.add(job)
        await session.commit()

        for _ in range(2):
            await generate_notifications_for_job(session, job, ScrapeStats(removed_listing_ids=[listing_id]))
            await session.commit()

        notifications = (await session.execute(select(Notification))).scalars().all()
        assert len(notifications) == 1


async def test_new_match_notifies_owner_of_matching_saved_search(session_factory):
    async with session_factory() as session:
        source_id, listing_id = await _seed_source_and_listing(session)
        user_id = uuid.uuid4()
        query = SearchQuery(make="Skoda")
        session.add(SavedSearch(user_id=user_id, name="Skoda alert", query=query.model_dump(), enabled=True))
        job = ScrapeJob(
            source_id=source_id,
            job_type=ScrapeJobType.SAVED_SEARCH_REFRESH,
            status=ScrapeJobStatus.RUNNING,
            query=encode_job_query(query, max_pages=5),
        )
        session.add(job)
        await session.commit()

        stats = ScrapeStats(new_listing_ids=[listing_id])
        await generate_notifications_for_job(session, job, stats)
        await session.commit()

        notifications = (await session.execute(select(Notification))).scalars().all()
        assert len(notifications) == 1
        assert notifications[0].user_id == user_id
        assert notifications[0].type == NotificationType.NEW_MATCH
        assert notifications[0].listing_id is None
        assert notifications[0].payload["saved_search_name"] == "Skoda alert"
        assert notifications[0].payload["new_listings_count"] == 1
        assert notifications[0].payload["query_description"] == "Skoda"


async def test_new_match_ignores_saved_view_settings_when_matching(session_factory):
    """Same filters, different saved grouping/sort: still the same search for matching purposes —
    view_settings is presentation only and must not split subscribers into separate match groups.
    """
    async with session_factory() as session:
        source_id, listing_id = await _seed_source_and_listing(session)
        alice, bob, carol = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        query = SearchQuery(make="Skoda")
        session.add_all(
            [
                SavedSearch(user_id=alice, name="Alice", query=query.model_dump(), enabled=True),
                SavedSearch(
                    user_id=bob,
                    name="Bob",
                    query=query.model_dump(),
                    view_settings={"group_by": ["make", "model"], "min_group_count": 3, "sort": "price_asc"},
                    enabled=True,
                ),
                SavedSearch(
                    user_id=carol,
                    name="Carol",
                    query=query.model_dump(),
                    view_settings={"group_by": [], "min_group_count": None, "sort": "first_seen_desc"},
                    enabled=True,
                ),
            ]
        )
        job = ScrapeJob(
            source_id=source_id,
            job_type=ScrapeJobType.SAVED_SEARCH_REFRESH,
            status=ScrapeJobStatus.RUNNING,
            query=encode_job_query(query, max_pages=5),
        )
        session.add(job)
        await session.commit()

        await generate_notifications_for_job(session, job, ScrapeStats(new_listing_ids=[listing_id]))
        await session.commit()

        notifications = (await session.execute(select(Notification))).scalars().all()
        assert sorted(n.user_id for n in notifications) == sorted([alice, bob, carol])


async def test_new_match_creates_one_aggregated_notification_for_multiple_new_listings(session_factory):
    async with session_factory() as session:
        source_id, listing_id_1 = await _seed_source_and_listing(session, external_id="1")
        _, listing_id_2 = await _seed_source_and_listing(session, source_id=source_id, external_id="2")
        user_id = uuid.uuid4()
        query = SearchQuery(make="Skoda")
        session.add(SavedSearch(user_id=user_id, name="Skoda alert", query=query.model_dump(), enabled=True))
        job = ScrapeJob(
            source_id=source_id,
            job_type=ScrapeJobType.SAVED_SEARCH_REFRESH,
            status=ScrapeJobStatus.RUNNING,
            query=encode_job_query(query, max_pages=5),
        )
        session.add(job)
        await session.commit()

        stats = ScrapeStats(new_listing_ids=[listing_id_1, listing_id_2])
        await generate_notifications_for_job(session, job, stats)
        await session.commit()

        notifications = (await session.execute(select(Notification))).scalars().all()
        assert len(notifications) == 1
        assert notifications[0].payload["new_listings_count"] == 2


async def test_new_match_includes_updated_count(session_factory):
    async with session_factory() as session:
        source_id, listing_id = await _seed_source_and_listing(session)
        updated_ids = [(await _seed_source_and_listing(session, source_id, external_id=str(n)))[1] for n in range(2, 5)]
        user_id = uuid.uuid4()
        query = SearchQuery(make="Skoda")
        session.add(SavedSearch(user_id=user_id, name="Skoda alert", query=query.model_dump(), enabled=True))
        job = ScrapeJob(
            source_id=source_id,
            job_type=ScrapeJobType.SAVED_SEARCH_REFRESH,
            status=ScrapeJobStatus.RUNNING,
            query=encode_job_query(query, max_pages=5),
        )
        session.add(job)
        await session.commit()

        stats = ScrapeStats(new_listing_ids=[listing_id], listings_updated=3, updated_listing_ids=updated_ids)
        await generate_notifications_for_job(session, job, stats)
        await session.commit()

        notifications = (await session.execute(select(Notification))).scalars().all()
        assert len(notifications) == 1
        assert notifications[0].payload["new_listings_count"] == 1
        assert notifications[0].payload["updated_listings_count"] == 3


async def test_new_match_fires_on_updates_alone(session_factory):
    async with session_factory() as session:
        source_id, first_id = await _seed_source_and_listing(session)
        _, second_id = await _seed_source_and_listing(session, source_id, external_id="2")
        user_id = uuid.uuid4()
        query = SearchQuery(make="Skoda")
        session.add(SavedSearch(user_id=user_id, name="Skoda alert", query=query.model_dump(), enabled=True))
        job = ScrapeJob(
            source_id=source_id,
            job_type=ScrapeJobType.SAVED_SEARCH_REFRESH,
            status=ScrapeJobStatus.RUNNING,
            query=encode_job_query(query, max_pages=5),
        )
        session.add(job)
        await session.commit()

        # No new_listing_ids at all — only existing listings changed price/mileage/title.
        stats = ScrapeStats(listings_updated=2, updated_listing_ids=[first_id, second_id])
        await generate_notifications_for_job(session, job, stats)
        await session.commit()

        notifications = (await session.execute(select(Notification))).scalars().all()
        assert len(notifications) == 1
        assert notifications[0].payload["new_listings_count"] == 0
        assert notifications[0].payload["updated_listings_count"] == 2


async def _seed_drive_search_and_job(session, source_id: uuid.UUID) -> tuple[SearchQuery, ScrapeJob]:
    query = SearchQuery(make="BMW", body_types=["wagon", "sedan"], drive_types=["awd"])
    session.add(SavedSearch(user_id=uuid.uuid4(), name="BMW AWD", query=query.model_dump(), enabled=True))
    job = ScrapeJob(
        source_id=source_id,
        job_type=ScrapeJobType.SAVED_SEARCH_REFRESH,
        status=ScrapeJobStatus.RUNNING,
        query=encode_job_query(query, max_pages=5),
    )
    session.add(job)
    await session.commit()
    return query, job


async def test_new_match_ignores_updates_to_listings_outside_the_saved_search_filters(session_factory):
    """Regression: a "BMW wagon/sedan AWD" search used to report "updated N" whenever any BMW in
    the crawl changed price — the crawl isn't narrowed by every filter, and the count wasn't
    re-checked against the saved search's own query.
    """
    async with session_factory() as session:
        source_id, rwd_wagon_id = await _seed_source_and_listing(
            session, make="BMW", model="320d", body_type="wagon", drive_type="rear"
        )
        _, awd_suv_id = await _seed_source_and_listing(
            session, source_id, external_id="2", make="BMW", model="X5", body_type="suv", drive_type="awd"
        )
        _, job = await _seed_drive_search_and_job(session, source_id)

        stats = ScrapeStats(listings_updated=2, updated_listing_ids=[rwd_wagon_id, awd_suv_id])
        await generate_notifications_for_job(session, job, stats)
        await session.commit()

        assert (await session.execute(select(Notification))).scalars().all() == []


async def test_new_match_counts_only_listings_matching_the_saved_search_filters(session_factory):
    async with session_factory() as session:
        source_id, awd_wagon_id = await _seed_source_and_listing(
            session, make="BMW", model="320d", body_type="wagon", drive_type="awd"
        )
        _, rwd_wagon_id = await _seed_source_and_listing(
            session, source_id, external_id="2", make="BMW", model="320d", body_type="wagon", drive_type="rear"
        )
        _, awd_sedan_id = await _seed_source_and_listing(
            session, source_id, external_id="3", make="BMW", model="530d", body_type="sedan", drive_type="awd"
        )
        _, rwd_sedan_id = await _seed_source_and_listing(
            session, source_id, external_id="4", make="BMW", model="520d", body_type="sedan", drive_type="rear"
        )
        _, job = await _seed_drive_search_and_job(session, source_id)

        stats = ScrapeStats(
            new_listing_ids=[rwd_wagon_id, awd_wagon_id],
            updated_listing_ids=[awd_sedan_id, rwd_sedan_id],
            listings_updated=2,
        )
        await generate_notifications_for_job(session, job, stats)
        await session.commit()

        (notification,) = (await session.execute(select(Notification))).scalars().all()
        assert notification.payload["new_listings_count"] == 1
        assert notification.payload["updated_listings_count"] == 1
        assert [item["id"] for item in notification.payload["new_listings"]] == [str(awd_wagon_id)]


async def test_new_match_ignores_non_matching_saved_search(session_factory):
    async with session_factory() as session:
        source_id, listing_id = await _seed_source_and_listing(session)
        session.add(
            SavedSearch(
                user_id=uuid.uuid4(),
                name="Audi alert",
                query=SearchQuery(make="Audi").model_dump(),
                enabled=True,
            )
        )
        job_query = SearchQuery(make="Skoda")
        job = ScrapeJob(
            source_id=source_id,
            job_type=ScrapeJobType.SAVED_SEARCH_REFRESH,
            status=ScrapeJobStatus.RUNNING,
            query=encode_job_query(job_query, max_pages=5),
        )
        session.add(job)
        await session.commit()

        stats = ScrapeStats(new_listing_ids=[listing_id])
        await generate_notifications_for_job(session, job, stats)
        await session.commit()

        notifications = (await session.execute(select(Notification))).scalars().all()
        assert notifications == []


async def test_new_match_ignores_disabled_saved_search(session_factory):
    async with session_factory() as session:
        source_id, listing_id = await _seed_source_and_listing(session)
        query = SearchQuery(make="Skoda")
        session.add(SavedSearch(user_id=uuid.uuid4(), name="Skoda alert", query=query.model_dump(), enabled=False))
        job = ScrapeJob(
            source_id=source_id,
            job_type=ScrapeJobType.SAVED_SEARCH_REFRESH,
            status=ScrapeJobStatus.RUNNING,
            query=encode_job_query(query, max_pages=5),
        )
        session.add(job)
        await session.commit()

        stats = ScrapeStats(new_listing_ids=[listing_id])
        await generate_notifications_for_job(session, job, stats)
        await session.commit()

        notifications = (await session.execute(select(Notification))).scalars().all()
        assert notifications == []


async def test_generate_notifications_enqueues_email(session_factory):
    async with session_factory() as session:
        _, listing_id = await _seed_source_and_listing(session)
        follower_id = uuid.uuid4()
        session.add(Follow(user_id=follower_id, listing_id=listing_id))
        job = ScrapeJob(source_id=uuid.uuid4(), job_type=ScrapeJobType.SEARCH, status=ScrapeJobStatus.RUNNING)
        session.add(job)
        await session.commit()

        enqueued = []

        async def enqueue_email(notification_id: str) -> None:
            enqueued.append(notification_id)

        stats = ScrapeStats(price_drops=[(listing_id, 12_000, 10_000)])
        await generate_notifications_for_job(session, job, stats, enqueue_email=enqueue_email)
        await session.commit()

        assert len(enqueued) == 1
