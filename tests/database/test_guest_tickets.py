from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.cabinet.routes import admin_tickets, guest_tickets as guest
from app.database.models import Ticket, TicketMessage, TicketNotification, User
from app.services.guest_ticket_email import email_service
from app.services.support_settings_service import SupportSettingsService
from tests.fixtures.postgres_db import postgres_sessions


@pytest.mark.postgres
async def test_guest_conversation(postgres_database, monkeypatch):
    tables = [m.__table__ for m in (User, Ticket, TicketMessage, TicketNotification)]
    async with postgres_sessions(postgres_database, tables) as (db, staff):
        app = FastAPI()
        app.include_router(guest.router)

        async def session():
            db.expire_all()
            try:
                yield db
            finally:
                await db.rollback()

        app.dependency_overrides[guest.get_cabinet_db] = session
        limit = AsyncMock(return_value=False)
        monkeypatch.setattr(guest.RateLimitCache, 'is_ip_rate_limited', limit)
        monkeypatch.setattr(guest.RateLimitCache, 'is_subject_rate_limited', AsyncMock(return_value=False))
        monkeypatch.setattr(SupportSettingsService, 'is_tickets_enabled', lambda: True)
        monkeypatch.setattr(SupportSettingsService, 'get_user_ticket_notifications_enabled', lambda: True)
        monkeypatch.setattr(SupportSettingsService, 'get_cabinet_admin_notifications_enabled', lambda: True)
        for name in [
            'notify_admins_about_new_ticket',
            'notify_admins_about_ticket_reply',
            'notify_admins_new_ticket',
            'notify_admins_ticket_reply',
        ]:
            monkeypatch.setattr(guest, name, AsyncMock())
        mail = Mock()
        monkeypatch.setattr(email_service, 'send_email', mail)
        admin = User(id=10, first_name='Admin', telegram_id=101)
        staff.add(admin)
        await staff.commit()
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test/') as client:
            payload = {'email': 'reader@example.org', 'title': 'Registration', 'message': 'Help'}
            created = await client.post('/guest-tickets', json=payload)
            assert created.status_code == 200, created.text
            assert created.headers['cache-control'] == 'no-store'
            data = created.json()
            guest.notify_admins_new_ticket.assert_awaited_once()
            ticket = await staff.get(Ticket, data['id'])
            assert ticket.user_id is None and ticket.guest_token_hash == guest.digest(data['token'])
            access = {'token': data['token']}
            for path in ('read', 'reply'):
                bad = {'token': 'x' * 43}
                if path == 'reply':
                    bad['message'] = 'bad'
                assert (await client.post('guest-tickets/' + path, json=bad)).status_code == 404
            await admin_tickets.reply_to_ticket(
                ticket.id, admin_tickets.AdminReplyRequest(message='private answer'), admin, staff
            )
            mail.assert_called_once()
            assert mail.call_args.args[0] == payload['email']
            assert 'private answer' not in str(mail.call_args) and data['token'] not in str(mail.call_args)
            read = (await client.post('guest-tickets/read', json=access)).json()
            assert read['messages'][-1]['text'] == 'private answer'
            assert 'token' not in read and payload['email'] not in str(read)
            reply = {**access, 'message': 'thanks'}
            assert (await client.post('guest-tickets/reply', json=reply)).json()['messages'][-1]['text'] == 'thanks'
            guest.notify_admins_ticket_reply.assert_awaited_once()
            ticket.user_reply_block_permanent = True
            await staff.commit()
            assert (await client.post('guest-tickets/reply', json=reply)).status_code == 403
            ticket.user_reply_block_permanent = False
            ticket.status = 'closed'
            await staff.commit()
            assert (await client.post('guest-tickets/reply', json=reply)).status_code == 403
            ticket.created_at = datetime.now(UTC) - timedelta(days=31)
            await staff.commit()
            assert (await client.post('guest-tickets/read', json=access)).status_code == 404
            limit.return_value = True
            assert (await client.post('/guest-tickets', json=payload)).status_code == 429
            monkeypatch.setattr(SupportSettingsService, 'is_tickets_enabled', lambda: False)
            assert (await client.post('/guest-tickets', json=payload)).status_code == 403
