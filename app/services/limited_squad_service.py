"""LIMITED squad на основном Remnawave user — новая архитектура лимитного трафика.

Параллельно ``app/services/subscription_service.py::_sync_limited_companion_user``
(см. ``LIMITED_COMPANION_ENABLED``) — та схема держит отдельного панельного
пользователя на LIMITED_COMPANION_SQUAD_UUID; этот модуль вместо этого считает
и enforce'ит LIMITED-пул прямо на ``activeInternalSquads`` ОСНОВНОГО юзера.
Ничего из companion-кода этот модуль не трогает и не заменяет — обе схемы
работают параллельно, пока не согласован отдельный этап очистки.

Ключевая техническая находка: у Remnawave 3.0.0+ есть
``POST /api/bandwidth-stats/nodes/usage`` — потребление конкретного
пользователя по конкретным нодам за произвольный период (уже используется в
``app/cabinet/routes/admin_traffic.py``). Это снимает главный риск задачи: не
нужно ставить глобальный ``trafficLimitBytes`` (задел бы MAIN-трафик) и не
нужно городить собственный baseline/cumulative-счётчик — можно просто
спросить у панели «сколько этот юзер прогнал через эти ноды с даты X по
сейчас».

Сброс: usage считается с 1-го числа текущего месяца (UTC) — или с начала
подписки, если она началась позже. Раньше счёт шёл с ``start_date`` без
сброса, и лимит тарифа (например, 50 ГБ) фактически давался на весь срок
подписки, а не на месяц. Клиент может заплатить за «обновить трафик сейчас»
(``apply_limited_traffic_reset``): с этого момента и до следующего 1-го числа
пул считается заново.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from time import monotonic

import aiohttp
import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.models import LimitedCompanionTrafficPurchase, Subscription, Tariff


logger = structlog.get_logger(__name__)

GB_IN_BYTES = 1024**3


def is_limited_traffic_enabled(tariff: Tariff | None) -> bool:
    """Включена ли LIMITED-механика (новая архитектура) на тарифе."""
    return bool(tariff and getattr(tariff, 'limited_traffic_enabled', False))


def get_limited_squad_uuids(tariff: Tariff | None) -> list[str]:
    """UUID squad'ов LIMITED-пула тарифа. Пусто, если механика выключена."""
    if not is_limited_traffic_enabled(tariff):
        return []
    return get_raw_limited_squad_uuids(tariff)


def get_raw_limited_squad_uuids(tariff: Tariff | None) -> list[str]:
    """То же самое, но без гейта на ``limited_traffic_enabled``.

    Для мест, которым нужно «эти сквады — не MAIN», а не «механика включена»:
    см. ``get_limited_squad_uuids_for_subscription`` и
    ``deactivate_orphaned_limited_squad`` — та тоже читает список напрямую
    именно потому, что вызывается ПОСЛЕ выключения флага.
    """
    raw = getattr(tariff, 'limited_squad_uuids', None) or []
    return [str(squad_uuid) for squad_uuid in raw if squad_uuid]


def main_squads_only(squads, tariff: Tariff | None) -> list[str]:
    """LIMITED выдаёт только контроллер квоты, даже если UUID попал в обычные серверы."""
    limited = set(get_raw_limited_squad_uuids(tariff))
    return [uuid for uuid in squads or () if uuid not in limited]


async def get_limited_squad_uuids_for_subscription(db: AsyncSession, subscription: Subscription) -> list[str]:
    """То же самое, но по подписке — сама подгружает тариф по ``tariff_id``.

    ``subscription.tariff`` — ленивая связь, трогать её напрямую в async-коде
    небезопасно (может уйти в синхронный запрос вне сессии), если он заранее
    не прогружен ``selectinload``. Отдельный SELECT по id — цена корректности
    при переносе squad'ов из панели (``project_onto_subscription``), где
    заранее прогруженного тарифа обычно нет. Если он ЕСТЬ (например, в
    полном multi-tariff проходе, где ``Subscription.tariff`` уже подгружен
    ``selectinload``) — вызывающему дешевле позвать ``get_raw_limited_squad_uuids``
    напрямую и не платить лишним запросом на каждую подписку.

    НЕ гейтится на ``limited_traffic_enabled`` — окно между выключением
    флага на тарифе и ``deactivate_orphaned_limited_squad`` (которая снимает
    сквад с панели) панель ещё реально держит его активным: любой pull/
    webhook в это время записал бы его в ``connected_squads`` как основной,
    а deactivate тогда PATCH'ит панель уже заражённым списком и не снимает
    сквад вовсе, хотя выставляет ``limited_squad_active=False`` — доступ
    остаётся включённым навсегда и никто больше это не перепроверит.
    """
    tariff_id = getattr(subscription, 'tariff_id', None)
    if not tariff_id:
        return []
    from app.database.crud.tariff import get_tariff_by_id

    tariff = await get_tariff_by_id(db, tariff_id, with_promo_groups=False)
    return get_raw_limited_squad_uuids(tariff)


def get_limited_base_traffic_gb(tariff: Tariff | None) -> int:
    """Базовый лимит LIMITED-пула в ГБ, без докупок. 0 = механика выключена."""
    if not is_limited_traffic_enabled(tariff):
        return 0
    return int(getattr(tariff, 'limited_base_traffic_gb', 0) or 0)


def resolve_main_panel_user_id(subscription: Subscription, user) -> int | None:
    """Тот же id, что уходит в panel_sync для MAIN-аккаунта подписки."""
    if settings.is_multi_tariff_enabled():
        return subscription.remnawave_id
    return user.remnawave_id if user else None


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def month_start(now: datetime) -> date:
    """1-е число текущего месяца (UTC): с него LIMITED-пул считается заново."""
    now = _as_utc(now).astimezone(UTC)
    return date(now.year, now.month, 1)


def next_limited_reset_at(now: datetime) -> datetime:
    """Момент следующего ежемесячного сброса — 1-е число следующего месяца, 00:00 UTC."""
    start = month_start(now)
    year, month = (start.year + 1, 1) if start.month == 12 else (start.year, start.month + 1)
    return datetime(year, month, 1, tzinfo=UTC)


def limited_usage_window(subscription: Subscription, now: datetime) -> tuple[date, int]:
    """С какой даты считать usage LIMITED-пула и сколько байт из неё вычесть.

    Начало фиксируется при первом замере и не сдвигается при продлении MAIN.
    Новый месяц и платный сброс открывают следующее окно. Обновление внутри дня
    приходит с ``offset``: панель отдаёт расход за целые даты, и трафик того
    же дня до обновления клиент уже израсходовал.
    """
    anchor = getattr(subscription, 'limited_usage_start', None)
    started = subscription.start_date or subscription.created_at
    start = month_start(now)
    if anchor is not None:
        start = max(start, anchor)
    elif started is not None:
        start = max(start, _as_utc(started).astimezone(UTC).date())

    reset_at = getattr(subscription, 'limited_traffic_reset_at', None)
    if reset_at is not None:
        reset_day = _as_utc(reset_at).astimezone(UTC).date()
        if reset_day >= start:
            return reset_day, int(getattr(subscription, 'limited_traffic_reset_offset_bytes', 0) or 0)
    return start, 0


def limited_reset_price_kopeks(tariff: Tariff | None) -> int:
    """Цена «обновить трафик сейчас»: цена 1 ГБ × лимит LIMITED-пула тарифа.

    Цена 1 ГБ — ``LIMITED_TRAFFIC_GB_PRICE_KOPEKS``, а если она не задана,
    берётся из пакетов докупки трафика: пакет ровно на размер пула стоит как
    есть, иначе цена 1 ГБ считается по самому маленькому пакету. 0 —
    обновлять нечего или нельзя: цены нет, механика выключена или пул
    безлимитный.
    """
    base_gb = get_limited_base_traffic_gb(tariff)
    if base_gb <= 0:
        return 0

    price_per_gb = int(settings.LIMITED_TRAFFIC_GB_PRICE_KOPEKS or 0)
    if price_per_gb > 0:
        return price_per_gb * base_gb

    packages = [
        pkg
        for pkg in settings.get_traffic_topup_packages()
        if pkg.get('enabled', True) and pkg['gb'] > 0 and pkg['price'] > 0
    ]
    if not packages:
        return 0
    exact = next((pkg for pkg in packages if pkg['gb'] == base_gb), None)
    if exact:
        return exact['price']
    smallest = min(packages, key=lambda pkg: pkg['gb'])
    return round(smallest['price'] / smallest['gb'] * base_gb)


async def measure_limited_reset_baseline(api, subscription: Subscription, tariff: Tariff | None, user) -> int | None:
    """Сколько байт LIMITED-пула клиент израсходовал сегодня — до обновления.

    ``None`` — панель не ответила или у подписки нет аккаунта/нод: обновлять
    (и брать деньги) в таком состоянии нельзя, базу не установить.
    """
    squad_uuids = get_limited_squad_uuids(tariff)
    panel_user_id = resolve_main_panel_user_id(subscription, user)
    if not squad_uuids or not panel_user_id:
        return None
    node_uuids = await resolve_limited_node_uuids(api, squad_uuids)
    if not node_uuids:
        return None
    today = datetime.now(UTC).strftime('%Y-%m-%d')
    return await fetch_limited_used_bytes(api, panel_user_id, node_uuids, today, today)


async def apply_limited_traffic_reset(
    api, db: AsyncSession, subscription: Subscription, tariff: Tariff | None, user, baseline_bytes: int
) -> None:
    """Обнулить LIMITED-пул с этого момента и вернуть доступ, если он был снят."""
    subscription.limited_traffic_reset_at = datetime.now(UTC)
    subscription.limited_usage_start = subscription.limited_traffic_reset_at.date()
    subscription.limited_traffic_reset_offset_bytes = max(0, int(baseline_bytes))
    subscription.limited_traffic_used_gb = 0.0
    subscription.limited_package_used_bytes = 0
    subscription.limited_node_bytes = None
    await db.flush((subscription,))
    await db.commit()
    try:
        await sync_limited_squad_state(api, db, subscription, tariff, user)
        limit_gb = await get_effective_limited_traffic_limit_gb(db, subscription, tariff)
        await push_limited_traffic_usage(subscription, user, 0.0, limit_gb, is_trial=bool(subscription.is_trial))
    except Exception:
        logger.exception('Сброс сохранён, повторную синхронизацию выполнит мониторинг', subscription_id=subscription.id)


def limited_reset_quote(user, tariff: Tariff | None) -> tuple[int, int, int]:
    """Цена «обновить трафик» для клиента: (к оплате, без скидки, % скидки).

    Скидка — та же, что на докупку трафика (категория ``traffic``, помесячно),
    минимум 1 ₽, как у пакетов. Один расчёт для бота и кабинета.
    """
    from app.services.pricing_engine import PricingEngine
    from app.utils.pricing_utils import apply_percentage_discount

    base_price = limited_reset_price_kopeks(tariff)
    if base_price <= 0:
        return 0, 0, 0
    percent = PricingEngine.get_addon_discount_percent(user, 'traffic', 30) if user else 0
    if percent <= 0:
        return base_price, base_price, 0
    final_price, _ = apply_percentage_discount(base_price, percent)
    if percent < 100 and final_price > 0:
        final_price = max(100, final_price)
    return final_price, base_price, percent


LIMITED_RESET_OK = 'ok'
LIMITED_RESET_PANEL_UNAVAILABLE = 'panel_unavailable'
LIMITED_RESET_CHARGE_FAILED = 'charge_failed'


async def _limited_payment(db, user, price, description):
    from app.database.crud.transaction import create_transaction
    from app.database.crud.user import subtract_user_balance
    from app.database.models import PaymentMethod, TransactionType

    if price and not await subtract_user_balance(db, user, price, description, commit=False):
        return None
    return await create_transaction(
        db=db,
        user_id=user.id,
        type=TransactionType.SUBSCRIPTION_PAYMENT,
        amount_kopeks=price,
        description=description,
        payment_method=PaymentMethod.BALANCE,
        commit=False,
    )


async def _after_limited_payment(db, transaction):
    from app.database.crud.transaction import emit_transaction_side_effects
    from app.database.models import PaymentMethod, TransactionType

    await emit_transaction_side_effects(
        db,
        transaction,
        amount_kopeks=abs(transaction.amount_kopeks),
        user_id=transaction.user_id,
        type=TransactionType.SUBSCRIPTION_PAYMENT,
        payment_method=PaymentMethod.BALANCE,
        description=transaction.description,
    )


async def perform_paid_limited_reset(
    db: AsyncSession, user, subscription: Subscription, tariff: Tariff | None, price_kopeks: int
) -> str:
    """Списать ``price_kopeks`` и обнулить LIMITED-пул — общий путь бота и кабинета.

    Пользователь должен быть уже заблокирован (``lock_user_for_pricing``), а
    баланс — проверен. Деньги берутся только после того, как панель отдала
    сегодняшний расход: без него нельзя отсечь уже израсходованное.
    """
    from app.services.remnawave_service import RemnaWaveService

    service = RemnaWaveService()
    if not service.is_configured:
        return LIMITED_RESET_PANEL_UNAVAILABLE

    description = f'Обновление трафика лимитного сервера ({get_limited_base_traffic_gb(tariff)} ГБ)'
    async with service.get_api_client() as api:
        await db.refresh(subscription, ['tariff_id', 'status', 'end_date'], with_for_update=True)
        if (
            not tariff
            or subscription.tariff_id != tariff.id
            or subscription.status not in ('active', 'trial')
            or subscription.end_date <= datetime.now(UTC)
        ):
            return LIMITED_RESET_CHARGE_FAILED
        # Учесть последние байты до сброса. Пополнение пакетов при сбросе запрещено.
        if await get_active_limited_traffic_purchases_gb(db, subscription):
            measured = await refresh_limited_traffic_usage(api, db, subscription, tariff, user, commit=False)
            if measured is None:
                return LIMITED_RESET_PANEL_UNAVAILABLE
        try:
            baseline = await measure_limited_reset_baseline(api, subscription, tariff, user)
        except Exception as error:
            logger.warning('Не удалось получить расход LIMITED-пула перед обновлением', error=error)
            baseline = None
        if baseline is None:
            return LIMITED_RESET_PANEL_UNAVAILABLE

        payment = await _limited_payment(db, user, price_kopeks, description)
        if payment is None:
            return LIMITED_RESET_CHARGE_FAILED
        await apply_limited_traffic_reset(api, db, subscription, tariff, user, baseline)
        await _after_limited_payment(db, payment)
    return LIMITED_RESET_OK


async def _packages(db, subscription, now, *, lock=False):
    purchase = LimitedCompanionTrafficPurchase
    query = (
        select(purchase)
        .where(purchase.subscription_id == subscription.id, purchase.expires_at > now)
        .order_by(purchase.expires_at, purchase.id)
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return (await db.scalars(query)).all()


def _remaining(package) -> int:
    return max(0, package.traffic_gb * GB_IN_BYTES - (package.spent_bytes or 0))


async def get_active_limited_traffic_purchases_gb(db: AsyncSession, subscription: Subscription) -> float:
    """Только неизрасходованный остаток. Истечение пакета не отнимает базовый трафик."""
    return sum(_remaining(row) for row in await _packages(db, subscription, datetime.now(UTC))) / GB_IN_BYTES


async def _allocate_usage(db, subscription, tariff, total: int, now: datetime) -> None:
    """Под блокировкой подписки распределить только прирост, сначала из ближайшего к сгоранию остатка."""
    base = get_limited_base_traffic_gb(tariff) * GB_IN_BYTES
    previous = round((subscription.limited_traffic_used_gb or 0) * GB_IN_BYTES)
    covered = subscription.limited_package_used_bytes
    if covered is None:
        # До миграции известен только общий счётчик. Старый расход сверх базы
        # уже покрыт докупками. Не выдаём эту часть заново при первом сбросе.
        previous = min(previous, base)
        covered = 0
    delta = total - previous
    if delta > 0 and base:
        free_base = max(0, base - (previous - covered))
        cutoff = next_limited_reset_at(now)
        for package in await _packages(db, subscription, now, lock=True):
            if _as_utc(package.created_at) > now:
                continue
            if _as_utc(package.expires_at) >= cutoff and free_base:
                delta -= min(delta, free_base)
                free_base = 0
            debit = min(delta, _remaining(package))
            package.spent_bytes += debit
            covered += debit
            delta -= debit
            if not delta:
                break
    subscription.limited_package_used_bytes = covered
    subscription.limited_traffic_used_gb = total / GB_IN_BYTES


async def charge_limited_package(db, user, subscription, tariff, gb, price, description, *, revision=None) -> bool:
    """Caller holds the wallet lock. Commit package, debit and payment history together."""
    await db.refresh(subscription, ['tariff_id', 'user_id', 'status', 'end_date'], with_for_update=True)
    if (
        subscription.user_id != user.id
        or subscription.tariff_id != tariff.id
        or subscription.status not in ('active', 'trial')
        or subscription.end_date <= datetime.now(UTC)
        or not get_limited_squad_uuids(tariff)
        or not get_limited_base_traffic_gb(tariff)
        or not settings.is_traffic_topup_enabled()
        or gb <= 0
        or price < 0
        or getattr(user, 'restriction_subscription', False)
    ):
        return False
    if revision and await db.scalar(
        select(LimitedCompanionTrafficPurchase.id).where(
            LimitedCompanionTrafficPurchase.limited_cart_revision == revision
        )
    ):
        return False
    payment = await _limited_payment(db, user, price, description)
    if payment is None:
        return False
    await add_limited_traffic_purchase(db, subscription, gb, revision=revision)
    await _after_limited_payment(db, payment)
    return True


async def add_limited_traffic_purchase(
    db: AsyncSession, subscription: Subscription, gb: int, *, revision: str | None = None
) -> None:
    """Регистрирует докупку LIMITED-пула с истечением через 30 дней.

    Аналог ``crud.subscription.add_limited_companion_traffic`` — тот же
    паттерн (индивидуальный ``expires_at``, не навсегда) на той же таблице.
    """
    if gb <= 0:
        return

    now = datetime.now(UTC)
    db.add(
        LimitedCompanionTrafficPurchase(
            subscription_id=subscription.id,
            traffic_gb=gb,
            limited_cart_revision=revision,
            expires_at=now + timedelta(days=30),
        )
    )
    await db.commit()


async def remove_limited_traffic_purchase(db: AsyncSession, subscription: Subscription, gb: int) -> float:
    """Списывает докупленный LIMITED-пул, не трогая базу тарифа.

    Симметрична ``add_limited_traffic_purchase`` — гасит активные докупки
    (старейшие первыми), а не базовый лимит тарифа: у него нет отдельной
    записи-докупки, которую можно было бы уменьшить. Возвращает реально
    списанное количество ГБ — может быть меньше запрошенного, если докупок
    меньше, чем просят снять.
    """
    if gb <= 0:
        return 0

    await db.refresh(subscription, ['id'], with_for_update=True)
    remaining = gb * GB_IN_BYTES
    for purchase in await _packages(db, subscription, datetime.now(UTC), lock=True):
        debit = min(remaining, _remaining(purchase))
        purchase.spent_bytes += debit
        remaining -= debit
        if not remaining:
            break
    await db.commit()
    return gb - remaining / GB_IN_BYTES


async def get_effective_limited_traffic_limit_gb(
    db: AsyncSession, subscription: Subscription, tariff: Tariff | None
) -> float:
    """База тарифа + активные докупки. 0 = безлимит (либо механика выключена)."""
    base_gb = get_limited_base_traffic_gb(tariff)
    if base_gb <= 0:
        return 0
    purchased_gb = await get_active_limited_traffic_purchases_gb(db, subscription)
    # Расход отображается целиком. Уже оплаченные байты текущего окна
    # остаются в знаменателе даже после окончания срока пакета.
    covered = (getattr(subscription, 'limited_package_used_bytes', None) or 0) / GB_IN_BYTES
    return base_gb + covered + purchased_gb


def limited_display_usage(subscription, tariff) -> float:
    """Уменьшение базы при смене тарифа не должно списывать остаток оплаченных пакетов."""
    used = getattr(subscription, 'limited_traffic_used_gb', 0) or 0.0
    base = get_limited_base_traffic_gb(tariff)
    if base and getattr(subscription, 'limited_package_used_bytes', None) is not None:
        return min(used, base + subscription.limited_package_used_bytes / GB_IN_BYTES)
    return used


async def limited_remainders(db, subscriptions) -> dict[int, float]:
    """Один запрос на весь список подписок в меню бота."""
    result = {}
    for sub in subscriptions:
        tariff = getattr(sub, 'tariff', None)
        base = get_limited_base_traffic_gb(tariff)
        if base > 0:
            covered = (sub.limited_package_used_bytes or 0) / GB_IN_BYTES
            result[sub.id] = max(0, base + covered - limited_display_usage(sub, tariff))
    if result:
        purchase = LimitedCompanionTrafficPurchase
        rows = await db.scalars(
            select(purchase).where(purchase.subscription_id.in_(result.keys()), purchase.expires_at > datetime.now(UTC))
        )
        for package in rows:
            result[package.subscription_id] += _remaining(package) / GB_IN_BYTES
    return result


async def limited_switch_preview(db, subscription, current_tariff, new_tariff) -> dict:
    """Прогноз по последнему замеру, без изменения лимита или даты покупки."""
    if not get_limited_squad_uuids(new_tariff):
        return {'limited_available': False} if get_limited_squad_uuids(current_tariff) else {}
    if not get_limited_base_traffic_gb(new_tariff):
        return {'limited_available': True, 'limited_unlimited': True}
    limit = await get_effective_limited_traffic_limit_gb(db, subscription, new_tariff)
    return {
        'limited_available': True,
        'limited_remaining_gb': max(0, limit - limited_display_usage(subscription, new_tariff)),
    }


async def resolve_limited_node_uuids(api, squad_uuids: list[str]) -> list[str]:
    """Ноды всех LIMITED squad'ов тарифа, одним списком без дублей."""
    node_uuids: list[str] = []
    seen: set[str] = set()
    for squad_uuid in squad_uuids:
        try:
            nodes = await api.get_internal_squad_accessible_nodes(squad_uuid)
        except Exception as error:
            logger.warning(
                '⚠️ Не удалось получить ноды LIMITED squad',
                squad_uuid=squad_uuid,
                error=error,
            )
            return []
        if not nodes:
            return []
        for node in nodes:
            if node.uuid not in seen:
                seen.add(node.uuid)
                node_uuids.append(node.uuid)
    return node_uuids


async def fetch_limited_used_bytes(
    api, panel_user_id: int, node_uuids: list[str], start_date: str, end_date: str
) -> int | None:
    """Потребление конкретного юзера по конкретным LIMITED-нодам за период.

    ``start_date``/``end_date`` строго ``YYYY-MM-DD`` — так у панели, см.
    докстринг ``RemnaWaveAPI.get_bandwidth_stats_nodes_usage``.

    Возвращает ``None``, если панель не ответила — это НЕ то же самое, что
    «трафика не было»: вызывающий не должен затирать прошлое сохранённое
    значение нулём и тем самым случайно реактивировать squad, отключённый за
    превышение лимита, из-за временного сбоя панели (fail open).
    """
    if not node_uuids:
        return None
    totals = await _pool_totals(api, node_uuids, start_date, end_date)
    return None if totals is None else sum(totals.get(panel_user_id, {}).values())


async def _pool_totals(api, node_uuids: list[str], start: str, end: str) -> dict[int, dict[str, int]] | None:
    try:
        usage = await api.get_bandwidth_stats_nodes_usage(node_uuids, start, end)
        remaining = set(node_uuids)
        totals: dict[int, dict[str, int]] = {}
        for node in usage['nodes']:
            remaining.remove(node['uuid'])
            for row in node['users']:
                uid = int(row['id'])
                amount = int(row['totalBytes'])
                if amount < 0:
                    raise ValueError('Negative LIMITED usage')
                by_node = totals.setdefault(uid, {})
                by_node[node['uuid']] = by_node.get(node['uuid'], 0) + amount
        if remaining:
            raise ValueError('Incomplete LIMITED node statistics')
        return totals
    except Exception as error:
        logger.warning('Не удалось получить полную статистику LIMITED', error=error)
        return None


class LimitedUsageBatch:
    """Общий снимок на один проход. Панель отдаёт всех пользователей пула сразу."""

    def __init__(self) -> None:
        self._nodes: dict[tuple[str, ...], list[str]] = {}
        self._totals: dict[tuple[tuple[str, ...], str, str], tuple[float, dict[int, dict[str, int]]]] = {}

    async def used_bytes(self, api, squads: list[str], uid: int, start: str, end: str) -> int | None:
        values = await self.node_bytes(api, squads, uid, start, end)
        return None if values is None else sum(values.values())

    async def node_bytes(self, api, squads: list[str], uid: int, start: str, end: str) -> dict[str, int] | None:
        pool = tuple(sorted(squads))
        if pool not in self._nodes:
            nodes = await resolve_limited_node_uuids(api, squads)
            if not nodes:
                return None
            self._nodes[pool] = nodes
        key = (pool, start, end)
        snapshot = self._totals.get(key)
        if snapshot is None or monotonic() - snapshot[0] >= 30:
            totals = await _pool_totals(api, self._nodes[pool], start, end)
            if totals is None:
                return None
            snapshot = (monotonic(), totals)
            self._totals[key] = snapshot
        return snapshot[1].get(uid, {})


async def refresh_limited_traffic_usage(
    api,
    db: AsyncSession,
    subscription: Subscription,
    tariff: Tariff | None,
    user,
    *,
    batch: LimitedUsageBatch | None = None,
    commit: bool = True,
) -> float | None:
    """Пересчитывает и сохраняет ``subscription.limited_traffic_used_gb``.

    Возвращает новое значение в ГБ, либо ``None``, если механика выключена на
    тарифе, у подписки нет панельного аккаунта/нод LIMITED-пула, или панель не
    ответила на запрос usage (тогда прошлое сохранённое значение остаётся как
    было — см. ``fetch_limited_used_bytes``).
    """
    squad_uuids = get_limited_squad_uuids(tariff)
    if not squad_uuids:
        return None

    panel_user_id = resolve_main_panel_user_id(subscription, user)
    if not panel_user_id:
        return None

    now = datetime.now(UTC)
    window_start, offset_bytes = limited_usage_window(subscription, now)
    reset_at = subscription.limited_traffic_reset_at
    batch = batch or LimitedUsageBatch()
    nodes = await batch.node_bytes(api, squad_uuids, panel_user_id, window_start.isoformat(), now.date().isoformat())
    if nodes is None:
        return None

    # При продлении и запоздалой статистике расход не убывает. Только новый
    # месяц или явный сброс LIMITED открывает новое окно.
    await db.refresh(
        subscription,
        [
            'tariff_id',
            'remnawave_id',
            'limited_package_used_bytes',
            'limited_node_bytes',
            'limited_usage_start',
            'limited_traffic_used_gb',
            'limited_traffic_reset_at',
            'limited_traffic_reset_offset_bytes',
        ],
        with_for_update=True,
    )
    if (
        subscription.tariff_id != tariff.id
        or resolve_main_panel_user_id(subscription, user) != panel_user_id
        or subscription.limited_traffic_reset_at != reset_at
        or limited_usage_window(subscription, datetime.now(UTC)) != (window_start, offset_bytes)
    ):
        if commit:
            await db.commit()
        return None

    if subscription.limited_usage_start and subscription.limited_usage_start < month_start(now):
        # Закрываем предыдущий месяц перед переносом остатка. Между последним
        # замером и полуночью пользователь мог израсходовать ещё часть пакета.
        if await get_active_limited_traffic_purchases_gb(db, subscription):
            last = datetime.combine(month_start(now), datetime.min.time(), tzinfo=UTC) - timedelta(microseconds=1)
            old_start, old_offset = limited_usage_window(subscription, last)
            final_nodes = await batch.node_bytes(
                api, squad_uuids, panel_user_id, old_start.isoformat(), last.date().isoformat()
            )
            if final_nodes is None:
                if commit:
                    await db.commit()
                return None
            previous = _total_bytes(subscription, final_nodes, old_offset)
            await _allocate_usage(db, subscription, tariff, previous, last)
            await db.flush()
        subscription.limited_node_bytes = None
        subscription.limited_package_used_bytes = 0
        subscription.limited_traffic_used_gb = 0
    total = _total_bytes(subscription, nodes, offset_bytes)
    subscription.limited_usage_start = window_start
    await _allocate_usage(db, subscription, tariff, total, now)
    if commit:
        await db.commit()
    else:
        await db.flush()
    return total / GB_IN_BYTES


def _total_bytes(subscription, nodes, offset_bytes):
    # Один и тот же узел в двух тарифах учитывается один раз. При смене
    # пула уже накопленный расход старых узлов остаётся до конца окна.
    history = dict(subscription.limited_node_bytes or {})
    for node, amount in nodes.items():
        history[node] = max(history.get(node, 0), amount)
    subscription.limited_node_bytes = history
    return max(sum(history.values()) - offset_bytes, round((subscription.limited_traffic_used_gb or 0) * GB_IN_BYTES))


async def push_limited_traffic_usage(
    subscription: Subscription, user, used_gb: float, limit_gb: float, *, is_trial: bool = False
) -> None:
    """Публикует usage LIMITED-пула на сторону панели (``subscription-merger``).

    Remnawave отдаёт в ``subscription-userinfo`` только суммарный расход по
    ВСЕМУ аккаунту (MAIN + LIMITED squad'ы объединены в одном юзере) — панель
    не умеет отдать расход конкретно LIMITED-пула. merger использует эти цифры,
    чтобы дописать отдельную строку в текст ``announce`` подписки и, при
    исчерпанном лимите, маркер в список серверов. ``is_trial`` переключает
    формулировку заголовка анонса на «пробный период» — бот знает это
    достоверно из своей БД, а не гадает по статусу панели. Best-effort:
    недоступность приёмника не должна ронять enforcement-цикл.
    """
    if not settings.SUBSCRIPTION_MERGER_URL or not settings.SUBSCRIPTION_MERGER_TOKEN:
        return

    # remnawave_short_id — суффикс панельного username, не токен подписки.
    # Публичный URL (и путь, который слушает subscription-merger) собирается
    # из remnawave_short_uuid — см. get_subscription_info/get_subscription_link
    # в app/external/remnawave_api.py (GET /api/sub/{short_uuid}).
    token = subscription.remnawave_short_uuid
    if not token or limit_gb <= 0:
        return

    payload = {
        'token': token,
        'used_gb': round(used_gb, 3),
        'limit_gb': limit_gb,
        'username': (user.username or user.full_name or str(user.telegram_id)) if user else None,
        'is_trial': is_trial,
    }
    url = settings.SUBSCRIPTION_MERGER_URL.rstrip('/') + '/usage'
    headers = {'Authorization': f'Bearer {settings.SUBSCRIPTION_MERGER_TOKEN}'}
    timeout = aiohttp.ClientTimeout(total=settings.SUBSCRIPTION_MERGER_REQUEST_TIMEOUT)
    try:
        async with (
            aiohttp.ClientSession(timeout=timeout) as session,
            session.post(url, json=payload, headers=headers) as response,
        ):
            if response.status >= 400:
                body = await response.text()
                logger.warning(
                    '⚠️ subscription-merger отклонил usage LIMITED-пула',
                    status=response.status,
                    body=body[:500],
                )
    except Exception as error:
        logger.warning(
            '⚠️ Не удалось отправить usage LIMITED-пула в subscription-merger',
            error=error,
        )


async def _apply_limited_membership(api, subscription, tariff, panel_user_id: int, *, active: bool) -> bool:
    """Повторить неподтверждённое снятие, не отмечая его выполненным в БД."""
    from app.services.panel_sync import patch_panel_squads, read_panel_user

    limited = get_raw_limited_squad_uuids(tariff)
    main = main_squads_only(subscription.connected_squads, tariff)
    attempts = 1 if active else 2
    for attempt in range(attempts):
        try:
            if not main:
                # Пустой локальный список не даёт разрешения снять основные серверы.
                current = await api.get_user_by_id(panel_user_id)
                if current is None:
                    raise RuntimeError('Panel account unavailable')
                main = main_squads_only(read_panel_user(current).squads, tariff)
            target = main + limited if active else main
            updated = await patch_panel_squads(
                api,
                user_id=panel_user_id,
                squads=target,
                external_squad_uuid=getattr(tariff, 'external_squad_uuid', None),
            )
            if updated is not None and set(read_panel_user(updated).squads) == set(target):
                return True
            raise RuntimeError('Panel did not confirm the requested squads')
        except Exception as error:
            logger.warning(
                'Не подтверждено изменение LIMITED squad',
                subscription_id=subscription.id,
                active=active,
                attempt=attempt + 1,
                error=error,
            )
    return False


async def sync_limited_squad_state(
    api, db: AsyncSession, subscription: Subscription, tariff: Tariff | None, user, *, usage_confirmed: bool = True
) -> bool | None:
    """Снимает/возвращает LIMITED squad на ``activeInternalSquads`` ОСНОВНОГО юзера.

    MAIN squads (``subscription.connected_squads``) никогда не трогаются и не
    переписываются в БД — этот модуль лишь добавляет/убирает LIMITED squad(ы)
    поверх них в самом PATCH-запросе к панели. ``connected_squads`` остаётся
    источником истины для обычной MAIN-синхронизации (``panel_sync``).

    Всегда PATCH'ит актуальный целевой список сквадов — не пропускает запрос
    по тому, что ``subscription.limited_squad_active`` уже "совпадает" с
    вычисленным состоянием. Два случая, из-за которых пропуск ломал фичу:
    у новой/только что мигрированной подписки это поле по умолчанию ``True``
    ещё до того, как панель хоть раз получила LIMITED squad в PATCH'е — то
    есть "совпадение" было бы случайным и squad так и не добавился бы; а
    любая последующая обычная синхронизация подписки (продление и т.п.)
    шлёт панели ``connected_squads`` без LIMITED squad'ов и молча его снимает,
    не трогая это поле — следующий цикл видел бы "без изменений" и не
    восстановил бы доступ. Reconcile, а не delta: дороже по числу PATCH-
    запросов на цикл enforcement-джобы, зато самовосстанавливается после
    любого внешнего расхождения.

    Возвращает новое состояние ``limited_squad_active``, либо ``None``, если
    механика выключена, у подписки нет панельного аккаунта, или PATCH не
    удался (тогда предыдущее состояние сохраняется как было).
    """
    squad_uuids = get_limited_squad_uuids(tariff)
    if not squad_uuids:
        return None

    panel_user_id = resolve_main_panel_user_id(subscription, user)
    if not panel_user_id:
        return None

    # Сериализуем PATCH разных циклов и докупок. Пока читали статистику,
    # другая сессия могла исчерпать квоту или сменить тариф.
    await db.refresh(
        subscription,
        [
            'tariff_id',
            'remnawave_id',
            'connected_squads',
            'limited_squad_active',
            'limited_traffic_used_gb',
            'limited_package_used_bytes',
        ],
        with_for_update=True,
    )
    if subscription.tariff_id != tariff.id or resolve_main_panel_user_id(subscription, user) != panel_user_id:
        await db.commit()
        return None

    effective_limit_gb = await get_effective_limited_traffic_limit_gb(db, subscription, tariff)
    used_gb = limited_display_usage(subscription, tariff)

    # 0 = безлимит (условность, унаследованная от companion-версии — база
    # тарифа 0 означает «лимит не задан», а не «доступ закрыт»).
    should_be_active = effective_limit_gb <= 0 or (usage_confirmed and used_gb < effective_limit_gb)

    previously_active = bool(subscription.limited_squad_active)
    if not await _apply_limited_membership(api, subscription, tariff, panel_user_id, active=should_be_active):
        await db.commit()
        return None

    subscription.limited_squad_active = should_be_active
    await db.flush((subscription,))
    await db.commit()
    if should_be_active != previously_active:
        logger.info(
            '🔀 LIMITED squad переключён',
            subscription_id=subscription.id,
            active=should_be_active,
            used_gb=used_gb,
            limit_gb=effective_limit_gb,
        )
    return should_be_active


async def process_limited_traffic(
    api,
    db: AsyncSession,
    subscription: Subscription,
    tariff: Tariff | None,
    user,
    *,
    batch: LimitedUsageBatch | None = None,
) -> None:
    """Один цикл для подписки: обновить usage, затем при необходимости
    переключить LIMITED squad. Точка входа для периодической enforcement-джобы.

    Best-effort — ошибки здесь не должны ронять весь цикл мониторинга других
    подписок, вызывающий код оборачивает per-subscription try/except.
    """
    measured = await refresh_limited_traffic_usage(api, db, subscription, tariff, user, batch=batch)
    # При недоступной статистике закрываем только лимитный пул до следующего замера.
    await sync_limited_squad_state(api, db, subscription, tariff, user, usage_confirmed=measured is not None)

    limit_gb = await get_effective_limited_traffic_limit_gb(db, subscription, tariff)
    await push_limited_traffic_usage(
        subscription,
        user,
        limited_display_usage(subscription, tariff),
        limit_gb,
        is_trial=bool(subscription.is_trial),
    )


async def deactivate_orphaned_limited_squad(
    api, db: AsyncSession, subscription: Subscription, tariff: Tariff | None, user
) -> bool | None:
    """Снимает LIMITED squad(ы) тарифа с ОСНОВНОГО юзера подписки, чей тариф
    больше не на новой архитектуре, но ``subscription.limited_squad_active``
    всё ещё ``True``.

    Нужна отдельно от ``sync_limited_squad_state``: та гейтится на
    ``is_limited_traffic_enabled(tariff)`` и сразу возвращает ``None``, если
    механика на тарифе выключена — то есть если админ выключил
    ``limited_traffic_enabled`` у тарифа, чьи подписки уже получили LIMITED
    squad, штатный enforcement-цикл (``_load_subscriptions_with_limited_traffic``,
    фильтрующий именно по включённому тарифу) их больше не видит, и доступ
    остаётся навсегда. Эта функция — обратный случай: вызывается ИМЕННО
    когда механика на тарифе уже выключена, list на снятие берёт из
    ``tariff.limited_squad_uuids`` напрямую (тариф мог сохранить список,
    выключив только флаг).

    Если тариф удалён вовсе (``tariff is None``) — снимать нечего, список
    сквадов неизвестен; такая подписка остаётся необработанной (редкий край,
    требует ручного вмешательства).
    """
    if tariff is None:
        return None

    squad_uuids = get_raw_limited_squad_uuids(tariff)
    if not squad_uuids:
        return None

    panel_user_id = resolve_main_panel_user_id(subscription, user)
    if not panel_user_id:
        return None

    if not await _apply_limited_membership(api, subscription, tariff, panel_user_id, active=False):
        return None

    subscription.limited_squad_active = False
    await db.flush((subscription,))
    await db.commit()
    logger.info(
        '🔻 LIMITED squad снят — тариф больше не на новой архитектуре',
        subscription_id=subscription.id,
    )
    return False
