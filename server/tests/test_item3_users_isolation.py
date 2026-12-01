"""Tenant-isolation and mine-assignment tests for user management (Item 3)."""
from app.models.company import Company
from app.models.gateway import Gateway
from app.models.mine import Mine
from app.models.node import Node
from app.models.user import User, UserMine
from app.security.passwords import hash_password
from app.security.roles import ROLE_MANAGER, ROLE_MINER
from app.security.tokens import COOKIE_NAME, create_session_token


def _create_company_env(db, name: str, username: str):
    comp = Company(name=name, name_normalized=name.lower())
    db.add(comp)
    db.flush()

    mine = Mine(company_id=comp.id, name=f"{name} Mine", status="active", method="underground")
    db.add(mine)
    db.flush()

    mgr = User(
        company_id=comp.id,
        username=username,
        full_name=f"{name} Manager",
        role=ROLE_MANAGER,
        password_hash=hash_password("ManagerPass@2026"),
        active=True,
        force_pw_change=False,
    )
    db.add(mgr)
    db.flush()
    db.add(UserMine(user_id=mgr.id, mine_id=mine.id))
    return comp, mine, mgr


def test_create_user_ignores_client_company_and_isolates_tenants(client, db):
    """POST /api/users always uses Manager's session company_id and rejects foreign mines."""
    comp_a, mine_a, mgr_a = _create_company_env(db, "Alpha Coal", "alpha_mgr")
    comp_b, mine_b, mgr_b = _create_company_env(db, "Beta Coal", "beta_mgr")

    gw_a = Gateway(mac="AA:11:00:00:00:01", mine_id=mine_a.id, name="GW A", active=True)
    gw_b = Gateway(mac="BB:11:00:00:00:02", mine_id=mine_b.id, name="GW B", active=True)
    db.add_all([gw_a, gw_b])
    db.flush()
    db.add_all([Node(gateway_id=gw_a.id, node_no=1), Node(gateway_id=gw_b.id, node_no=2)])
    db.commit()

    client.cookies.set(COOKIE_NAME, create_session_token(mgr_a.id, mgr_a.token_version))

    # 1. Cross-company mine_id in mine_ids -> 404 and no user created
    bad_resp = client.post(
        "/api/users",
        json={
            "username": "cross_mine_user",
            "full_name": "Cross Mine User",
            "role": ROLE_MINER,
            "initial_password": "ValidUserPass@2026",
            "mine_ids": [mine_b.id],
        },
    )
    assert bad_resp.status_code == 404
    assert db.query(User).filter(User.username == "cross_mine_user").first() is None

    # 2. Attempt to inject foreign company_id in body -> ignored, uses mgr_a.company_id
    ok_resp = client.post(
        "/api/users",
        json={
            "username": "alpha_miner_1",
            "full_name": "Alpha Miner",
            "role": ROLE_MINER,
            "initial_password": "ValidUserPass@2026",
            "company_id": comp_b.id,
            "mine_ids": [mine_a.id],
        },
    )
    assert ok_resp.status_code == 200, ok_resp.text
    created = ok_resp.json()
    assert created["company_id"] == comp_a.id
    assert created["mine_ids"] == [mine_a.id]

    db_user = db.query(User).filter(User.id == created["id"]).first()
    assert db_user is not None
    assert db_user.company_id == comp_a.id
    assert [um.mine_id for um in db_user.mine_associations] == [mine_a.id]

    # 3. Visible in Company A GET /api/users, NOT visible in Company B GET /api/users
    list_a = client.get("/api/users").json()["users"]
    assert any(u["username"] == "alpha_miner_1" and u["company_id"] == comp_a.id for u in list_a)

    client.cookies.set(COOKIE_NAME, create_session_token(mgr_b.id, mgr_b.token_version))
    list_b = client.get("/api/users").json()["users"]
    assert all(u["username"] != "alpha_miner_1" for u in list_b)

    # 4. Created user can log in, change initial password, and is scoped to Company A's mine
    client.cookies.clear()
    login_resp = client.post(
        "/api/auth/login",
        json={"username": "alpha_miner_1", "password": "ValidUserPass@2026"},
    )
    assert login_resp.status_code == 200
    assert login_resp.json()["user"]["company_id"] == comp_a.id
    assert login_resp.json()["force_pw_change"] is True

    chg_resp = client.post(
        "/api/auth/change-password",
        json={
            "current_password": "ValidUserPass@2026",
            "new_password": "MinerNewPassword@2026",
        },
    )
    assert chg_resp.status_code == 200

    mines_resp = client.get("/api/mines")
    assert mines_resp.status_code == 200
    assert [m["id"] for m in mines_resp.json()["mines"]] == [mine_a.id]


def test_patch_user_tenant_isolation_and_company_preserved(client, db):
    """PATCH /api/users/{id} rejects cross-company users/mines and never changes company_id."""
    comp_a, mine_a, mgr_a = _create_company_env(db, "Patch Alpha", "p_alpha_mgr")
    comp_b, mine_b, mgr_b = _create_company_env(db, "Patch Beta", "p_beta_mgr")

    mine_a2 = Mine(company_id=comp_a.id, name="Patch Alpha Mine 2", status="active", method="underground")
    db.add(mine_a2)
    db.flush()

    worker_a = User(
        company_id=comp_a.id,
        username="patch_worker_a",
        full_name="Worker A",
        role=ROLE_MINER,
        password_hash=hash_password("WorkerPass@2026"),
        active=True,
    )
    db.add(worker_a)
    db.flush()
    db.add(UserMine(user_id=worker_a.id, mine_id=mine_a.id))
    db.commit()

    # Cross-company manager cannot PATCH or DELETE worker_a
    client.cookies.set(COOKIE_NAME, create_session_token(mgr_b.id, mgr_b.token_version))
    assert client.patch(f"/api/users/{worker_a.id}", json={"full_name": "Hacked"}).status_code == 404
    assert client.delete(f"/api/users/{worker_a.id}").status_code == 404

    # Same-company manager cannot assign foreign mine_id
    client.cookies.set(COOKIE_NAME, create_session_token(mgr_a.id, mgr_a.token_version))
    assert client.patch(f"/api/users/{worker_a.id}", json={"mine_ids": [mine_b.id]}).status_code == 404

    # Attempting to pass company_id in PATCH ignores it and updates mines cleanly
    patch_ok = client.patch(
        f"/api/users/{worker_a.id}",
        json={"company_id": comp_b.id, "mine_ids": [mine_a.id, mine_a2.id]},
    )
    assert patch_ok.status_code == 200
    data = patch_ok.json()
    assert data["company_id"] == comp_a.id
    assert data["mine_ids"] == sorted([mine_a.id, mine_a2.id])
    db.refresh(worker_a)
    assert worker_a.company_id == comp_a.id
