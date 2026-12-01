"""Item 2 (fast mode & RESUME_NORMAL) test suite."""
import datetime
from unittest.mock import patch

from app.dev.simulator import Simulator
from app.models.audit_log import AuditLog
from app.models.company import Company
from app.models.gateway import Gateway
from app.models.mine import Mine
from app.models.node import Node
from app.models.tunnel import Tunnel
from app.models.user import User, UserMine
from app.security.passwords import hash_password
from app.security.roles import ROLE_FOREMAN, ROLE_MANAGER, ROLE_MINER
from app.security.tokens import COOKIE_NAME, create_session_token
from app.services.gateway_keys import hash_key
from app.services.packet_codec import pack_gateway_packet, parse_gateway_packet


def _login(client, user_id: int) -> None:
    client.cookies.set(COOKIE_NAME, create_session_token(user_id))


def _seed_multi_gw(db):
    comp = Company(name="Cmd Coal", name_normalized="cmd coal")
    db.add(comp)
    db.flush()

    mine = Mine(company_id=comp.id, name="Cmd Pit", status="active", method="underground")
    db.add(mine)
    db.flush()

    tun = Tunnel(mine_id=mine.id, name="Drift 1", code="D1")
    db.add(tun)
    db.flush()

    gw1 = Gateway(
        mac="AA:BB:CC:00:00:01",
        mine_id=mine.id,
        name="Gateway 1",
        api_key_hash=hash_key("cmd_gw_key_1"),
        active=True,
    )
    gw2 = Gateway(
        mac="AA:BB:CC:00:00:02",
        mine_id=mine.id,
        name="Gateway 2",
        api_key_hash=hash_key("cmd_gw_key_2"),
        active=True,
    )
    db.add_all([gw1, gw2])
    db.flush()

    # Two placed nodes with the SAME node_no=1 on different gateways, plus 1 unplaced node
    n1 = Node(gateway_id=gw1.id, node_no=1, tunnel_id=tun.id, lat=23.7, lon=86.4, status="normal")
    n2 = Node(gateway_id=gw2.id, node_no=1, tunnel_id=tun.id, lat=23.71, lon=86.41, status="normal")
    n_unplaced = Node(gateway_id=gw1.id, node_no=2, tunnel_id=None, lat=None, lon=None, status="normal", fast_mode=True)
    db.add_all([n1, n2, n_unplaced])
    db.flush()

    mgr = User(
        company_id=comp.id,
        username="cmd_mgr",
        password_hash=hash_password("Pass@2026!"),
        full_name="Cmd Mgr",
        role=ROLE_MANAGER,
        active=True,
    )
    foreman = User(
        company_id=comp.id,
        username="cmd_foreman",
        password_hash=hash_password("Pass@2026!"),
        full_name="Cmd Foreman",
        role=ROLE_FOREMAN,
        active=True,
    )
    miner = User(
        company_id=comp.id,
        username="cmd_miner",
        password_hash=hash_password("Pass@2026!"),
        full_name="Cmd Miner",
        role=ROLE_MINER,
        active=True,
    )
    db.add_all([mgr, foreman, miner])
    db.flush()
    db.add_all([
        UserMine(user_id=mgr.id, mine_id=mine.id),
        UserMine(user_id=foreman.id, mine_id=mine.id),
        UserMine(user_id=miner.id, mine_id=mine.id),
    ])
    db.commit()
    return {
        "mine": mine,
        "gw1": gw1,
        "gw2": gw2,
        "n1": n1,
        "n2": n2,
        "n_unplaced": n_unplaced,
        "mgr": mgr,
        "foreman": foreman,
        "miner": miner,
    }


def test_fast_mode_exposed_only_to_superiors_not_workers(client, db, freeze_clock):
    """SuperiorNodeView exposes fast_mode/buzzer_on/last_cmd_seq; WorkerNodeView never leaks them."""
    env = _seed_multi_gw(db)
    gw1, n1, mgr, foreman = env["gw1"], env["n1"], env["mgr"], env["foreman"]

    freeze_clock(datetime.datetime(2030, 10, 1, 8, 0, tzinfo=datetime.timezone.utc))
    pkt = pack_gateway_packet(
        gw1.mac, n1.node_no, 1, 0.7, 0.0, 0.0, False, 3.9, 80.0,
        fast_mode=True, buzzer_on=True, last_cmd_seq=4,
    )
    assert client.post(
        "https://testserver/api/ingest",
        content=pkt,
        headers={"X-Gateway-Key": "cmd_gw_key_1"},
    ).status_code == 200

    # Superior gets fast_mode, buzzer_on, last_cmd_seq
    _login(client, mgr.id)
    sup_nodes = client.get("/api/nodes").json()["nodes"]
    s_n1 = next(x for x in sup_nodes if x["id"] == n1.id)
    assert s_n1["fast_mode"] is True
    assert s_n1["buzzer_on"] is True
    assert s_n1["last_cmd_seq"] == 4

    # Worker (foreman) gets WorkerNodeView ONLY without fast_mode/buzzer_on/last_cmd_seq
    _login(client, foreman.id)
    w_nodes = client.get("/api/nodes").json()["nodes"]
    assert len(w_nodes) >= 1
    for wn in w_nodes:
        assert "fast_mode" not in wn
        assert "buzzer_on" not in wn
        assert "last_cmd_seq" not in wn


def test_resume_normal_end_to_end_and_multi_gateway_disambiguation(client, db, freeze_clock):
    """Superior resumes fast mode via /api/nodes/{id}/commands on specific gateway; delivered via HTTPS ingest & acked."""
    env = _seed_multi_gw(db)
    gw1, gw2, n1, n2, n_unplaced, mgr = (
        env["gw1"],
        env["gw2"],
        env["n1"],
        env["n2"],
        env["n_unplaced"],
        env["mgr"],
    )

    t0 = datetime.datetime(2030, 10, 1, 9, 0, tzinfo=datetime.timezone.utc)
    freeze_clock(t0)

    # Both n1 and n2 (same node_no=1, different gateways) enter fast mode
    for mac, key in ((gw1.mac, "cmd_gw_key_1"), (gw2.mac, "cmd_gw_key_2")):
        pkt = pack_gateway_packet(mac, 1, 10, 0.7, 0.0, 0.0, False, 3.9, 80.0, fast_mode=True)
        assert client.post("https://testserver/api/ingest", content=pkt, headers={"X-Gateway-Key": key}).status_code == 200

    _login(client, mgr.id)
    # Unplaced node still returns 404 (A1 rule preserved)
    assert client.post(f"/api/nodes/{n_unplaced.id}/commands", json={"cmd": "resume"}).status_code == 404

    # Resume specifically n2 (gw2 Node #1) — NOT n1 (gw1 Node #1)!
    r_cmd = client.post(f"/api/nodes/{n2.id}/commands", json={"cmd": "resume"})
    assert r_cmd.status_code == 201
    cmd_body = r_cmd.json()
    assert cmd_body["cmd"] == "resume"
    assert cmd_body["status"] == "pending"
    seq = cmd_body["seq"]

    # Audit log written
    assert db.query(AuditLog).filter(AuditLog.action == "node.command", AuditLog.entity_id == cmd_body["id"]).count() == 1

    # gw1 gets NO command; gw2 receives CMD,1,RESUME,<seq>
    freeze_clock(t0 + datetime.timedelta(seconds=5))
    pkt_gw1 = pack_gateway_packet(gw1.mac, 1, 11, 0.7, 0.0, 0.0, False, 3.9, 80.0, fast_mode=True)
    r_gw1 = client.post("https://testserver/api/ingest", content=pkt_gw1, headers={"X-Gateway-Key": "cmd_gw_key_1"})
    assert r_gw1.text == ""

    pkt_gw2 = pack_gateway_packet(gw2.mac, 1, 11, 0.7, 0.0, 0.0, False, 3.9, 80.0, fast_mode=True)
    r_gw2 = client.post("https://testserver/api/ingest", content=pkt_gw2, headers={"X-Gateway-Key": "cmd_gw_key_2"})
    assert r_gw2.text == f"CMD,1,RESUME,{seq}\n"

    # n2 echoes last_cmd_seq=seq and fast_mode=False
    freeze_clock(t0 + datetime.timedelta(seconds=10))
    pkt_ack = pack_gateway_packet(
        gw2.mac, 1, 12, 0.1, 0.0, 0.0, False, 3.9, 80.0,
        fast_mode=False, last_cmd_seq=seq,
    )
    r_ack = client.post("https://testserver/api/ingest", content=pkt_ack, headers={"X-Gateway-Key": "cmd_gw_key_2"})
    assert r_ack.text == ""

    # GET commands shows acked; GET /api/nodes shows fast_mode=False & last_cmd_seq=seq
    hist = client.get(f"/api/nodes/{n2.id}/commands").json()["commands"]
    assert hist[0]["status"] == "acked"
    assert hist[0]["acked_at"] is not None

    nodes_after = client.get("/api/nodes").json()["nodes"]
    s_n2 = next(x for x in nodes_after if x["id"] == n2.id)
    assert s_n2["fast_mode"] is False
    assert s_n2["last_cmd_seq"] == seq


def test_command_withheld_over_plain_http_and_expired_status(client, db, freeze_clock):
    """When gateway uses plain HTTP and COMMANDS_REQUIRE_HTTPS=True, UI sees 'withheld' status + clear reason, then 'expired' after TTL."""
    env = _seed_multi_gw(db)
    gw1, n1, mgr = env["gw1"], env["n1"], env["mgr"]

    t0 = datetime.datetime(2030, 10, 1, 10, 0, tzinfo=datetime.timezone.utc)
    freeze_clock(t0)

    # Gateway 1 posts over plain http://
    pkt = pack_gateway_packet(gw1.mac, 1, 1, 0.7, 0.0, 0.0, False, 3.9, 80.0, fast_mode=True)
    assert client.post("http://testserver/api/ingest", content=pkt, headers={"X-Gateway-Key": "cmd_gw_key_1"}).status_code == 200

    _login(client, mgr.id)
    r_post = client.post(f"/api/nodes/{n1.id}/commands", json={"cmd": "resume"})
    assert r_post.status_code == 201
    assert r_post.json()["status"] == "withheld"
    assert "COMMANDS_REQUIRE_HTTPS" in r_post.json()["status_detail"]

    r_get = client.get(f"/api/nodes/{n1.id}/commands").json()["commands"]
    assert r_get[0]["status"] == "withheld"
    assert "plain HTTP" in r_get[0]["status_detail"]

    # After TTL (120s), status reports expired
    freeze_clock(t0 + datetime.timedelta(seconds=125))
    r_exp = client.get(f"/api/nodes/{n1.id}/commands").json()["commands"]
    assert r_exp[0]["status"] == "expired"


def test_simulator_parses_resume_command_and_updates_fast_mode():
    """Simulator applies CMD,<node_no>,RESUME,<seq> from ingest response and updates next packet fast_mode=False & last_cmd_seq."""
    sim = Simulator(gateway_key="sim_key_valid_length_1234567890")
    sim.trigger_hazard("A4:C1:38:90:12:01", 1, "watch")

    captured_packets = []
    call_idx = 0

    class _MockResp:
        def __init__(self, body: bytes):
            self.status = 200
            self._body = body
        def read(self):
            return self._body
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass

    def _fake_urlopen(req, timeout=2.0):
        nonlocal call_idx
        parsed = parse_gateway_packet(req.data)
        if parsed["gateway_mac"] == "A4:C1:38:90:12:01" and parsed["node_id"] == 1:
            captured_packets.append(parsed)
            call_idx += 1
            if call_idx == 1:
                return _MockResp(b"CMD,1,RESUME,9\n")
        return _MockResp(b"")

    with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
        sim.step()  # Packet 1 sends fast_mode=True, receives CMD,1,RESUME,9
        sim.step()  # Packet 2 must send fast_mode=False, last_cmd_seq=9

    assert len(captured_packets) == 2
    assert captured_packets[0]["fast_mode"] is True
    assert captured_packets[0]["last_cmd_seq"] == 0
    assert captured_packets[1]["fast_mode"] is False
    assert captured_packets[1]["last_cmd_seq"] == 9
