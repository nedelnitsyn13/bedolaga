"""Два прохода мониторинга и поздняя выдача доступа после исчерпания LIMITED."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from app.database.models import Subscription, Tariff, User
from app.services.limited_squad_service import sync_limited_squad_state
from tests.fixtures.postgres_db import postgres_sessions


pytestmark = pytest.mark.postgres


async def test_stale_monitor_cannot_reopen_exhausted_squad(postgres_database):
    tables = [User.__table__, Subscription.__table__, Tariff.__table__]
    async with postgres_sessions(postgres_database, tables) as (first, second):
        user = User(id=1, telegram_id=222, remnawave_id=77, first_name='test')
        tariff = Tariff(
            id=1, name='test', limited_traffic_enabled=True, limited_squad_uuids=['pool'], limited_base_traffic_gb=50
        )
        first.add_all([user, tariff])
        await first.commit()
        sub = Subscription(
            id=1,
            user_id=1,
            tariff_id=1,
            end_date=datetime.now(UTC) + timedelta(days=30),
            remnawave_id=77,
            connected_squads=['main', 'pool'],
            limited_traffic_used_gb=10,
            limited_squad_active=True,
        )
        first.add(sub)
        await first.commit()
        fresh = await second.get(Subscription, 1)
        fresh.limited_traffic_used_gb = 50
        fresh.limited_squad_active = False
        await second.commit()

        api = AsyncMock()
        api.update_user.return_value = {'activeInternalSquads': [{'uuid': 'main'}]}
        assert await sync_limited_squad_state(api, first, sub, tariff, user) is False
        api.update_user.assert_awaited_once_with(user_id=77, active_internal_squads=['main'], external_squad_uuid=None)
        assert sub.limited_traffic_used_gb == 50
