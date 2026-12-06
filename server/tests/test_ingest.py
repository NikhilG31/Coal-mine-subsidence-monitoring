"""Integration tests for telemetry ingestion endpoint and gateway key authentication.

Owns validating packet length enforcement, gateway verification, deduplication, and node auto-discovery.
Must NOT target non-test database environments.
"""
import datetime
from app.models.company import Company
from app.models.gateway import Gateway
from app.models.mine import Mine
from app.models.node import Node
from app.models.reading import Reading
from app.services.gateway_keys import generate_key, hash_key
from app.services.packet_codec import pack_gateway_packet


def setup_gateway(db, mac="A4:C1:38:90:12:01"):
    """Helper to seed prerequisite company, mine, and authenticated gateway."""
    comp = Company(name="Test Coal Corp", name_normalized="test coal corp")
    db.add(comp)
    db.flush()

    mine = Mine(company_id=comp.id, name="Test Mine 1", status="active", method="underground")
    db.add(mine)
    db.flush()

    raw_key = generate_key()
    gw = Gateway(
        mac=mac,
        mine_id=mine.id,
        name="Test Ingest Gateway",
        api_key_hash=hash_key(raw_key),
        active=True,
    )
    db.add(gw)
    db.commit()
    return gw, raw_key


def test_payload_length_enforcement(client):
    """Verifies that non-38-byte payloads are strictly rejected with HTTP 400."""
    for bad_len in (32, 37, 39):
        resp = client.post(
            "/api/ingest",
            content=b"\x00" * bad_len,
            headers={"Content-Type": "application/octet-stream"},
        )
        assert resp.status_code == 400
        assert f"Expected body of exactly 38 bytes, got {bad_len}" in resp.json()["detail"]


def test_node_id_zero_rejected(client, db):
    """F7: Ingest returns 400 when node_id == 0 (valid range is 1..255)."""
    gw, key = setup_gateway(db)
    pkt = pack_gateway_packet(
        gateway_mac=gw.mac,
        node_id=0,
        counter=1,
        tilt_x=0.1,
        tilt_y=0.1,
        vib_rms=0.01,
        shock=False,
        batt_v=4.0,
        batt_pct=100.0,
    )
    resp = client.post(
        "/api/ingest",
        content=pkt,
        headers={"Content-Type": "application/octet-stream", "X-Gateway-Key": key},
    )
    assert resp.status_code == 400
    assert "Invalid node_id 0" in resp.json()["detail"]


def test_unknown_gateway_rejected(client):
    """B2: Unregistered gateway MAC addresses fail authentication with HTTP 401."""
    pkt = pack_gateway_packet(
        gateway_mac="00:11:22:33:44:55",
        node_id=1,
        counter=1,
        tilt_x=0.1,
        tilt_y=0.1,
        vib_rms=0.01,
        shock=False,
        batt_v=4.0,
        batt_pct=95.0,
    )
    resp = client.post(
        "/api/ingest",
        content=pkt,
        headers={"Content-Type": "application/octet-stream", "X-Gateway-Key": "gwk_dummytestkey12345678901234567890"},
    )
    assert resp.status_code == 401
    assert resp.json()["detail"] == "Gateway authentication failed"


def test_valid_packet_node_autocreation_and_independent_classification(client, db):
    """Verifies node auto-creation and server independent hazard classification."""
    gw, key = setup_gateway(db)
    test_node_no = 42

    # Send packet claiming danger_level=0, but tilt is 2.3° (Critical!)
    pkt = pack_gateway_packet(
        gateway_mac=gw.mac,
        node_id=test_node_no,
        counter=500,
        tilt_x=2.3,
        tilt_y=0.1,
        vib_rms=0.02,
        shock=False,
        batt_v=4.1,
        batt_pct=88.0,
        danger_level=0,
        last_cmd_seq=7,
    )
    resp = client.post(
        "/api/ingest",
        content=pkt,
        headers={"Content-Type": "application/octet-stream", "X-Gateway-Key": key},
    )
    assert resp.status_code == 200
    assert resp.content == b""

    # Verify node was auto-created as unplaced
    node = db.query(Node).filter(Node.gateway_id == gw.id, Node.node_no == test_node_no).first()
    assert node is not None
    assert node.tunnel_id is None
    assert node.lat is None
    assert node.lon is None
    assert node.status == "critical"
    assert node.battery_pct == 88.0
    assert node.last_cmd_seq == 7

    reading = db.query(Reading).filter(Reading.node_id == node.id).first()
    assert reading is not None
    assert reading.level == 3
    assert reading.node_level == 0


def test_deduplication_and_post_reboot_handling(client, db):
    """Verifies 4-second deduplication window and >4s post-reboot reading acceptance."""
    gw, key = setup_gateway(db)
    test_node_no = 15

    pkt = pack_gateway_packet(
        gateway_mac=gw.mac,
        node_id=test_node_no,
        counter=101,
        tilt_x=0.2,
        tilt_y=0.1,
        vib_rms=0.02,
        shock=False,
        batt_v=4.0,
        batt_pct=90.0,
    )

    # 1. First arrival
    r1 = client.post(
        "/api/ingest",
        content=pkt,
        headers={"Content-Type": "application/octet-stream", "X-Gateway-Key": key},
    )
    assert r1.status_code == 200

    node = db.query(Node).filter(Node.gateway_id == gw.id, Node.node_no == test_node_no).first()
    assert db.query(Reading).filter(Reading.node_id == node.id).count() == 1

    # 2. Duplicate arrival within 4 seconds: must be skipped
    r2 = client.post(
        "/api/ingest",
        content=pkt,
        headers={"Content-Type": "application/octet-stream", "X-Gateway-Key": key},
    )
    assert r2.status_code == 200
    assert r2.content == b""
    assert db.query(Reading).filter(Reading.node_id == node.id).count() == 1

    # 3. Simulate reboot: set existing reading timestamp 10s in the past
    reading = db.query(Reading).filter(Reading.node_id == node.id).first()
    reading.ts = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=10)
    db.commit()

    # 4. Same counter packet arrives >4s later: must be inserted as post-reboot
    r3 = client.post(
        "/api/ingest",
        content=pkt,
        headers={"Content-Type": "application/octet-stream", "X-Gateway-Key": key},
    )
    assert r3.status_code == 200
    assert db.query(Reading).filter(Reading.node_id == node.id).count() == 2


def test_counter_reset_to_zero_stores_subsequent_readings(client, db, freeze_clock):
    """Calibration counter reset (100..102 -> 0, 1, 2) stores all readings without dropping or breaking history."""
    from app.models.user import User, UserMine
    from app.security.passwords import hash_password
    from app.security.roles import ROLE_MANAGER
    from app.security.tokens import COOKIE_NAME, create_session_token

    gw, key = setup_gateway(db)
    mgr = User(
        company_id=gw.mine.company_id,
        username="cnt_mgr",
        password_hash=hash_password("Pass@2026!"),
        full_name="Counter Manager",
        role=ROLE_MANAGER,
        active=True,
    )
    db.add(mgr)
    db.flush()
    db.add(UserMine(user_id=mgr.id, mine_id=gw.mine_id))
    db.commit()

    t0 = datetime.datetime(2030, 9, 1, 12, 0, tzinfo=datetime.timezone.utc)
    headers = {"Content-Type": "application/octet-stream", "X-Gateway-Key": key}

    # Pre-calibration high counters (100, 101, 102)
    for idx, cnt in enumerate((100, 101, 102)):
        freeze_clock(t0 + datetime.timedelta(seconds=idx * 5))
        pkt = pack_gateway_packet(gw.mac, 7, cnt, 0.2, 0.1, 0.02, False, 4.0, 90.0)
        assert client.post("/api/ingest", content=pkt, headers=headers).status_code == 200

    # Calibration reset occurs (>8s hold+calibration, or immediate when 0 wasn't sent in last 4s) -> 0, 1, 2
    t_reset = t0 + datetime.timedelta(seconds=18)
    for idx, cnt in enumerate((0, 1, 2)):
        freeze_clock(t_reset + datetime.timedelta(seconds=idx * 5))
        pkt = pack_gateway_packet(gw.mac, 7, cnt, 0.01, 0.01, 0.01, False, 4.0, 90.0)
        assert client.post("/api/ingest", content=pkt, headers=headers).status_code == 200

    node = db.query(Node).filter(Node.gateway_id == gw.id, Node.node_no == 7).first()
    readings = db.query(Reading).filter(Reading.node_id == node.id).order_by(Reading.id.asc()).all()
    assert [r.counter for r in readings] == [100, 101, 102, 0, 1, 2]

    # Even a second calibration reset >= 5s later (same counters 0, 1 again >4s after previous 0, 1) stores cleanly
    t_reset2 = t_reset + datetime.timedelta(seconds=20)
    for idx, cnt in enumerate((0, 1)):
        freeze_clock(t_reset2 + datetime.timedelta(seconds=idx * 5))
        pkt = pack_gateway_packet(gw.mac, 7, cnt, 0.0, 0.0, 0.01, False, 4.0, 90.0)
        assert client.post("/api/ingest", content=pkt, headers=headers).status_code == 200

    readings2 = db.query(Reading).filter(Reading.node_id == node.id).order_by(Reading.id.asc()).all()
    assert [r.counter for r in readings2] == [100, 101, 102, 0, 1, 2, 0, 1]

    # History endpoint returns all 8 points in chronological order without gap errors
    client.cookies.set(COOKIE_NAME, create_session_token(mgr.id))
    r_hist = client.get(f"/api/history?gateway={gw.mac}&node_id=7&limit=20")
    assert r_hist.status_code == 200
    assert [pt["counter"] for pt in r_hist.json()["readings"]] == [100, 101, 102, 0, 1, 2, 0, 1]


def test_simulator_reset_counter():
    """Simulator.reset_counter() sets next counter step to 0 and continues 1, 2..."""
    from unittest.mock import patch
    from app.dev.simulator import Simulator

    sim = Simulator(gateway_key="test_key_valid_length_1234567890")
    sent_counters = []

    class _DummyResp:
        status = 200
        def read(self):
            return b""
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass

    def _fake_urlopen(req, timeout=2.0):
        from app.services.packet_codec import parse_gateway_packet
        parsed = parse_gateway_packet(req.data)
        if parsed["node_id"] == 1 and parsed["gateway_mac"] == "A4:C1:38:90:12:01":
            sent_counters.append(parsed["counter"])
        return _DummyResp()

    with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
        sim.step()
        sim.step()
        sim.reset_counter()
        sim.step()
        sim.step()

    assert sent_counters == [101, 102, 0, 1]


def test_shock_ingest_isolated_vs_consecutive_and_corroborated(client, db, freeze_clock):
    """Verifies SW160 Watch escalation on consecutive or corroborated shocks, ignoring isolated bumps/duplicates."""
    from app.models.hazard_event import HazardEvent

    gw, key = setup_gateway(db)
    headers = {"Content-Type": "application/octet-stream", "X-Gateway-Key": key}
    t0 = datetime.datetime(2030, 9, 2, 10, 0, tzinfo=datetime.timezone.utc)

    # 1. Node 10: isolated shock (normal tilt/vib) -> stays level 0 (normal)
    freeze_clock(t0)
    pkt1 = pack_gateway_packet(gw.mac, 10, 1, 0.1, 0.1, 0.01, True, 4.0, 90.0)
    assert client.post("/api/ingest", content=pkt1, headers=headers).status_code == 200

    node10 = db.query(Node).filter(Node.gateway_id == gw.id, Node.node_no == 10).first()
    assert node10.status == "normal"
    assert db.query(HazardEvent).filter(HazardEvent.node_id == node10.id).count() == 0

    # Duplicate of pkt1 within 4s must NOT count as a second consecutive shock
    freeze_clock(t0 + datetime.timedelta(seconds=2))
    assert client.post("/api/ingest", content=pkt1, headers=headers).status_code == 200
    db.refresh(node10)
    assert node10.status == "normal"
    assert db.query(Reading).filter(Reading.node_id == node10.id).count() == 1

    # 2. Second consecutive shock 5s later -> escalates to level 1 (watch)
    freeze_clock(t0 + datetime.timedelta(seconds=5))
    pkt2 = pack_gateway_packet(gw.mac, 10, 2, 0.1, 0.1, 0.01, True, 4.0, 90.0)
    assert client.post("/api/ingest", content=pkt2, headers=headers).status_code == 200
    db.refresh(node10)
    assert node10.status == "watch"
    ev = db.query(HazardEvent).filter(HazardEvent.node_id == node10.id).one()
    assert ev.prev_level == 0
    assert ev.new_level == 1
    assert ev.event_type == "escalation"
    assert ev.shock is True

    # 3. Clear shock 5s later -> recovers to normal
    freeze_clock(t0 + datetime.timedelta(seconds=10))
    pkt3 = pack_gateway_packet(gw.mac, 10, 3, 0.1, 0.1, 0.01, False, 4.0, 90.0)
    assert client.post("/api/ingest", content=pkt3, headers=headers).status_code == 200
    db.refresh(node10)
    assert node10.status == "normal"

    # 4. Node 11: single shock corroborated by borderline vib (0.035g >= 0.03g) -> immediately Watch (1)
    freeze_clock(t0 + datetime.timedelta(seconds=15))
    pkt_corr = pack_gateway_packet(gw.mac, 11, 1, 0.05, 0.05, 0.035, True, 4.0, 90.0)
    assert client.post("/api/ingest", content=pkt_corr, headers=headers).status_code == 200
    node11 = db.query(Node).filter(Node.gateway_id == gw.id, Node.node_no == 11).first()
    assert node11.status == "watch"

    # 5. Node 12: shock after a >60s gap from an older shock -> treated as isolated (normal)
    freeze_clock(t0)
    pkt_old = pack_gateway_packet(gw.mac, 12, 1, 0.05, 0.05, 0.01, True, 4.0, 90.0)
    assert client.post("/api/ingest", content=pkt_old, headers=headers).status_code == 200

    freeze_clock(t0 + datetime.timedelta(seconds=90))
    pkt_new = pack_gateway_packet(gw.mac, 12, 2, 0.05, 0.05, 0.01, True, 4.0, 90.0)
    assert client.post("/api/ingest", content=pkt_new, headers=headers).status_code == 200
    node12 = db.query(Node).filter(Node.gateway_id == gw.id, Node.node_no == 12).first()
    assert node12.status == "normal"


