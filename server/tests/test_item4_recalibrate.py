"""Item 4 test suite: Server-side per-node tilt baseline recalibration."""
import datetime

from app.models.audit_log import AuditLog
from app.models.company import Company
from app.models.gateway import Gateway
from app.models.hazard_event import HazardEvent
from app.models.mine import Mine
from app.models.node import Node
from app.models.reading import Reading
from app.models.tunnel import Tunnel
from app.models.user import User, UserMine
from app.models.user_tunnel import UserTunnel
from app.security.passwords import hash_password
from app.security.roles import (
    ROLE_ENGINEER,
    ROLE_FOREMAN,
    ROLE_MANAGER,
    ROLE_MINER,
    ROLE_SAFETY_OFFICER,
)
from app.security.tokens import COOKIE_NAME, create_session_token
from app.services.gateway_keys import hash_key
from app.services.packet_codec import pack_gateway_packet


def _login(client, user_id: int) -> None:
    client.cookies.set(COOKIE_NAME, create_session_token(user_id))


def _seed(db):
    c1 = Company(name="Recal Coal", name_normalized="recal coal")
    c2 = Company(name="Other Coal", name_normalized="other coal")
    db.add_all([c1, c2])
    db.flush()

    m1 = Mine(company_id=c1.id, name="Mine One", status="active", method="underground")
    m2 = Mine(company_id=c1.id, name="Mine Two", status="active", method="underground")
    db.add_all([m1, m2])
    db.flush()

    tun1 = Tunnel(mine_id=m1.id, name="Tunnel 1", code="T1")
    db.add(tun1)
    db.flush()

    gw1 = Gateway(
        mac="11:AA:22:BB:33:CC",
        mine_id=m1.id,
        name="GW1",
        api_key_hash=hash_key("recal_key"),
        active=True,
    )
    db.add(gw1)
    db.flush()

    node_placed = Node(
        gateway_id=gw1.id,
        node_no=1,
        tunnel_id=tun1.id,
        lat=23.7,
        lon=86.4,
        status="normal",
    )
    node_empty = Node(
        gateway_id=gw1.id,
        node_no=2,
        tunnel_id=None,
        lat=None,
        lon=None,
        status="normal",
    )
    db.add_all([node_placed, node_empty])
    db.flush()

    users = {}
    for role in (ROLE_MANAGER, ROLE_SAFETY_OFFICER, ROLE_ENGINEER, ROLE_FOREMAN, ROLE_MINER):
        u = User(
            company_id=c1.id,
            username=f"rec_{role}",
            password_hash=hash_password("Pass@2026!"),
            full_name=role,
            role=role,
            active=True,
        )
        db.add(u)
        db.flush()
        db.add(UserMine(user_id=u.id, mine_id=m1.id))
        users[role] = u

    db.add(UserTunnel(user_id=users[ROLE_MINER].id, tunnel_id=tun1.id))

    unassigned_eng = User(
        company_id=c1.id,
        username="rec_eng_m2",
        password_hash=hash_password("Pass@2026!"),
        full_name="Other Mine Eng",
        role=ROLE_ENGINEER,
        active=True,
    )
    foreign_mgr = User(
        company_id=c2.id,
        username="rec_foreign",
        password_hash=hash_password("Pass@2026!"),
        full_name="Foreign Mgr",
        role=ROLE_MANAGER,
        active=True,
    )
    db.add_all([unassigned_eng, foreign_mgr])
    db.flush()
    db.add(UserMine(user_id=unassigned_eng.id, mine_id=m2.id))
    db.commit()

    return {
        "m1": m1,
        "gw1": gw1,
        "node": node_placed,
        "node_empty": node_empty,
        "users": users,
        "unassigned_eng": unassigned_eng,
        "foreign_mgr": foreign_mgr,
    }


def test_recalibrate_rbac_scoping_and_audit(client, db, freeze_clock):
    """Recalibrate requires Superiors in mine scope, returns 404 cross-tenant/mine, 400 if empty, and writes audit."""
    env = _seed(db)
    gw1, node, node_empty = env["gw1"], env["node"], env["node_empty"]
    t0 = datetime.datetime(2030, 7, 1, 10, 0, tzinfo=datetime.timezone.utc)
    freeze_clock(t0)

    # 1. Anonymous -> 401
    client.cookies.clear()
    assert client.post(f"/api/nodes/{node.id}/recalibrate").status_code == 401

    # 2. Workers -> 403
    for role in (ROLE_MINER, ROLE_FOREMAN):
        _login(client, env["users"][role].id)
        assert client.post(f"/api/nodes/{node.id}/recalibrate").status_code == 403

    # 3. Cross-company & unassigned-mine superiors -> 404
    _login(client, env["foreign_mgr"].id)
    assert client.post(f"/api/nodes/{node.id}/recalibrate").status_code == 404
    _login(client, env["unassigned_eng"].id)
    assert client.post(f"/api/nodes/{node.id}/recalibrate").status_code == 404

    # 4. Node without readings -> 400
    _login(client, env["users"][ROLE_ENGINEER].id)
    assert client.post(f"/api/nodes/{node_empty.id}/recalibrate").status_code == 400

    # 5. Ingest critical tilt packet, then Safety Officer recalibrates -> 200 + audit
    headers = {"Content-Type": "application/octet-stream", "X-Gateway-Key": "recal_key"}
    pkt = pack_gateway_packet(gw1.mac, node.node_no, 1, 2.5, -1.2, 0.0, False, 3.85, 90.0)
    assert client.post("/api/ingest", content=pkt, headers=headers).status_code == 200

    _login(client, env["users"][ROLE_SAFETY_OFFICER].id)
    r = client.post(f"/api/nodes/{node.id}/recalibrate")
    assert r.status_code == 200
    body = r.json()
    assert body["node_id"] == node.id
    assert body["tilt_x_offset"] == 2.5
    assert body["tilt_y_offset"] == -1.2
    assert body["status"] == "normal"

    audit = db.query(AuditLog).filter(AuditLog.action == "node.recalibrate").first()
    assert audit is not None
    assert audit.entity_id == node.id


def test_recalibrate_zeroes_dashboard_and_adjusts_subsequent_telemetry(client, db, freeze_clock):
    """Recalibrating zeroes /api/nodes immediately and offsets all incoming readings & classifications."""
    env = _seed(db)
    gw1, node = env["gw1"], env["node"]
    mgr, foreman = env["users"][ROLE_MANAGER], env["users"][ROLE_FOREMAN]
    headers = {"Content-Type": "application/octet-stream", "X-Gateway-Key": "recal_key"}

    t0 = datetime.datetime(2030, 7, 1, 11, 0, tzinfo=datetime.timezone.utc)
    freeze_clock(t0)

    # 1. Sensor mounted at physical tilt (2.5, -1.2) -> server classifies CRITICAL (3)
    pkt1 = pack_gateway_packet(gw1.mac, node.node_no, 1, 2.5, -1.2, 0.0, False, 3.85, 90.0)
    assert client.post("/api/ingest", content=pkt1, headers=headers).status_code == 200

    _login(client, mgr.id)
    r_before = client.get("/api/nodes").json()["nodes"]
    n_before = next(x for x in r_before if x["id"] == node.id)
    assert n_before["status"] == "critical"
    assert n_before["tilt_x"] == 2.5

    # 2. Recalibrate -> dashboard IMMEDIATELY shows 0.0, 0.0 and normal (even at frozen t0!)
    r_rec = client.post(f"/api/nodes/{node.id}/recalibrate")
    assert r_rec.status_code == 200

    r_after = client.get("/api/nodes").json()["nodes"]
    n_after = next(x for x in r_after if x["id"] == node.id)
    assert n_after["tilt_x"] == 0.0
    assert n_after["tilt_y"] == 0.0
    assert n_after["status"] == "normal"
    assert n_after["tilt_x_offset"] == 2.5
    assert n_after["tilt_y_offset"] == -1.2

    # WorkerNodeView sees zeroed tilt and still leaks zero forbidden fields
    _login(client, foreman.id)
    w_nodes = client.get("/api/nodes").json()["nodes"]
    wn = next(x for x in w_nodes if x["node_id"] == node.node_no)
    assert wn["tilt_x"] == 0.0
    assert wn["status"] == "normal"
    assert "tilt_x_offset" not in wn
    assert "recalibrated_at" not in wn

    # 3. Next packet with same raw tilt (2.5, -1.2) arrives -> calibrated 0.0 -> recovery HazardEvent recorded
    freeze_clock(t0 + datetime.timedelta(seconds=5))
    pkt2 = pack_gateway_packet(gw1.mac, node.node_no, 2, 2.5, -1.2, 0.0, False, 3.85, 90.0)
    assert client.post("/api/ingest", content=pkt2, headers=headers).status_code == 200

    rec_evts = db.query(HazardEvent).filter(HazardEvent.node_id == node.id, HazardEvent.event_type == "recovery").all()
    assert len(rec_evts) == 1
    assert rec_evts[0].prev_level == 3
    assert rec_evts[0].new_level == 0

    # 4. Real drift +0.6 deg (raw 3.1, -1.2) -> calibrated (0.6, 0.0) -> WATCH (level 1)
    freeze_clock(t0 + datetime.timedelta(seconds=10))
    pkt3 = pack_gateway_packet(gw1.mac, node.node_no, 3, 3.1, -1.2, 0.0, False, 3.85, 90.0)
    assert client.post("/api/ingest", content=pkt3, headers=headers).status_code == 200

    _login(client, mgr.id)
    n_drift = next(x for x in client.get("/api/nodes").json()["nodes"] if x["id"] == node.id)
    assert n_drift["status"] == "watch"
    assert abs(n_drift["tilt_x"] - 0.6) < 1e-3

    # 5. Second recalibration accumulates cleanly (2.5 + 0.6 = 3.1)
    r_rec2 = client.post(f"/api/nodes/{node.id}/recalibrate")
    assert r_rec2.status_code == 200
    assert abs(r_rec2.json()["tilt_x_offset"] - 3.1) < 1e-3

    freeze_clock(t0 + datetime.timedelta(seconds=15))
    pkt4 = pack_gateway_packet(gw1.mac, node.node_no, 4, 3.1, -1.2, 0.0, False, 3.85, 90.0)
    assert client.post("/api/ingest", content=pkt4, headers=headers).status_code == 200
    n_final = next(x for x in client.get("/api/nodes").json()["nodes"] if x["id"] == node.id)
    assert n_final["status"] == "normal"
    assert abs(n_final["tilt_x"]) < 1e-3


def test_reset_recalibrate_back_to_zero(client, db, freeze_clock):
    """DELETE /api/nodes/{id}/recalibrate clears offsets back to (0, 0) with superior RBAC and audit."""
    env = _seed(db)
    gw1, node = env["gw1"], env["node"]
    mgr = env["users"][ROLE_MANAGER]
    headers = {"Content-Type": "application/octet-stream", "X-Gateway-Key": "recal_key"}

    t0 = datetime.datetime(2030, 7, 1, 12, 0, tzinfo=datetime.timezone.utc)
    freeze_clock(t0)

    pkt1 = pack_gateway_packet(gw1.mac, node.node_no, 1, 2.5, -1.2, 0.0, False, 3.85, 90.0)
    assert client.post("/api/ingest", content=pkt1, headers=headers).status_code == 200

    # RBAC checks before resetting
    client.cookies.clear()
    assert client.delete(f"/api/nodes/{node.id}/recalibrate").status_code == 401
    for role in (ROLE_MINER, ROLE_FOREMAN):
        _login(client, env["users"][role].id)
        assert client.delete(f"/api/nodes/{node.id}/recalibrate").status_code == 403
    _login(client, env["foreign_mgr"].id)
    assert client.delete(f"/api/nodes/{node.id}/recalibrate").status_code == 404
    _login(client, env["unassigned_eng"].id)
    assert client.delete(f"/api/nodes/{node.id}/recalibrate").status_code == 404

    # Recalibrate to non-zero offset first
    _login(client, mgr.id)
    r_rec = client.post(f"/api/nodes/{node.id}/recalibrate")
    assert r_rec.status_code == 200
    assert r_rec.json()["tilt_x_offset"] == 2.5
    assert r_rec.json()["tilt_y_offset"] == -1.2

    # Reset baseline back to (0, 0)
    r_reset = client.delete(f"/api/nodes/{node.id}/recalibrate")
    assert r_reset.status_code == 200
    body = r_reset.json()
    assert body["node_id"] == node.id
    assert body["tilt_x_offset"] == 0.0
    assert body["tilt_y_offset"] == 0.0
    assert body["recalibrated_at"] is None
    assert body["status"] == "critical"

    # Subsequent telemetry uses (0.0, 0.0) offsets again (raw values restored)
    freeze_clock(t0 + datetime.timedelta(seconds=5))
    pkt2 = pack_gateway_packet(gw1.mac, node.node_no, 2, 2.5, -1.2, 0.0, False, 3.85, 90.0)
    assert client.post("/api/ingest", content=pkt2, headers=headers).status_code == 200

    n_after = next(x for x in client.get("/api/nodes").json()["nodes"] if x["id"] == node.id)
    assert abs(n_after["tilt_x"] - 2.5) < 1e-3
    assert abs(n_after["tilt_y"] - (-1.2)) < 1e-3
    assert n_after["tilt_x_offset"] == 0.0
    assert n_after["tilt_y_offset"] == 0.0
    assert n_after["status"] == "critical"

    audit = db.query(AuditLog).filter(AuditLog.action == "node.recalibrate_reset").first()
    assert audit is not None
    assert audit.entity_id == node.id
