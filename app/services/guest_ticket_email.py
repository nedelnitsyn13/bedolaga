"""Send only a generic alert to the unverified guest address."""

import asyncio
import hashlib

import structlog

from app.cabinet.services.email_service import email_service
from app.database.models import Ticket
from app.services.support_settings_service import SupportSettingsService
from app.utils.cache import RateLimitCache


logger = structlog.get_logger(__name__)


async def notify_guest(ticket: Ticket) -> None:
    try:
        if not ticket.guest_email or not SupportSettingsService.get_user_ticket_notifications_enabled():
            return
        if await RateLimitCache.is_subject_rate_limited(
            hashlib.sha256(ticket.guest_email.casefold().encode()).hexdigest(),
            'guest_ticket_mail',
            limit=5,
            window=3600,
            fail_closed=True,
        ):
            return
        await asyncio.to_thread(
            email_service.send_email,
            ticket.guest_email,
            'Поддержка ответила на ваше обращение',
            '<p>На странице входа откройте «Связаться с поддержкой» в том же браузере, где вы создали обращение.</p>'
            '<p>Если вы не обращались в поддержку, проигнорируйте это письмо.</p>',
        )
    except Exception:
        logger.warning('Guest email notification failed', ticket_id=ticket.id)
