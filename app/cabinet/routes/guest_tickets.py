"""Public text chat scoped to one guest ticket. No account or email lookup."""

import hashlib
import secrets
from datetime import UTC, datetime, timedelta

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, EmailStr, Field, SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.cabinet.dependencies import get_cabinet_db
from app.cabinet.ip_utils import get_client_ip
from app.cabinet.routes.tickets import _ensure_tickets_enabled
from app.cabinet.routes.websocket import notify_admins_new_ticket, notify_admins_ticket_reply
from app.database.crud.ticket_notification import TicketNotificationCRUD
from app.database.models import Ticket, TicketMessage
from app.handlers.tickets import notify_admins_about_new_ticket, notify_admins_about_ticket_reply
from app.utils.cache import RateLimitCache


logger = structlog.get_logger(__name__)
router = APIRouter(prefix='/guest-tickets', tags=['Guest support'])


class NewTicket(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra='forbid')
    email: EmailStr = Field(max_length=254)
    title: str = Field(min_length=1, max_length=140)
    message: str = Field(min_length=1, max_length=3000)


class Access(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra='forbid')
    token: SecretStr = Field(min_length=43, max_length=43)


class Reply(Access):
    message: str = Field(min_length=1, max_length=3000)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


async def _guard(request: Request, response: Response, action: str, limit: int, window: int = 60) -> None:
    _ensure_tickets_enabled()
    response.headers['Cache-Control'] = 'no-store'
    if await RateLimitCache.is_ip_rate_limited(get_client_ip(request), action, limit, window, fail_closed=True):
        raise HTTPException(429, 'Too many requests')


async def _lookup(db: AsyncSession, access: Access, *, lock: bool = False) -> Ticket:
    query = (
        select(Ticket)
        .where(
            Ticket.guest_token_hash == digest(access.token.get_secret_value()),
            Ticket.source == 'guest',
            Ticket.user_id.is_(None),
            Ticket.created_at > datetime.now(UTC) - timedelta(days=30),
        )
        .options(selectinload(Ticket.messages))
    )
    if lock:
        query = query.with_for_update()
    ticket = await db.scalar(query)
    if ticket is None:
        raise HTTPException(404, 'Ticket unavailable')
    return ticket


def _view(ticket: Ticket) -> dict:
    return {
        'id': ticket.id,
        'title': ticket.title,
        'closed': ticket.is_closed,
        'blocked': ticket.is_user_reply_blocked,
        'messages': [
            {
                'id': m.id,
                'admin': m.is_from_admin,
                'text': m.message_text or m.media_caption or '',
                'media': m.has_media,
            }
            for m in ticket.messages
        ],
    }


async def _notify(db: AsyncSession, ticket: Ticket, reply: str | None = None) -> None:
    try:
        if reply is None:
            await notify_admins_about_new_ticket(ticket, db)
        else:
            await notify_admins_about_ticket_reply(ticket, reply, db)
    except Exception:
        logger.warning('Guest Telegram alert failed', ticket_id=ticket.id)
    try:
        if reply is None:
            if await TicketNotificationCRUD.create_admin_notification_for_new_ticket(db, ticket):
                await notify_admins_new_ticket(ticket.id, ticket.title, None)
        elif await TicketNotificationCRUD.create_admin_notification_for_user_reply(db, ticket, reply):
            await notify_admins_ticket_reply(ticket.id, reply, None)
    except Exception:
        logger.warning('Guest cabinet alert failed', ticket_id=ticket.id)


@router.post('')
async def create_guest_ticket(
    data: NewTicket, request: Request, response: Response, db: AsyncSession = Depends(get_cabinet_db)
):
    await _guard(request, response, 'guest_create', 4, 3600)
    if await RateLimitCache.is_subject_rate_limited(
        digest(data.email.casefold()), 'guest_create', 3, 3600, fail_closed=True
    ):
        raise HTTPException(429, 'Too many requests')
    token = secrets.token_urlsafe(32)
    ticket = Ticket(
        source='guest',
        title='[Гость] ' + data.title,
        guest_email=data.email,
        guest_token_hash=digest(token),
        status='open',
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    ticket.messages.append(TicketMessage(message_text=data.message, is_from_admin=False))
    db.add(ticket)
    await db.commit()
    await db.refresh(ticket, ['messages'])
    result = {**_view(ticket), 'token': token}
    await _notify(db, ticket)
    return result


@router.post('/read')
async def read_guest_ticket(
    data: Access, request: Request, response: Response, db: AsyncSession = Depends(get_cabinet_db)
):
    await _guard(request, response, 'guest_read', 120)
    return _view(await _lookup(db, data))


@router.post('/reply')
async def reply_guest_ticket(
    data: Reply, request: Request, response: Response, db: AsyncSession = Depends(get_cabinet_db)
):
    await _guard(request, response, 'guest_reply', 10)
    ticket = await _lookup(db, data, lock=True)
    if ticket.is_closed or ticket.is_user_reply_blocked:
        raise HTTPException(403, 'Replies disabled')
    if await RateLimitCache.is_subject_rate_limited(ticket.guest_token_hash, 'guest_reply', 30, 3600, fail_closed=True):
        raise HTTPException(429, 'Too many requests')
    ticket.messages.append(TicketMessage(message_text=data.message, is_from_admin=False))
    ticket.status = 'open'
    ticket.updated_at = datetime.now(UTC)
    ticket.last_sla_reminder_at = None
    await db.commit()
    await db.refresh(ticket, ['messages'])
    result = _view(ticket)
    await _notify(db, ticket, data.message)
    return result
