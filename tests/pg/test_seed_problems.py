"""
Postgres coverage for competition seeding.

seed_problems uses INSERT ... ON CONFLICT DO NOTHING RETURNING, which the
SQLite integration suite cannot run. These tests hit the app over HTTP with
the session pointed at TEST_POSTGRES_URL.

Skip without that URL. Fail if the competition tables are missing. Never
point the URL at a real database: each test truncates the domain tables.
"""

from datetime import date

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from api.v1.competition import seed_problems
from db.config import get_session
from db.models import Climber, Competition, Problem, Season, UserScope
from main import app
from security.hashing import hash_password
from security.login_throttle import login_throttle
from security.rate_limit import limiter
from tests.pg.conftest import TEST_POSTGRES_URL

BASE = "/api/v1"
PASSWORD = "secret123"
SEEDED_PROBLEMS = 7 * 8

_DOMAIN_TABLES = (
    "to_regclass('public.season') IS NOT NULL",
    "to_regclass('public.competition') IS NOT NULL",
    "to_regclass('public.problem') IS NOT NULL",
    "to_regclass('public.climber') IS NOT NULL",
)

_TRUNCATE = (
    "TRUNCATE public.problem_score, public.registration, public.problem, "
    "public.competition, public.season, public.password_reset_token, "
    "public.climber RESTART IDENTITY CASCADE"
)


def _require_test_postgres() -> None:
    if not TEST_POSTGRES_URL:
        pytest.skip("set TEST_POSTGRES_URL to run the Postgres seed tests")


async def _problem_count(engine, competition_id: int) -> int:
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        return await session.scalar(
            select(func.count()).select_from(Problem).where(Problem.competition_id == competition_id)
        )


@pytest.fixture()
async def pg_client():
    """ASGI client whose database session is the throwaway Postgres."""
    _require_test_postgres()
    engine = create_async_engine(TEST_POSTGRES_URL)
    async with engine.begin() as connection:
        missing = [
            check
            for check in _DOMAIN_TABLES
            if not (await connection.execute(text(f"SELECT {check}"))).scalar_one()
        ]
        if missing:
            await engine.dispose()
            pytest.fail(
                "TEST_POSTGRES_URL lacks the domain tables; run dbmate up "
                f"against it first (missing: {', '.join(missing)})"
            )
        await connection.execute(text(_TRUNCATE))

    factory = async_sessionmaker(bind=engine, expire_on_commit=False, class_=AsyncSession)

    async def override_get_session():
        async with factory() as session:
            try:
                yield session
            except Exception:
                await session.rollback()
                raise
            finally:
                await session.close()

    app.dependency_overrides[get_session] = override_get_session
    limiter.reset()
    login_throttle.clear()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, engine

    app.dependency_overrides.clear()
    limiter.reset()
    login_throttle.clear()
    async with engine.begin() as connection:
        await connection.execute(text(_TRUNCATE))
    await engine.dispose()


@pytest.mark.regression
async def test_create_competition_seeds_problems_and_a_second_seed_inserts_nothing(pg_client):
    client, engine = pg_client
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        season = Season(name="Seed season", year=2026)
        session.add(season)
        session.add(
            Climber(
                username="seed-admin",
                password=hash_password(PASSWORD),
                firstname="Seed",
                lastname="Admin",
                user_scope=UserScope.admin,
            )
        )
        await session.commit()
        season_id = season.id

    login = await client.post(
        f"{BASE}/auth/login",
        json={"username": "seed-admin", "password": PASSWORD},
    )
    assert login.status_code == 200, login.text
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    created = await client.post(
        f"{BASE}/competition",
        headers=headers,
        json={
            "name": "Seed cup",
            "comp_type": "FINAL",
            "comp_date": date(2026, 6, 1).isoformat(),
            "season_id": season_id,
        },
    )
    assert created.status_code == 201, created.text
    competition_id = created.json()["id"]
    assert await _problem_count(engine, competition_id) == SEEDED_PROBLEMS

    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        competition = await session.get(Competition, competition_id)
        assert competition is not None
        inserted = await seed_problems(session, competition_id, levels=7, per_level=8)
        await session.commit()

    assert inserted == 0
    assert await _problem_count(engine, competition_id) == SEEDED_PROBLEMS
