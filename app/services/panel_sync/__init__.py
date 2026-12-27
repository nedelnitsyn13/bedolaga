"""Синхронизация бот ↔ панель Remnawave.

Единственное место, где живут правила: жива ли подписка, что отправлять в панель,
как найти там аккаунт, что писать обратно в базу. До этого пакета правила жили
копиями в тринадцати местах, и каждое расхождение между копиями рано или поздно
всплывало отдельным багом — то дата окончания, то снятая блокировка.

Прямые вызовы ``api.create_user``/``api.update_user`` за пределами пакета
запрещены, сторож — ``tests/services/panel_sync/test_no_bypass.py``.
"""

from app.services.panel_sync.expiry import panel_date_is_closing, panel_expire_at, stale_panel_expire_at
from app.services.panel_sync.identity import (
    PanelAccountOwnedByAnotherUser,
    PanelIdentity,
    PanelOwner,
    find_foreign_panel_owner,
    link_subscription_panel_identity,
    panel_id_is_free_for,
    resolve_panel_identity,
    should_create_panel_account,
    user_panel_id_is_free_for,
)
from app.services.panel_sync.liveness import is_subscription_expired, is_subscription_live
from app.services.panel_sync.payload import PanelPayload, build_panel_payload
from app.services.panel_sync.projection import (
    ADMIN_PULL,
    BULK_SNAPSHOT,
    GRACE_MARKER_FIELDS,
    ROUTINE,
    WEBHOOK,
    PanelSnapshot,
    ProjectionPolicy,
    panel_date_behind_paid_renewal,
    panel_date_is_grace_overlay,
    panel_date_is_grace_tail,
    panel_status_for_new_subscription,
    panel_traffic_limit_behind_paid_purchase,
    project_onto_subscription,
    read_panel_user,
)
from app.services.panel_sync.runner import SyncStats, push_all_subscriptions
from app.services.panel_sync.tags import normalize_panel_tag, resolve_panel_user_tag
from app.services.panel_sync.traffic_strategy import get_traffic_reset_strategy
from app.services.panel_sync.writer import (
    PanelWriteResult,
    disable_companion_account,
    patch_panel_account,
    patch_panel_squads,
    push_subscription,
    remove_companion_device,
    reset_companion_devices,
    rotate_subscription_link,
    sync_companion_device_limit,
    write_companion_account,
)


__all__ = [
    'ADMIN_PULL',
    'BULK_SNAPSHOT',
    'GRACE_MARKER_FIELDS',
    'ROUTINE',
    'WEBHOOK',
    'PanelAccountOwnedByAnotherUser',
    'PanelIdentity',
    'PanelOwner',
    'PanelPayload',
    'PanelSnapshot',
    'PanelWriteResult',
    'ProjectionPolicy',
    'SyncStats',
    'build_panel_payload',
    'disable_companion_account',
    'find_foreign_panel_owner',
    'get_traffic_reset_strategy',
    'is_subscription_expired',
    'is_subscription_live',
    'link_subscription_panel_identity',
    'normalize_panel_tag',
    'panel_date_behind_paid_renewal',
    'panel_date_is_closing',
    'panel_date_is_grace_overlay',
    'panel_date_is_grace_tail',
    'panel_expire_at',
    'panel_id_is_free_for',
    'panel_status_for_new_subscription',
    'panel_traffic_limit_behind_paid_purchase',
    'patch_panel_account',
    'patch_panel_squads',
    'project_onto_subscription',
    'push_all_subscriptions',
    'push_subscription',
    'read_panel_user',
    'remove_companion_device',
    'reset_companion_devices',
    'resolve_panel_identity',
    'resolve_panel_user_tag',
    'rotate_subscription_link',
    'should_create_panel_account',
    'stale_panel_expire_at',
    'sync_companion_device_limit',
    'user_panel_id_is_free_for',
    'write_companion_account',
]
