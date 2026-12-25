"""v1.1 identity/admin/invite flows against real MySQL."""

import asyncio
import os
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

pytestmark = pytest.mark.skipif(os.getenv("DEEPRAG_IT") != "1",
                                reason="需要真实MySQL(DEEPRAG_IT=1)")


def _password():
    from src.security.auth import hash_password

    return hash_password("it-password-8")


def test_invite_redeem_single_use_and_email_binding(it_loop_run, fenced_store):
    from src.security.accounts import hash_invite_code
    from src.storage.repositories import UserRepository
    from src.storage.repositories_v11 import InviteRepository

    run = it_loop_run
    inv = InviteRepository(fenced_store)
    raw = "invite-code-" + uuid.uuid4().hex
    invite_id = str(uuid.uuid4())
    run(inv.create(invite_id, hash_invite_code(raw), "admin", email="invited@example.com"))
    wrong = run(inv.redeem_and_create(hash_invite_code(raw), user_id=str(uuid.uuid4()),
                                      tenant_id="default", email="other@example.com", name="x",
                                      password_hash="x"))
    assert wrong == "invalid_invite"
    ok = run(inv.redeem_and_create(hash_invite_code(raw), user_id=str(uuid.uuid4()),
                                   tenant_id="default", email="invited@example.com", name="invited",
                                   password_hash="x"))
    assert ok == "ok"
    user = run(UserRepository(fenced_store).find_by_email("invited@example.com"))
    assert user is not None and user.role == "user" and user.is_active is True
    again = run(inv.redeem_and_create(hash_invite_code(raw), user_id=str(uuid.uuid4()),
                                      tenant_id="default", email="invited2@example.com", name="x",
                                      password_hash="x"))
    assert again == "invalid_invite", "单次邀请码用完即失效"


def test_invite_concurrent_redemption_single_winner(it_loop_run, fenced_store):
    from src.security.accounts import hash_invite_code
    from src.storage.repositories_v11 import InviteRepository

    run = it_loop_run
    inv = InviteRepository(fenced_store)
    raw = "race-code-" + uuid.uuid4().hex
    run(inv.create(str(uuid.uuid4()), hash_invite_code(raw), "admin", max_uses=1))

    async def both():
        return await asyncio.gather(*[
            inv.redeem_and_create(hash_invite_code(raw), user_id=str(uuid.uuid4()), tenant_id="default",
                                  email=f"race-{i}-{uuid.uuid4().hex[:6]}@example.com", name="race",
                                  password_hash="x")
            for i in range(2)
        ])
    results = sorted(run(both()))
    assert results == ["invalid_invite", "ok"], f"并发兑换只允许一个赢家: {results}"


def test_admin_state_password_actions_revoke_tokens_and_messages(it_loop_run, fenced_store, monkeypatch):
    from src.security.auth import create_access_token, get_current_user
    from src.storage.repositories import UserRepository
    from src.storage.repositories_v11 import AccountAdminRepository, AuditLogRepository

    run = it_loop_run
    uid = str(uuid.uuid4())
    email = f"{uid}@example.com"
    run(UserRepository(fenced_store).create(uid, "default", email, "u", _password()))
    admins = AccountAdminRepository(fenced_store)
    token = create_access_token(uid, 0)
    import src.core.lifespan as life
    monkeypatch.setattr(life, "get_mysql", lambda: fenced_store)
    assert run(get_current_user(token=token))["user_id"] == uid
    run(admins.set_active(uid, False))
    with pytest.raises(HTTPException) as disabled:
        run(get_current_user(token=token))
    assert disabled.value.status_code == 401
    run(admins.set_active(uid, True))
    with pytest.raises(HTTPException):
        run(get_current_user(token=token))  # re-enable must not revive old session
    fresh = run(UserRepository(fenced_store).find_by_email(email))
    assert fresh is not None and fresh.token_version >= 2

    new_token = create_access_token(uid, fresh.token_version)
    assert run(get_current_user(token=new_token))["user_id"] == uid
    run(admins.set_password_hash(uid, _password()))
    with pytest.raises(HTTPException):
        run(get_current_user(token=new_token))
    assert run(admins.count_active_admins()) == 0
    run(AuditLogRepository(fenced_store).record("admin", "user.disable", target_type="user", target_id=uid))
    rows = run(AuditLogRepository(fenced_store).list_recent())
    assert rows and rows[0]["action"] == "user.disable" and rows[0]["details"] == {}


def test_admin_bootstrap_cli_creates_active_admin(it_loop_run, fenced_store, monkeypatch):
    import src.core.config as config
    from src.cli.admin import _run
    from src.storage.repositories import UserRepository
    from src.storage.repositories_v11 import AccountAdminRepository

    # CLI builds its own MySQLStore from Settings; point the real test store's cfg at this DB.
    s = config.get_settings()
    monkeypatch.setattr(s, "mysql_host", fenced_store.host)
    monkeypatch.setattr(s, "mysql_port", fenced_store.port)
    monkeypatch.setattr(s, "mysql_database", fenced_store.db)
    monkeypatch.setattr(s, "mysql_db", fenced_store.db)
    monkeypatch.setattr(s, "mysql_user", fenced_store.user)
    monkeypatch.setattr(s, "mysql_password", fenced_store.password)
    monkeypatch.setattr(config, "_settings", s)
    email = f"admin-{uuid.uuid4().hex[:8]}@example.com"
    rc = _run(SimpleNamespace(email=email, name="Admin", password="Admin-Pass-123!"))
    assert rc == 0
    user = it_loop_run(UserRepository(fenced_store).find_by_email(email))
    assert user is not None and user.role == "admin" and user.is_active
    assert it_loop_run(AccountAdminRepository(fenced_store).count_active_admins()) == 1
