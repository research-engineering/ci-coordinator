from __future__ import annotations

import asyncio

import psycopg
import pytest

from ci_coordinator.persistence.connection import create_postgres_engine


def test_postgres_engine_hides_sqlalchemy_bind_parameters() -> None:
    engine = create_postgres_engine("postgresql+psycopg://test:test@localhost:5432/test")
    try:
        assert engine.sync_engine.hide_parameters
    finally:
        asyncio.run(engine.dispose())


@pytest.mark.parametrize(
    ("query", "overridden"),
    [
        ("", {}),
        (
            "?tcp_user_timeout=5000&connect_timeout=3&application_name=example",
            {"tcp_user_timeout": "5000", "connect_timeout": "3"},
        ),
    ],
)
def test_every_connection_bounds_a_vanished_peer_and_keeps_explicit_dsn_values(
    monkeypatch: pytest.MonkeyPatch, query: str, overridden: dict[str, str]
) -> None:
    attempts: list[dict[str, object]] = []

    async def connect(*_: object, **parameters: object) -> None:
        attempts.append(parameters)
        raise psycopg.OperationalError("not reachable")

    monkeypatch.setattr(psycopg.AsyncConnection, "connect", connect)

    async def scenario() -> None:
        engine = create_postgres_engine(
            f"postgresql+psycopg://test:test@localhost:5432/test{query}"
        )
        try:
            with pytest.raises(Exception, match="not reachable"):
                async with engine.connect():
                    pytest.fail("the unreachable database accepted a connection")
        finally:
            await engine.dispose()

    asyncio.run(scenario())
    expected = {
        "connect_timeout": 10,
        "keepalives": 1,
        "keepalives_idle": 30,
        "keepalives_interval": 10,
        "keepalives_count": 3,
        "tcp_user_timeout": 30_000,
        **overridden,
    }
    assert len(attempts) == 1
    assert {name: attempts[0].get(name) for name in expected} == expected
    assert attempts[0].get("application_name") == ("example" if query else None)
