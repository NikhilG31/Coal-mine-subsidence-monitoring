"""Tests for user mine and tunnel assignments (Item 6)."""
from app.models.audit_log import AuditLog
from app.models.company import Company
from app.models.gateway import Gateway
from app.models.mine import Mine
from app.models.node import Node
from app.models.tunnel import Tunnel
from app.models.user import User, UserMine
from app.models.user_tunnel import UserTunnel
from app.security.passwords import hash_password
from app.security.roles import ROLE_FOREMAN, ROLE_MANAGER, ROLE_MINER
from app.security.tokens import COOKIE_NAME, create_session_token


def _setup_company(db, name: str, username: str):
    comp = Company(name=name, name_normalized=name.lower())
    db.add(comp)
    db.flush()

    m1 = Mine(company_id=comp.id, name=f"{name} Mine 1", status="active", method="underground")
    m2 = Mine(company_id=comp.id, name=f"{name} Mine 2", status="active", method="underground")
    db.add_all([m1, m2])
    db.flush()

    t1 = Tunnel(mine_id=m1.id, name="Tunnel 1A", code="T1A")
    t2 = Tunnel(mine_id=m2.id, name="Tunnel 2A", code="T2A")
    db.add_all([t1, t2])
    db.flush()

    mgr = User(
        company_id=comp.id,
        username=username,
        full_name=f"{name} Mgr",
        role=ROLE_MANAGER,
        password_hash=hash_password("ManagerPass@2026"),
        active=True,
    )
    miner = User(
        company_id=comp.id,
        username=f"{username}_miner",
        full_name=f"{name} Miner",
        role=ROLE_MINER,
        password_hash=hash_password("MinerPass@2026"),
        active=True,
    )
    db.add_all([mgr, miner])
    db.flush()
    db.add(UserMine(user_id=miner.id, mine_id=m1.id))
    db.commit()
    return comp, m1, m2, t1, t2, mgr, miner


def test_mine_and_tunnel_assignment_lifecycle_and_cascade(client, db):
    """Manager assigns/unassigns mines & tunnels; last-mine blocked; mine removal cascades tunnels."""
    comp_a, m1, m2, t1, t2, mgr_a, miner_a = _setup_company(db, "Assign Alpha", "assign_a")
    comp_b, mb1, mb2, tb1, tb2, mgr_b, miner_b = _setup_company(db, "Assign Beta", "assign_b")

    client.cookies.set(COOKIE_NAME, create_session_token(mgr_a.id, mgr_a.token_version))

    # 1. Cannot assign tunnel from a mine the user is NOT assigned to (t2 belongs to m2)
    r_bad_tun = client.post(f"/api/users/{miner_a.id}/tunnels/{t2.id}")
    assert r_bad_tun.status_code == 400
    assert "mine" in r_bad_tun.json()["detail"].lower()

    # 2. Cannot remove user's last mine
    r_last = client.delete(f"/api/users/{miner_a.id}/mines/{m1.id}")
    assert r_last.status_code == 400
    assert "last" in r_last.json()["detail"].lower()

    r_patch_empty = client.patch(f"/api/users/{miner_a.id}", json={"mine_ids": []})
    assert r_patch_empty.status_code == 400

    # 3. Assign mine 2 and tunnels t1 & t2
    assert client.post(f"/api/users/{miner_a.id}/mines/{m2.id}").status_code == 200
    assert client.post(f"/api/users/{miner_a.id}/tunnels/{t1.id}").status_code == 200
    r_t2 = client.post(f"/api/users/{miner_a.id}/tunnels/{t2.id}")
    assert r_t2.status_code == 200
    assert r_t2.json()["mine_ids"] == sorted([m1.id, m2.id])
    assert r_t2.json()["tunnel_ids"] == sorted([t1.id, t2.id])

    # Verify audit records exist
    actions = {a.action for a in db.query(AuditLog).filter(AuditLog.entity_id == miner_a.id).all()}
    assert {"user.assign_mine", "user.assign_tunnel"}.issubset(actions)

    # 4. Deassign mine 2 -> must remove tunnel t2 assignment automatically
    r_unassign_m2 = client.delete(f"/api/users/{miner_a.id}/mines/{m2.id}")
    assert r_unassign_m2.status_code == 200
    assert r_unassign_m2.json()["mine_ids"] == [m1.id]
    assert r_unassign_m2.json()["tunnel_ids"] == [t1.id]

    assert (
        db.query(UserTunnel)
        .filter(UserTunnel.user_id == miner_a.id, UserTunnel.tunnel_id == t2.id)
        .first()
        is None
    )

    # 5. Unassign tunnel t1 directly
    r_unassign_t1 = client.delete(f"/api/users/{miner_a.id}/tunnels/{t1.id}")
    assert r_unassign_t1.status_code == 200
    assert r_unassign_t1.json()["tunnel_ids"] == []

    # 6. Cross-company isolation -> 404
    assert client.post(f"/api/users/{miner_b.id}/mines/{m1.id}").status_code == 404
    assert client.post(f"/api/users/{miner_a.id}/mines/{mb1.id}").status_code == 404
    assert client.post(f"/api/users/{miner_a.id}/tunnels/{tb1.id}").status_code == 404
    assert client.delete(f"/api/users/{miner_b.id}/mines/{mb1.id}").status_code == 404
    assert client.delete(f"/api/users/{miner_b.id}/tunnels/{tb1.id}").status_code == 404


def test_tunnel_assignment_does_not_alter_node_visibility_scoping(client, db):
    """Assigning a tunnel in user_tunnels does not override shift-based node visibility."""
    comp, m1, _, t1, _, mgr, miner = _setup_company(db, "Vis Co", "vis_mgr")
    t1b = Tunnel(mine_id=m1.id, name="Tunnel 1B", code="T1B")
    db.add(t1b)
    db.flush()

    gw = Gateway(mac="CC:CC:CC:11:22:33", mine_id=m1.id, name="Vis GW", active=True)
    db.add(gw)
    db.flush()
    node_in_t1 = Node(gateway_id=gw.id, node_no=1, tunnel_id=t1.id, lat=23.7, lon=86.4)
    db.add(node_in_t1)
    db.commit()

    # Assign miner to t1 in user_tunnels (no shift Assignment row)
    client.cookies.set(COOKIE_NAME, create_session_token(mgr.id, mgr.token_version))
    assert client.post(f"/api/users/{miner.id}/tunnels/{t1.id}").status_code == 200

    # Miner still has shift-scoped node visibility (empty without shift Assignment)
    client.cookies.set(COOKIE_NAME, create_session_token(miner.id, miner.token_version))
    nodes = client.get("/api/nodes").json()["nodes"]
    assert nodes == []
