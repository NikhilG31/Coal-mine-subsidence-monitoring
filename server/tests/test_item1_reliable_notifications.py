"""Item 1 test suite: Reliable danger-level & SOS notifications via server classification."""
import datetime
import logging
from unittest.mock import patch

import httpx

from app.models.company import Company
from app.models.gateway import Gateway
from app.models.hazard_event import HazardEvent
from app.models.mine import Mine
from app.models.node import Node
from app.models.notification_log import NotificationLog
from app.models.tunnel import Tunnel
from app.models.user import User, UserMine
from app.models.user_notification_settings import UserNotificationSettings
from app.models.user_tunnel import UserTunnel
from app.security.crypto import encrypt_secret, mask_bot_token
from app.security.passwords import hash_password
from app.security.roles import (
    ROLE_ENGINEER,
    ROLE_FOREMAN,
    ROLE_MANAGER,
    ROLE_MINER,
)
from app.services.gateway_keys import hash_key
from app.services.notification_worker import run_notification_cycle
from app.services.packet_codec import pack_gateway_packet
from app.watchdog_runner import runner as watchdog_runner

FAKE_TOKEN_MGR = "11111111:MGR_SECRET_TOKEN_1234567890"
FAKE_TOKEN_MINER_A = "22222222:MINERA_SECRET_TOKEN_123456"
FAKE_TOKEN_MINER_B = "33333333:MINERB_SECRET_TOKEN_123456"


def _add_tg(db, user_id: int, token: str, chat_id: str):
    db.add(
        UserNotificationSettings(
            user_id=user_id,
            telegram_bot_token_enc=encrypt_secret(token),
            telegram_bot_token_masked=mask_bot_token(token),
            telegram_chat_id=chat_id,
            telegram_enabled=True,
        )
    )


def _setup_mine(db):
    comp = Company(name="Reliable Coal", name_normalized="reliable coal")
    db.add(comp)
    db.flush()

    mine = Mine(company_id=comp.id, name="Reliable Pit", status="active", method="underground")
    db.add(mine)
    db.flush()

    tun_a = Tunnel(mine_id=mine.id, name="North Drift", code="ND1")
    tun_b = Tunnel(mine_id=mine.id, name="South Drift", code="SD1")
    db.add_all([tun_a, tun_b])
    db.flush()

    gw = Gateway(
        mac="AA:11:22:33:44:55",
        mine_id=mine.id,
        name="GW-1",
        api_key_hash=hash_key("rel_gw_key"),
        active=True,
    )
    db.add(gw)
    db.flush()

    node = Node(
        gateway_id=gw.id,
        node_no=1,
        tunnel_id=tun_a.id,
        lat=23.75,
        lon=86.42,
        status="normal",
    )
    unplaced_node = Node(
        gateway_id=gw.id,
        node_no=2,
        tunnel_id=None,
        lat=None,
        lon=None,
        status="normal",
    )
    db.add_all([node, unplaced_node])
    db.flush()

    mgr = User(
        company_id=comp.id,
        username="rel_mgr",
        password_hash=hash_password("Pass@2026!"),
        full_name="Rel Manager",
        role=ROLE_MANAGER,
        active=True,
    )
    eng = User(
        company_id=comp.id,
        username="rel_eng",
        password_hash=hash_password("Pass@2026!"),
        full_name="Rel Engineer",
        role=ROLE_ENGINEER,
        active=True,
    )
    miner_a = User(
        company_id=comp.id,
        username="rel_miner_a",
        password_hash=hash_password("Pass@2026!"),
        full_name="Miner A",
        role=ROLE_MINER,
        active=True,
    )
    miner_b = User(
        company_id=comp.id,
        username="rel_miner_b",
        password_hash=hash_password("Pass@2026!"),
        full_name="Miner B",
        role=ROLE_MINER,
        active=True,
    )
    foreman_no_tun = User(
        company_id=comp.id,
        username="rel_foreman",
        password_hash=hash_password("Pass@2026!"),
        full_name="Foreman No Tunnel",
        role=ROLE_FOREMAN,
        active=True,
    )
    db.add_all([mgr, eng, miner_a, miner_b, foreman_no_tun])
    db.flush()

    db.add_all(
        [
            UserMine(user_id=mgr.id, mine_id=mine.id),
            UserMine(user_id=eng.id, mine_id=mine.id),
            UserMine(user_id=miner_a.id, mine_id=mine.id),
            UserMine(user_id=miner_b.id, mine_id=mine.id),
            UserMine(user_id=foreman_no_tun.id, mine_id=mine.id),
            UserTunnel(user_id=miner_a.id, tunnel_id=tun_a.id),
            UserTunnel(user_id=miner_b.id, tunnel_id=tun_b.id),
        ]
    )

    _add_tg(db, mgr.id, FAKE_TOKEN_MGR, "100001")
    _add_tg(db, miner_a.id, FAKE_TOKEN_MINER_A, "100002")
    _add_tg(db, miner_b.id, FAKE_TOKEN_MINER_B, "100003")
    _add_tg(db, foreman_no_tun.id, "44444444:FOREMAN_SECRET_TOKEN_1234", "100004")

    # Cross-company user who also configured Telegram must NEVER be notified
    comp2 = Company(name="Foreign Coal", name_normalized="foreign coal")
    db.add(comp2)
    db.flush()
    foreign_mgr = User(
        company_id=comp2.id,
        username="foreign_mgr",
        password_hash=hash_password("Pass@2026!"),
        full_name="Foreign Manager",
        role=ROLE_MANAGER,
        active=True,
    )
    db.add(foreign_mgr)
    db.flush()
    _add_tg(db, foreign_mgr.id, "55555555:FOREIGN_SECRET_TOKEN_1234", "100005")
    db.commit()

    return {
        "mine": mine,
        "gw": gw,
        "node": node,
        "unplaced": unplaced_node,
        "mgr": mgr,
        "miner_a": miner_a,
        "miner_b": miner_b,
        "foreman_no_tun": foreman_no_tun,
        "foreign_mgr": foreign_mgr,
    }


def test_escalation_uses_server_level_and_notifies_once_per_step(client, db, freeze_clock):
    """0->1->2->3 escalations notify eligible recipients once per step; Critical safety override includes all mine workers."""
    env = _setup_mine(db)
    gw, node = env["gw"], env["node"]
    mgr, miner_a, miner_b, foreman_no_tun = (
        env["mgr"],
        env["miner_a"],
        env["miner_b"],
        env["foreman_no_tun"],
    )
    headers = {"Content-Type": "application/octet-stream", "X-Gateway-Key": "rel_gw_key"}

    t0 = datetime.datetime(2030, 6, 1, 8, 0, tzinfo=datetime.timezone.utc)
    freeze_clock(t0)

    def _send(dt_s: int, counter: int, tilt_x: float, node_level_spoof: int = 0):
        freeze_clock(t0 + datetime.timedelta(seconds=dt_s))
        pkt = pack_gateway_packet(
            gw.mac,
            node.node_no,
            counter,
            tilt_x,
            0.0,
            0.0,
            False,
            3.85,
            85.0,
            danger_level=node_level_spoof,
        )
        assert client.post("/api/ingest", content=pkt, headers=headers).status_code == 200

    # 1. Normal baseline (level 0, tilt 0.1 < 0.5) -> 0 notifications even when spoofed danger_level=3
    _send(0, 1, 0.1, node_level_spoof=3)
    assert db.query(NotificationLog).count() == 0

    # 2. Escalate 0 -> 1 WATCH (tilt 0.6 deg) in Tunnel A -> mgr + miner_a + foreman_no_tun (3 recipients; miner_b excluded)
    watchdog_runner.notify_event.clear()
    _send(10, 2, 0.6, node_level_spoof=0)
    assert watchdog_runner.notify_event.is_set()
    rows_w = db.query(NotificationLog).order_by(NotificationLog.id.asc()).all()
    assert {(r.user_id, r.event) for r in rows_w} == {
        (mgr.id, "hazard_event"),
        (miner_a.id, "hazard_event"),
        (foreman_no_tun.id, "hazard_event"),
    }
    assert "NORMAL -> WATCH" in rows_w[0].message

    # 3. Repeated WATCH reading -> NO spam
    _send(20, 3, 0.7)
    assert db.query(NotificationLog).count() == 3

    # 4. Escalate 1 -> 2 WARNING (tilt 1.2 deg) -> same 3 recipients (+3 = 6 rows)
    _send(30, 4, 1.2)
    assert db.query(NotificationLog).count() == 6
    latest_warn = db.query(NotificationLog).order_by(NotificationLog.id.desc()).first()
    assert "WATCH -> WARNING" in latest_warn.message

    # 5. Escalate 2 -> 3 CRITICAL (tilt 2.5 deg) -> safety override adds miner_b too (+4 = 10 rows total)
    _send(40, 5, 2.5)
    tg_rows = db.query(NotificationLog).filter(NotificationLog.channel == "telegram").all()
    assert len(tg_rows) == 10
    crit_users = {r.user_id for r in tg_rows[-4:]}
    assert crit_users == {mgr.id, miner_a.id, miner_b.id, foreman_no_tun.id}
    assert "WARNING -> CRITICAL" in tg_rows[-1].message

    # 6. Steady-state CRITICAL -> NO spam
    _send(50, 6, 2.8)
    assert db.query(NotificationLog).filter(NotificationLog.channel == "telegram").count() == 10

    # 7. De-escalate to NORMAL (0) -> recorded in hazard_events, 0 noise notifications; then re-escalate 0->1 -> +3 = 13 rows
    _send(60, 7, 0.1)
    assert db.query(HazardEvent).filter(HazardEvent.event_type == "recovery").count() == 1
    assert db.query(NotificationLog).filter(NotificationLog.channel == "telegram").count() == 10

    _send(70, 8, 0.6)
    assert db.query(NotificationLog).filter(NotificationLog.channel == "telegram").count() == 13


def test_sos_burst_collapses_and_repeated_sos_triggers_notify_every_time(client, db, freeze_clock):
    """Hardware SOS <3s bursts notify ALL active mine workers + superiors once; >=3s later notifies again."""
    env = _setup_mine(db)
    gw, node = env["gw"], env["node"]
    mgr, miner_a, miner_b, foreman_no_tun = (
        env["mgr"],
        env["miner_a"],
        env["miner_b"],
        env["foreman_no_tun"],
    )
    headers = {"Content-Type": "application/octet-stream", "X-Gateway-Key": "rel_gw_key"}

    t0 = datetime.datetime(2030, 6, 1, 9, 0, tzinfo=datetime.timezone.utc)

    # Burst 1: 3 packets within 200ms (with packet 2 & 3 even sharing counter under 4s dedup!)
    for idx, ms in enumerate((0, 100, 200)):
        freeze_clock(t0 + datetime.timedelta(milliseconds=ms))
        pkt = pack_gateway_packet(
            gw.mac,
            node.node_no,
            10,
            0.1,
            0.1,
            0.0,
            False,
            3.85,
            85.0,
            sos_active=True,
        )
        assert client.post("/api/ingest", content=pkt, headers=headers).status_code == 200

    assert db.query(HazardEvent).filter(HazardEvent.event_type == "sos").count() == 1
    tg_after_burst1 = db.query(NotificationLog).filter(NotificationLog.channel == "telegram").all()
    assert {r.user_id for r in tg_after_burst1} == {mgr.id, miner_a.id, miner_b.id, foreman_no_tun.id}
    assert "[EMERGENCY: DEVICE SOS]" in tg_after_burst1[0].message

    # Repeated SOS press 5 seconds later (inside 60s SOS_MERGE_WINDOW_S) MUST still notify all 4 again!
    freeze_clock(t0 + datetime.timedelta(seconds=5))
    pkt2 = pack_gateway_packet(gw.mac, node.node_no, 11, 0.1, 0.1, 0.0, False, 3.85, 85.0, sos_active=True)
    assert client.post("/api/ingest", content=pkt2, headers=headers).status_code == 200

    assert db.query(HazardEvent).filter(HazardEvent.event_type == "sos").count() == 2
    assert db.query(NotificationLog).filter(NotificationLog.channel == "telegram").count() == 8


def test_unplaced_node_critical_safety_override_vs_watch(client, db, freeze_clock):
    """Unplaced node Critical triggers safety override (all active mine workers), while Watch excludes tunnel-restricted workers."""
    env = _setup_mine(db)
    gw, unplaced = env["gw"], env["unplaced"]
    mgr, miner_a, miner_b, foreman_no_tun = (
        env["mgr"],
        env["miner_a"],
        env["miner_b"],
        env["foreman_no_tun"],
    )
    headers = {"Content-Type": "application/octet-stream", "X-Gateway-Key": "rel_gw_key"}

    t0 = datetime.datetime(2030, 6, 1, 10, 0, tzinfo=datetime.timezone.utc)
    freeze_clock(t0)

    # 1. Watch (0.6 deg) on unplaced node -> mgr + foreman_no_tun only (miner_a & miner_b have tunnel assignments)
    pkt_w = pack_gateway_packet(gw.mac, unplaced.node_no, 1, 0.6, 0.0, 0.0, False, 3.85, 85.0)
    assert client.post("/api/ingest", content=pkt_w, headers=headers).status_code == 200
    rows_w = db.query(NotificationLog).filter(NotificationLog.channel == "telegram").all()
    assert {r.user_id for r in rows_w} == {mgr.id, foreman_no_tun.id}

    # 2. Critical (2.5 deg) on unplaced node -> safety override notifies ALL active mine workers too
    freeze_clock(t0 + datetime.timedelta(seconds=10))
    pkt_c = pack_gateway_packet(gw.mac, unplaced.node_no, 2, 2.5, 0.0, 0.0, False, 3.85, 85.0)
    assert client.post("/api/ingest", content=pkt_c, headers=headers).status_code == 200
    rows_c = db.query(NotificationLog).filter(NotificationLog.channel == "telegram").order_by(NotificationLog.id.asc()).all()
    assert {r.user_id for r in rows_c[2:]} == {mgr.id, miner_a.id, miner_b.id, foreman_no_tun.id}


def test_delivery_logging_retries_and_ingest_never_blocked_by_telegram_io(client, db, freeze_clock, caplog):
    """Ingest never performs synchronous Telegram HTTP calls and background attempts are logged without secrets."""
    env = _setup_mine(db)
    gw, node = env["gw"], env["node"]
    headers = {"Content-Type": "application/octet-stream", "X-Gateway-Key": "rel_gw_key"}

    t0 = datetime.datetime(2030, 6, 1, 11, 0, tzinfo=datetime.timezone.utc)
    freeze_clock(t0)

    # Even if notification_channels.send raises, POST /api/ingest must return 200 without calling it synchronously
    with patch("app.services.notification_channels.send", side_effect=AssertionError("Ingest must not dispatch synchronously")):
        pkt = pack_gateway_packet(gw.mac, node.node_no, 1, 1.5, 0.0, 0.0, False, 3.85, 85.0)
        resp = client.post("/api/ingest", content=pkt, headers=headers)
        assert resp.status_code == 200
        assert resp.text == ""

    # 3 pending notifications queued (mgr, miner_a, foreman_no_tun); dispatch attempt 1 fails with 500 -> logged + scheduled retry
    sent_calls = []

    def _fail_500(req):
        sent_calls.append(str(req.url))
        return httpx.Response(500, text="Telegram outage")

    with caplog.at_level(logging.INFO):
        res1 = run_notification_cycle(db, t0, transport=httpx.MockTransport(_fail_500))

    assert res1["retried"] == 3
    assert "Notification retry scheduled" in caplog.text
    assert FAKE_TOKEN_MGR not in caplog.text
    assert FAKE_TOKEN_MINER_A not in caplog.text

    # Attempt 2 at t0+10s succeeds -> logged as sent without secrets
    t1 = t0 + datetime.timedelta(seconds=10)
    freeze_clock(t1)
    caplog.clear()

    def _ok_200(req):
        return httpx.Response(200, json={"ok": True})

    with caplog.at_level(logging.INFO):
        res2 = run_notification_cycle(db, t1, transport=httpx.MockTransport(_ok_200))

    assert res2["sent"] == 3
    assert "Notification sent" in caplog.text
    assert FAKE_TOKEN_MGR not in caplog.text
    assert FAKE_TOKEN_MINER_A not in caplog.text


def test_recipient_eligibility_matrix_and_isolated_failures(db, freeze_clock, caplog):
    """Comprehensive Item 1 tests: regression (no user_tunnels), unassigned/cross-mine/inactive/unconfigured exclusions, decision logs, isolated failures."""
    from app.services.notification_service import get_telegram_recipients

    env = _setup_mine(db)
    mine, gw, node = env["mine"], env["gw"], env["node"]
    mgr, miner_a, miner_b, foreman_no_tun = (
        env["mgr"],
        env["miner_a"],
        env["miner_b"],
        env["foreman_no_tun"],
    )
    comp = db.query(Company).filter(Company.id == mine.company_id).first()

    # Add second mine + cross-mine worker, unassigned worker in same company, inactive worker in mine, unconfigured engineer in mine
    mine2 = Mine(company_id=comp.id, name="Other Pit", status="active", method="underground")
    db.add(mine2)
    db.flush()

    worker_other_mine = User(
        company_id=comp.id,
        username="worker_other_mine",
        password_hash=hash_password("Pass@2026!"),
        full_name="Other Mine Worker",
        role=ROLE_MINER,
        active=True,
    )
    unassigned_worker = User(
        company_id=comp.id,
        username="unassigned_worker",
        password_hash=hash_password("Pass@2026!"),
        full_name="Unassigned Worker",
        role=ROLE_MINER,
        active=True,
    )
    inactive_worker = User(
        company_id=comp.id,
        username="inactive_worker",
        password_hash=hash_password("Pass@2026!"),
        full_name="Inactive Worker",
        role=ROLE_MINER,
        active=False,
    )
    db.add_all([worker_other_mine, unassigned_worker, inactive_worker])
    db.flush()
    db.add_all([
        UserMine(user_id=worker_other_mine.id, mine_id=mine2.id),
        UserMine(user_id=inactive_worker.id, mine_id=mine.id),
    ])
    _add_tg(db, worker_other_mine.id, "66666666:OTHER_MINE_TOK_1234567", "600001")
    _add_tg(db, unassigned_worker.id, "77777777:UNASSIGNED_TOK_1234567", "700001")
    _add_tg(db, inactive_worker.id, "88888888:INACTIVE_TOK_123456789", "800001")
    db.commit()

    # Run recipient resolution for Watch in node's tunnel (Tunnel A)
    with caplog.at_level(logging.INFO):
        recips = get_telegram_recipients(
            db,
            mine_id=mine.id,
            tunnel_id=node.tunnel_id,
            level=1,
            event_type="escalation",
            event_id=999,
        )

    assert {r.user_id for r in recips} == {mgr.id, miner_a.id, foreman_no_tun.id}

    # Verify structured decision logs: every candidate logged, no tokens or chat IDs leaked
    assert "event_id=999" in caplog.text
    assert "level=1" in caplog.text
    assert f"user_id={foreman_no_tun.id}" in caplog.text
    assert f"user_id={inactive_worker.id} role=miner decision=excluded reason=inactive user" in caplog.text
    assert f"user_id={unassigned_worker.id} role=miner decision=excluded reason=not assigned to mine" in caplog.text
    assert f"user_id={worker_other_mine.id} role=miner decision=excluded reason=not assigned to mine" in caplog.text
    assert "reason=no telegram config" in caplog.text  # rel_eng has no Telegram config
    for secret_str in (FAKE_TOKEN_MGR, FAKE_TOKEN_MINER_A, FAKE_TOKEN_MINER_B, "100001", "100002", "100003", "100004"):
        assert secret_str not in caplog.text

    # Test isolated send failure: fail miner_a's token (401) while mgr & foreman succeed
    t0 = datetime.datetime(2030, 6, 1, 12, 0, tzinfo=datetime.timezone.utc)
    freeze_clock(t0)
    from app.services.hazard_event_service import record_hazard_transition
    from app.services.notification_service import enqueue_for_hazard_event

    evt = record_hazard_transition(db, node, gw, 0, 1, 0.7, 0.0, 0.0, False, now=t0)
    enq = enqueue_for_hazard_event(db, evt, mine.name, "North Drift", gw.name, node.node_no, now=t0)
    db.commit()
    assert len(enq) == 3

    def _per_user_transport(req: httpx.Request):
        if FAKE_TOKEN_MINER_A in str(req.url):
            return httpx.Response(401, json={"ok": False, "description": "Unauthorized"})
        return httpx.Response(200, json={"ok": True})

    res = run_notification_cycle(db, t0, transport=httpx.MockTransport(_per_user_transport))
    assert res["sent"] == 2
    assert res["failed"] == 1
    statuses = {
        r.user_id: r.status
        for r in db.query(NotificationLog).filter(NotificationLog.ref_id == evt.id).all()
    }
    assert statuses == {
        mgr.id: "sent",
        foreman_no_tun.id: "sent",
        miner_a.id: "failed",
    }

