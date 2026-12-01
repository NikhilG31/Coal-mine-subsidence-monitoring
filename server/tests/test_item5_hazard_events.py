"""Tests for Subsidence Hazard Event Log persistence, API, scoping, and ack (Item 5)."""
import datetime
from app.models.audit_log import AuditLog
from app.models.company import Company
from app.models.gateway import Gateway
from app.models.hazard_event import HazardEvent
from app.models.mine import Mine
from app.models.node import Node
from app.models.tunnel import Tunnel
from app.models.user import User, UserMine
from app.security.passwords import hash_password
from app.security.roles import ROLE_ENGINEER, ROLE_MANAGER, ROLE_MINER
from app.security.tokens import COOKIE_NAME, create_session_token
from app.services.gateway_keys import generate_key, hash_key
from app.services.packet_codec import pack_gateway_packet


def test_hazard_event_log_records_transitions_sos_and_skips_unchanged(client, db, freeze_clock):
    """Hazard events record level transitions (0->1->2->3->0) and SOS without duplicating unchanged levels."""
    t0 = datetime.datetime(2030, 6, 1, 10, 0, tzinfo=datetime.timezone.utc)
    freeze_clock(t0)

    comp = Company(name="Hazard Co", name_normalized="hazard co")
    db.add(comp)
    db.flush()
    mine = Mine(company_id=comp.id, name="Hazard Mine", status="active", method="underground")
    db.add(mine)
    db.flush()
    tun = Tunnel(mine_id=mine.id, name="North Drift", code="ND-1")
    db.add(tun)
    db.flush()

    raw_key = generate_key()
    gw = Gateway(mac="AA:BB:CC:00:11:22", mine_id=mine.id, name="GW Haz", api_key_hash=hash_key(raw_key), active=True)
    db.add(gw)
    db.flush()
    node = Node(gateway_id=gw.id, node_no=3, tunnel_id=tun.id, lat=23.74, lon=86.41)
    db.add(node)
    mgr = User(
        company_id=comp.id,
        username="haz_mgr",
        full_name="Hazard Manager",
        role=ROLE_MANAGER,
        password_hash=hash_password("ManagerPass@2026"),
        active=True,
    )
    db.add(mgr)
    db.commit()

    headers = {"Content-Type": "application/octet-stream", "X-Gateway-Key": raw_key}

    # 1. Normal initial reading (0 -> 0): no event
    p1 = pack_gateway_packet(gw.mac, 3, 1, 0.1, 0.05, 0.01, False, 4.0, 90.0)
    assert client.post("/api/ingest", content=p1, headers=headers).status_code == 200
    assert db.query(HazardEvent).count() == 0

    # 2. Escalate 0 -> 1 (Watch)
    freeze_clock(t0 + datetime.timedelta(seconds=5))
    p2 = pack_gateway_packet(gw.mac, 3, 2, 0.7, 0.1, 0.02, False, 4.0, 90.0)
    assert client.post("/api/ingest", content=p2, headers=headers).status_code == 200
    assert db.query(HazardEvent).count() == 1

    # 3. Same level 1 -> 1: must NOT duplicate
    freeze_clock(t0 + datetime.timedelta(seconds=10))
    p3 = pack_gateway_packet(gw.mac, 3, 3, 0.8, 0.1, 0.02, False, 4.0, 90.0)
    assert client.post("/api/ingest", content=p3, headers=headers).status_code == 200
    assert db.query(HazardEvent).count() == 1

    # 4. Escalate 1 -> 2 (Warning), then 2 -> 3 (Critical), then return to 0 (Normal)
    freeze_clock(t0 + datetime.timedelta(seconds=15))
    p4 = pack_gateway_packet(gw.mac, 3, 4, 1.4, 0.2, 0.18, True, 3.9, 85.0)
    assert client.post("/api/ingest", content=p4, headers=headers).status_code == 200

    freeze_clock(t0 + datetime.timedelta(seconds=20))
    p5 = pack_gateway_packet(gw.mac, 3, 5, 2.5, 0.3, 0.35, True, 3.8, 80.0)
    assert client.post("/api/ingest", content=p5, headers=headers).status_code == 200

    freeze_clock(t0 + datetime.timedelta(seconds=25))
    p6 = pack_gateway_packet(gw.mac, 3, 6, 0.1, 0.05, 0.01, False, 3.9, 82.0)
    assert client.post("/api/ingest", content=p6, headers=headers).status_code == 200

    # 5. SOS burst (within 3s -> 1 SOS event)
    freeze_clock(t0 + datetime.timedelta(seconds=30))
    p_sos1 = pack_gateway_packet(gw.mac, 3, 7, 0.1, 0.05, 0.01, False, 3.9, 82.0, sos_active=True)
    p_sos2 = pack_gateway_packet(gw.mac, 3, 8, 0.1, 0.05, 0.01, False, 3.9, 82.0, sos_active=True)
    assert client.post("/api/ingest", content=p_sos1, headers=headers).status_code == 200
    assert client.post("/api/ingest", content=p_sos2, headers=headers).status_code == 200

    client.cookies.set(COOKIE_NAME, create_session_token(mgr.id, mgr.token_version))
    res = client.get("/api/alerts")
    assert res.status_code == 200
    events = res.json()["hazard_events"]
    assert len(events) == 5  # 0->1, 1->2, 2->3, 3->0, sos
    # Newest first
    assert events[0]["event_type"] == "sos"
    assert events[1]["event_type"] == "recovery"
    assert events[1]["prev_level"] == 3 and events[1]["new_level"] == 0
    assert events[2]["event_type"] == "escalation"
    assert events[2]["prev_level"] == 2 and events[2]["new_level"] == 3
    assert events[2]["shock"] is True
    assert events[2]["gateway_mac"] == gw.mac
    assert events[2]["tunnel_name"] == tun.name

    # Acknowledge hazard event idempotently + audit
    ev_id = events[2]["id"]
    ack1 = client.post(f"/api/alerts/hazard/{ev_id}/ack")
    assert ack1.status_code == 200
    assert ack1.json()["acknowledged_by_name"] == "Hazard Manager"
    ack2 = client.post(f"/api/alerts/hazard/{ev_id}/ack")
    assert ack2.status_code == 200
    assert ack2.json()["acknowledged_at"] == ack1.json()["acknowledged_at"]

    assert db.query(AuditLog).filter(AuditLog.action == "hazard_event.acknowledge", AuditLog.entity_id == ev_id).count() == 1


def test_hazard_events_mine_and_company_isolation(client, db):
    """Superiors see only permitted mines; cross-company ack returns 404; workers get 403."""
    comp_a = Company(name="Haz A", name_normalized="haz a")
    comp_b = Company(name="Haz B", name_normalized="haz b")
    db.add_all([comp_a, comp_b])
    db.flush()
    m_a1 = Mine(company_id=comp_a.id, name="MA1", status="active", method="underground")
    m_a2 = Mine(company_id=comp_a.id, name="MA2", status="active", method="underground")
    m_b = Mine(company_id=comp_b.id, name="MB", status="active", method="underground")
    db.add_all([m_a1, m_a2, m_b])
    db.flush()

    gw_a1 = Gateway(mac="AA:AA:00:00:00:01", mine_id=m_a1.id, name="GWA1", active=True)
    gw_a2 = Gateway(mac="AA:AA:00:00:00:02", mine_id=m_a2.id, name="GWA2", active=True)
    gw_b = Gateway(mac="BB:BB:00:00:00:01", mine_id=m_b.id, name="GWB", active=True)
    db.add_all([gw_a1, gw_a2, gw_b])
    db.flush()

    n_a1 = Node(gateway_id=gw_a1.id, node_no=1)
    n_a2 = Node(gateway_id=gw_a2.id, node_no=1)
    n_b = Node(gateway_id=gw_b.id, node_no=1)
    db.add_all([n_a1, n_a2, n_b])
    db.flush()

    ev_a1 = HazardEvent(company_id=comp_a.id, mine_id=m_a1.id, gateway_id=gw_a1.id, node_id=n_a1.id, prev_level=0, new_level=2, event_type="escalation", tilt_x=1.5, tilt_y=0.0, vib_rms=0.01, shock=False)
    ev_a2 = HazardEvent(company_id=comp_a.id, mine_id=m_a2.id, gateway_id=gw_a2.id, node_id=n_a2.id, prev_level=0, new_level=2, event_type="escalation", tilt_x=1.5, tilt_y=0.0, vib_rms=0.01, shock=False)
    ev_b = HazardEvent(company_id=comp_b.id, mine_id=m_b.id, gateway_id=gw_b.id, node_id=n_b.id, prev_level=0, new_level=3, event_type="escalation", tilt_x=2.5, tilt_y=0.0, vib_rms=0.01, shock=False)
    db.add_all([ev_a1, ev_a2, ev_b])

    eng = User(company_id=comp_a.id, username="haz_eng", full_name="Eng", role=ROLE_ENGINEER, password_hash=hash_password("Pass@123456"), active=True)
    miner = User(company_id=comp_a.id, username="haz_min", full_name="Min", role=ROLE_MINER, password_hash=hash_password("Pass@123456"), active=True)
    db.add_all([eng, miner])
    db.flush()
    db.add(UserMine(user_id=eng.id, mine_id=m_a1.id))
    db.commit()

    client.cookies.set(COOKIE_NAME, create_session_token(eng.id, eng.token_version))
    evs = client.get("/api/alerts").json()["hazard_events"]
    assert [e["id"] for e in evs] == [ev_a1.id]
    assert client.post(f"/api/alerts/hazard/{ev_a2.id}/ack").status_code == 404
    assert client.post(f"/api/alerts/hazard/{ev_b.id}/ack").status_code == 404

    client.cookies.set(COOKIE_NAME, create_session_token(miner.id, miner.token_version))
    assert client.get("/api/alerts").status_code == 403
    assert client.post(f"/api/alerts/hazard/{ev_a1.id}/ack").status_code == 403
