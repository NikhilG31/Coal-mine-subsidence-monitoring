"""Item 2 test suite: Per-user Telegram credentials, encryption at rest, masking, and test endpoint."""
import logging
import httpx
import pytest
from cryptography.fernet import Fernet

from app import config
from app.models.audit_log import AuditLog
from app.models.company import Company
from app.models.mine import Mine
from app.models.tunnel import Tunnel
from app.models.user import User, UserMine
from app.models.user_notification_settings import UserNotificationSettings
from app.models.user_tunnel import UserTunnel
from app.routers.notifications import set_telegram_transport
from app.security.crypto import decrypt_secret, encrypt_secret, mask_bot_token
from app.security.passwords import hash_password
from app.security.rate_limit import clear_all_rate_limits
from app.security.roles import (
    ROLE_ENGINEER,
    ROLE_FOREMAN,
    ROLE_MANAGER,
    ROLE_MINER,
    ROLE_SAFETY_OFFICER,
)
from app.security.tokens import COOKIE_NAME, create_session_token
from app.services.audit import record_audit
from app.services.notification_service import get_telegram_recipients

FAKE_BOT_TOKEN = "123456789:ABCDEFghijklmnopQRSTuvwxyz_12345"
FAKE_CHAT_ID = "987654321"


def _login(client, user_id: int) -> None:
    client.cookies.set(COOKIE_NAME, create_session_token(user_id))


def _seed_env(db):
    comp = Company(name="Tg Coal", name_normalized="tg coal")
    db.add(comp)
    db.flush()

    mine = Mine(company_id=comp.id, name="Tg Mine", status="active", method="underground")
    db.add(mine)
    db.flush()

    tun1 = Tunnel(mine_id=mine.id, name="Tunnel A", code="TA")
    tun2 = Tunnel(mine_id=mine.id, name="Tunnel B", code="TB")
    db.add_all([tun1, tun2])
    db.flush()

    users = {}
    for role in (ROLE_MANAGER, ROLE_SAFETY_OFFICER, ROLE_ENGINEER, ROLE_FOREMAN, ROLE_MINER):
        u = User(
            company_id=comp.id,
            username=f"tg_{role}",
            password_hash=hash_password("Pass@2026!"),
            full_name=f"User {role}",
            role=role,
            active=True,
        )
        db.add(u)
        db.flush()
        db.add(UserMine(user_id=u.id, mine_id=mine.id))
        users[role] = u

    # Extra worker in mine but assigned to Tunnel B only
    miner_b = User(
        company_id=comp.id,
        username="tg_miner_b",
        password_hash=hash_password("Pass@2026!"),
        full_name="Miner B",
        role=ROLE_MINER,
        active=True,
    )
    db.add(miner_b)
    db.flush()
    db.add(UserMine(user_id=miner_b.id, mine_id=mine.id))
    db.add(UserTunnel(user_id=users[ROLE_MINER].id, tunnel_id=tun1.id))
    db.add(UserTunnel(user_id=miner_b.id, tunnel_id=tun2.id))

    # Other company user
    comp2 = Company(name="Other Coal", name_normalized="other coal")
    db.add(comp2)
    db.flush()
    other_mgr = User(
        company_id=comp2.id,
        username="tg_other_mgr",
        password_hash=hash_password("Pass@2026!"),
        full_name="Other Mgr",
        role=ROLE_MANAGER,
        active=True,
    )
    db.add(other_mgr)
    db.commit()

    return {
        "comp": comp,
        "mine": mine,
        "tun1": tun1,
        "tun2": tun2,
        "users": users,
        "miner_b": miner_b,
        "other_mgr": other_mgr,
    }


def test_global_telegram_token_removed_and_encryption_key_validated(monkeypatch):
    """Global TELEGRAM_BOT_TOKEN is removed from config; TELEGRAM_ENCRYPTION_KEY fails fast."""
    assert not hasattr(config, "TELEGRAM_BOT_TOKEN")

    monkeypatch.setattr(config, "TELEGRAM_ENCRYPTION_KEY", "")
    with pytest.raises(ValueError):
        config.validate_telegram_encryption_key()

    monkeypatch.setattr(config, "TELEGRAM_ENCRYPTION_KEY", "CHANGE_ME_INVALID")
    with pytest.raises(ValueError):
        config.validate_telegram_encryption_key()

    monkeypatch.setattr(config, "TELEGRAM_ENCRYPTION_KEY", "not-a-valid-fernet-key")
    with pytest.raises(ValueError):
        config.validate_telegram_encryption_key()

    monkeypatch.setattr(config, "TELEGRAM_ENCRYPTION_KEY", Fernet.generate_key().decode("utf-8"))
    config.validate_telegram_encryption_key()


def test_crypto_roundtrip_and_masking():
    """Tokens encrypt/decrypt losslessly and mask cleanly without revealing secret middle."""
    enc = encrypt_secret(FAKE_BOT_TOKEN)
    assert enc != FAKE_BOT_TOKEN
    assert FAKE_BOT_TOKEN not in enc
    assert decrypt_secret(enc) == FAKE_BOT_TOKEN

    masked = mask_bot_token(FAKE_BOT_TOKEN)
    assert masked == "123456789:****2345"
    assert "ABCDEF" not in masked


def test_worker_can_manage_own_telegram_and_isolation(client, db):
    """Any authenticated user (including miner) can read/save/update/clear only their own settings."""
    env = _seed_env(db)
    miner = env["users"][ROLE_MINER]
    foreman = env["users"][ROLE_FOREMAN]

    # Unauthenticated blocked
    client.cookies.clear()
    assert client.get("/api/notifications/config").status_code == 401

    # Miner initial config -> unconfigured
    _login(client, miner.id)
    r0 = client.get("/api/notifications/config")
    assert r0.status_code == 200
    assert r0.json()["configured"] is False
    assert r0.json()["bot_token_masked"] is None

    # Invalid format rejected
    r_bad_tok = client.put(
        "/api/notifications/config",
        json={"bot_token": "badtoken", "chat_id": FAKE_CHAT_ID, "enabled": True},
    )
    assert r_bad_tok.status_code == 422

    r_bad_chat = client.put(
        "/api/notifications/config",
        json={"bot_token": FAKE_BOT_TOKEN, "chat_id": "invalid chat!", "enabled": True},
    )
    assert r_bad_chat.status_code == 422

    # Valid save by miner
    r_save = client.put(
        "/api/notifications/config",
        json={"bot_token": FAKE_BOT_TOKEN, "chat_id": FAKE_CHAT_ID, "enabled": True},
    )
    assert r_save.status_code == 200
    body = r_save.json()
    assert body["configured"] is True
    assert body["enabled"] is True
    assert body["bot_token_masked"] == "123456789:****2345"
    assert body["chat_id"] == FAKE_CHAT_ID
    assert FAKE_BOT_TOKEN not in str(body)

    # Stored encrypted at rest in DB
    db.expire_all()
    row = db.query(UserNotificationSettings).filter(UserNotificationSettings.user_id == miner.id).first()
    assert row is not None
    assert row.telegram_bot_token_enc != FAKE_BOT_TOKEN
    assert FAKE_BOT_TOKEN not in row.telegram_bot_token_enc
    assert decrypt_secret(row.telegram_bot_token_enc) == FAKE_BOT_TOKEN

    # Audit log never contains raw token or chat_id
    audits = db.query(AuditLog).filter(AuditLog.action == "notification.user_config_update").all()
    assert len(audits) == 1
    assert FAKE_BOT_TOKEN not in (audits[0].detail or "")
    assert FAKE_CHAT_ID not in (audits[0].detail or "")

    # Update chat_id without resending bot_token preserves existing encrypted token
    r_upd = client.put(
        "/api/notifications/config",
        json={"chat_id": "-100123456789", "enabled": True},
    )
    assert r_upd.status_code == 200
    assert r_upd.json()["configured"] is True
    assert r_upd.json()["chat_id"] == "-100123456789"
    assert r_upd.json()["bot_token_masked"] == "123456789:****2345"

    # Foreman sees ONLY foreman's own config (still unconfigured)
    _login(client, foreman.id)
    r_other = client.get("/api/notifications/config")
    assert r_other.status_code == 200
    assert r_other.json()["configured"] is False

    # Miner clears config
    _login(client, miner.id)
    r_del = client.delete("/api/notifications/config")
    assert r_del.status_code == 200
    assert r_del.json()["configured"] is False
    assert db.query(UserNotificationSettings).filter(UserNotificationSettings.user_id == miner.id).count() == 0


def test_user_telegram_test_endpoint_diagnostics(client, db, caplog):
    """POST /api/notifications/test handles unconfigured, 200 OK, 401 token, 400 chat, network errors cleanly."""
    env = _seed_env(db)
    miner = env["users"][ROLE_MINER]
    _login(client, miner.id)
    clear_all_rate_limits()

    # Without config -> 400
    assert client.post("/api/notifications/test").status_code == 400

    # Save valid credentials
    client.put(
        "/api/notifications/config",
        json={"bot_token": FAKE_BOT_TOKEN, "chat_id": FAKE_CHAT_ID, "enabled": True},
    )

    captured_urls = []
    try:
        # 1. Success -> HTTP 200 to api.telegram.org
        def _ok(req: httpx.Request):
            captured_urls.append(str(req.url))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

        set_telegram_transport(httpx.MockTransport(_ok))
        with caplog.at_level(logging.DEBUG):
            r_ok = client.post("/api/notifications/test")
        assert r_ok.status_code == 200
        assert r_ok.json() == {"ok": True, "detail": "HTTP 200"}
        assert len(captured_urls) == 1
        assert captured_urls[0] == f"https://api.telegram.org/bot{FAKE_BOT_TOKEN}/sendMessage"
        assert FAKE_BOT_TOKEN not in caplog.text

        # 2. Invalid bot token -> 401
        set_telegram_transport(
            httpx.MockTransport(lambda req: httpx.Response(401, json={"ok": False, "description": "Unauthorized"}))
        )
        r_401 = client.post("/api/notifications/test")
        assert r_401.status_code == 200
        assert r_401.json()["ok"] is False
        assert "Invalid Telegram bot token" in r_401.json()["detail"]

        # 3. Wrong chat ID -> 400
        set_telegram_transport(
            httpx.MockTransport(
                lambda req: httpx.Response(400, json={"ok": False, "description": "Bad Request: chat not found"})
            )
        )
        r_400 = client.post("/api/notifications/test")
        assert r_400.status_code == 200
        assert r_400.json()["ok"] is False
        assert "Wrong chat ID" in r_400.json()["detail"]
        assert "chat not found" in r_400.json()["detail"]

        # 4. Network timeout error
        def _timeout(req):
            raise httpx.ConnectTimeout("timed out")

        set_telegram_transport(httpx.MockTransport(_timeout))
        r_net = client.post("/api/notifications/test")
        assert r_net.status_code == 200
        assert r_net.json()["ok"] is False
        assert "ConnectTimeout" in r_net.json()["detail"]
        assert FAKE_BOT_TOKEN not in r_net.text
    finally:
        set_telegram_transport(None)


def test_audit_sanitizer_strips_bot_token(db):
    """Audit sanitizer automatically redacts Telegram bot token keys."""
    env = _seed_env(db)
    mgr = env["users"][ROLE_MANAGER]
    record_audit(
        db=db,
        user=mgr,
        action="test.sanitize",
        entity="test",
        detail={"bot_token": FAKE_BOT_TOKEN, "telegram_bot_token": FAKE_BOT_TOKEN, "safe": "ok"},
        company_id=env["comp"].id,
    )
    db.commit()
    row = db.query(AuditLog).filter(AuditLog.action == "test.sanitize").first()
    assert FAKE_BOT_TOKEN not in str(row.detail or "")
    assert "bot_token" not in (row.detail or {})
    assert "telegram_bot_token" not in (row.detail or {})
    assert "ok" in str(row.detail or "")


def test_telegram_recipient_targeting_by_role_and_tunnel(db, caplog):
    """Superiors and unassigned-tunnel workers get mine alerts; tunnel-assigned workers filter on Watch/Warning but override on Critical/SOS."""
    env = _seed_env(db)
    mine, tun1, tun2 = env["mine"], env["tun1"], env["tun2"]
    mgr = env["users"][ROLE_MANAGER]
    safety = env["users"][ROLE_SAFETY_OFFICER]
    miner_a = env["users"][ROLE_MINER]
    miner_b = env["miner_b"]
    foreman_no_tunnel = env["users"][ROLE_FOREMAN]
    other_mgr = env["other_mgr"]

    for u in (mgr, safety, miner_a, miner_b, foreman_no_tunnel, other_mgr):
        db.add(
            UserNotificationSettings(
                user_id=u.id,
                telegram_bot_token_enc=encrypt_secret(FAKE_BOT_TOKEN),
                telegram_bot_token_masked=mask_bot_token(FAKE_BOT_TOKEN),
                telegram_chat_id=f"{u.id}0000",
                telegram_enabled=True,
            )
        )
    db.commit()

    # Watch (level=1) in tun1 -> superiors (mgr, safety) + miner_a (tun1) + foreman_no_tunnel (no tunnel restriction)
    with caplog.at_level(logging.INFO):
        recips_tun1 = {
            r.user_id
            for r in get_telegram_recipients(db, mine.id, tunnel_id=tun1.id, level=1, event_type="escalation", event_id=10)
        }
    assert recips_tun1 == {mgr.id, safety.id, miner_a.id, foreman_no_tunnel.id}
    assert f"user_id={miner_b.id}" in caplog.text
    assert "decision=excluded" in caplog.text
    assert FAKE_BOT_TOKEN not in caplog.text
    assert f"{miner_a.id}0000" not in caplog.text

    # Watch (level=1) in tun2 -> superiors (mgr, safety) + miner_b (tun2) + foreman_no_tunnel
    recips_tun2 = {r.user_id for r in get_telegram_recipients(db, mine.id, tunnel_id=tun2.id, level=1)}
    assert recips_tun2 == {mgr.id, safety.id, miner_b.id, foreman_no_tunnel.id}

    # Unplaced node at Watch (level=1) -> superiors + foreman_no_tunnel (no tunnel restriction); NOT tunnel-restricted workers
    recips_unplaced_watch = {r.user_id for r in get_telegram_recipients(db, mine.id, tunnel_id=None, level=1)}
    assert recips_unplaced_watch == {mgr.id, safety.id, foreman_no_tunnel.id}

    # Safety override: Critical (level=3) and SOS notify ALL active mine workers regardless of tunnel/placement
    recips_crit_tun2 = {r.user_id for r in get_telegram_recipients(db, mine.id, tunnel_id=tun2.id, level=3)}
    assert recips_crit_tun2 == {mgr.id, safety.id, miner_a.id, miner_b.id, foreman_no_tunnel.id}

    recips_sos_unplaced = {r.user_id for r in get_telegram_recipients(db, mine.id, tunnel_id=None, event_type="sos")}
    assert recips_sos_unplaced == {mgr.id, safety.id, miner_a.id, miner_b.id, foreman_no_tunnel.id}
