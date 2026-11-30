"""进程内整批求解缓存的集成测试。

覆盖三类优化诉求：
1. 建议之外的试合：配对不在查询给出的最优配对里，但只要能保住原最多套数仍登记；
2. 连续成套：配盖查询与试合登记共用整批求解结果，成套后发布余件残量结果，
   连续成套期间整批求解次数不随请求数增长；
3. 补录/试不合入账后判定立即反映新的可配关系（补录即使不递增版本也失效缓存）。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import solver


@pytest.fixture()
def client(tmp_path) -> TestClient:
    """每个测试独立 SQLite 文件，并清空进程缓存与求解计数。"""
    db_file = tmp_path / "test.db"
    from app import database
    from app.main import app

    solver.clear_cache()
    solver.reset_counters()

    def _override_get_conn():
        conn = database.connect(str(db_file))
        try:
            database.init_db(conn)
            yield conn
        finally:
            conn.close()

    app.dependency_overrides[database.get_conn] = _override_get_conn
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()
    solver.clear_cache()
    solver.reset_counters()


def _seed(client: TestClient, batch: str = "CACHE-1") -> None:
    r = client.post("/batches", json={"batch_no": batch, "note": "缓存验证批"})
    assert r.status_code == 200, r.text
    # B1 可配 L1/L2/L3/L4，B2 只可配 L1/L3，B3 只可配 L2/L4
    client.post(f"/batches/{batch}/bodies",
                json={"piece_no": "B1", "min_caliber": 8.0, "max_caliber": 9.0})
    client.post(f"/batches/{batch}/bodies",
                json={"piece_no": "B2", "min_caliber": 8.0, "max_caliber": 8.2})
    client.post(f"/batches/{batch}/bodies",
                json={"piece_no": "B3", "min_caliber": 8.8, "max_caliber": 9.2})
    client.post(f"/batches/{batch}/lids", json={"piece_no": "L1", "caliber": 8.1})
    client.post(f"/batches/{batch}/lids", json={"piece_no": "L2", "caliber": 8.9})
    client.post(f"/batches/{batch}/lids", json={"piece_no": "L3", "caliber": 8.15})
    client.post(f"/batches/{batch}/lids", json={"piece_no": "L4", "caliber": 8.95})


def _full_solves() -> int:
    return solver.get_counters()["full"]


def _residual_solves() -> int:
    return solver.get_counters()["residual"]


# ---------- 建议之外的试合 ----------
def test_fit_not_in_suggested_pairs_but_preserving_max_sets_is_registered(client: TestClient) -> None:
    _seed(client)
    batch = "CACHE-1"
    snap = client.get(f"/batches/{batch}/matching").json()
    assert snap["max_sets"] == 3
    suggested = {
        (p["body_piece_no"], p["lid_piece_no"]) for p in snap["pairs"]
    }
    # B1-L3 是余件图上的合法边、属于某个最优匹配，但不在查询给出的那一种
    # 最优配对里（Kuhn 确定性建议为 B1-L1、B2-L3、B3-L2）
    assert ("B1", "L3") not in suggested
    assert ("B1", "L1") in suggested

    # 先查一次建议，再登记建议之外的 B1-L3；整批只求解一次（查询那次），
    # 登记复用缓存，只补一次残量求解
    solver.reset_counters()
    r = client.post(
        f"/batches/{batch}/attempts",
        json={"body_piece_no": "B1", "lid_piece_no": "L3", "fit_ok": True},
    )
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["outcome"] == "matched"
    # 回执套数口径照旧：登记前 3 套，锁定后 1+残量=3 套（保住原最多套数）
    assert out["max_sets_before"] == 3
    assert out["max_sets_if_done"] == 3
    assert _full_solves() == 0          # 复用查询缓存，没有重新整批求解
    assert _residual_solves() == 1      # 只做一次锁定后的残量求解

    # 紧接着的查询命中成套后发布的残量缓存，不再求解，且余件仍可配 2 套
    before_hits = solver.get_counters()["cache_hits"]
    snap2 = client.get(f"/batches/{batch}/matching").json()
    assert snap2["max_sets"] == 2
    assert solver.get_counters()["cache_hits"] == before_hits + 1
    assert _full_solves() == 0

    # 流水口径照旧：matched 记录登记前/锁定后套数
    log = client.get(f"/batches/{batch}/attempts").json()
    assert log[0]["max_sets_before"] == 3
    assert log[0]["max_sets_if_done"] == 3


def test_fit_reducing_max_sets_still_rejected_with_cached_solution(client: TestClient) -> None:
    _seed(client)
    batch = "CACHE-1"
    # 先排除 B2-L3，使 B2 只能配 L1
    client.post(
        f"/batches/{batch}/attempts",
        json={"body_piece_no": "B2", "lid_piece_no": "L3", "fit_ok": False},
    )
    client.get(f"/batches/{batch}/matching")  # 预热缓存
    solver.reset_counters()

    # B1-L1 成套会让 B2 无盖 -> 拒绝；整批结果直接取自缓存
    r = client.post(
        f"/batches/{batch}/attempts",
        json={"body_piece_no": "B1", "lid_piece_no": "L1", "fit_ok": True},
    )
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["reason_code"] == "WOULD_REDUCE_MAX_SETS"
    assert detail["receipt"]["max_sets_before"] == 3
    assert detail["receipt"]["max_sets_if_done"] == 2
    assert _full_solves() == 0

    # 拒绝不改动状态：再查仍 3 套且命中缓存
    solver.reset_counters()
    snap = client.get(f"/batches/{batch}/matching").json()
    assert snap["max_sets"] == 3
    assert solver.get_counters()["cache_hits"] == 1


# ---------- 连续成套的整批求解次数 ----------
def test_consecutive_matches_need_one_full_solve_and_residual_each(client: TestClient) -> None:
    _seed(client)
    batch = "CACHE-1"
    # 1) 首次查询整批求解一次
    assert client.get(f"/batches/{batch}/matching").json()["max_sets"] == 3
    assert _full_solves() == 1

    # 2) 第一套：建议之外但保套数的 B1-L3，复用缓存 + 1 次残量求解
    r1 = client.post(
        f"/batches/{batch}/attempts",
        json={"body_piece_no": "B1", "lid_piece_no": "L3", "fit_ok": True},
    )
    assert r1.json()["outcome"] == "matched"
    assert _full_solves() == 1 and _residual_solves() == 1

    # 3) 第二套：此时查询命中上一套发布的残量缓存
    snap = client.get(f"/batches/{batch}/matching").json()
    assert snap["max_sets"] == 2
    assert _full_solves() == 1
    r2 = client.post(
        f"/batches/{batch}/attempts",
        json={"body_piece_no": "B2", "lid_piece_no": "L1", "fit_ok": True},
    )
    assert r2.status_code == 200 and r2.json()["outcome"] == "matched"
    assert _full_solves() == 1 and _residual_solves() == 2

    # 4) 第三套：余件 B3-L2，登记直接命中缓存、再补一次残量求解
    r3 = client.post(
        f"/batches/{batch}/attempts",
        json={"body_piece_no": "B3", "lid_piece_no": "L2", "fit_ok": True},
    )
    assert r3.status_code == 200 and r3.json()["outcome"] == "matched"
    assert _full_solves() == 1 and _residual_solves() == 3

    # 5) 连续三次成套 + 多次查询，自始至终只有 1 次整批求解
    final = client.get(f"/batches/{batch}/matching").json()
    assert final["max_sets"] == 0
    assert len(final["matched_sets"]) == 3
    assert _full_solves() == 1

    # 每次成套的回执口径：登记前 3/2/1，锁定后仍是同一最大套数
    log = client.get(f"/batches/{batch}/attempts").json()
    assert [(a["max_sets_before"], a["max_sets_if_done"]) for a in log] == [
        (3, 3), (2, 2), (1, 1),
    ]


def test_repeated_matching_queries_hit_cache_without_any_new_solve(client: TestClient) -> None:
    _seed(client)
    batch = "CACHE-1"
    first = client.get(f"/batches/{batch}/matching").json()
    assert _full_solves() == 1
    solver.reset_counters()
    for _ in range(3):
        again = client.get(f"/batches/{batch}/matching").json()
        assert again["pairs"] == first["pairs"]
    counters = solver.get_counters()
    assert counters["cache_hits"] == 3
    assert counters["full"] == 0 and counters["residual"] == 0


# ---------- 补录（不涨版本）与试不合后的判定 ----------
def test_piece_added_without_version_bump_invalidates_cache(client: TestClient) -> None:
    batch = "SUP-1"
    client.post("/batches", json={"batch_no": batch})
    client.post(f"/batches/{batch}/bodies",
                json={"piece_no": "B1", "min_caliber": 8.0, "max_caliber": 9.0})
    client.post(f"/batches/{batch}/lids", json={"piece_no": "L1", "caliber": 8.1})
    snap = client.get(f"/batches/{batch}/matching").json()
    assert snap["max_sets"] == 1 and snap["state_version"] == 1

    # 补录一个与所有现有壶身都不合的盖：版本不变，但缓存必须失效重算
    client.post(f"/batches/{batch}/lids", json={"piece_no": "LX", "caliber": 12.0})
    assert client.get(f"/batches/{batch}").json()["state_version"] == 1
    solver.reset_counters()
    snap2 = client.get(f"/batches/{batch}/matching").json()
    assert snap2["max_sets"] == 1                 # 仍只能配 1 套
    assert snap2["total_lids"] == 2
    assert _full_solves() == 1                    # 指纹（盖件数）变化 -> 重新整批求解

    # 再补录一个壶身 B2（只接受 12 口径），新可配关系必须体现在查询与试合判定里
    client.post(f"/batches/{batch}/bodies",
                json={"piece_no": "B2", "min_caliber": 11.5, "max_caliber": 12.5})
    snap3 = client.get(f"/batches/{batch}/matching").json()
    assert snap3["max_sets"] == 2                 # B1-L1、B2-LX
    pair_map = {p["body_piece_no"]: p["lid_piece_no"] for p in snap3["pairs"]}
    assert pair_map == {"B1": "L1", "B2": "LX"}

    # 试合判定同样基于补录后的可配关系：B2-LX 可登记
    r = client.post(
        f"/batches/{batch}/attempts",
        json={"body_piece_no": "B2", "lid_piece_no": "LX", "fit_ok": True},
    )
    assert r.status_code == 200
    assert r.json()["outcome"] == "matched"
    assert r.json()["max_sets_before"] == 2


def test_failed_fit_invalidates_cache_and_judgment_reflects_exclusion(client: TestClient) -> None:
    _seed(client)
    batch = "CACHE-1"
    # 预热：B1-L1 此时可成套
    assert client.get(f"/batches/{batch}/matching").json()["max_sets"] == 3
    r_ok = client.post(
        f"/batches/{batch}/attempts",
        json={"body_piece_no": "B1", "lid_piece_no": "L1", "fit_ok": True},
    )
    assert r_ok.status_code == 200
    # 回滚现场：另起一个干净批次验证“试不合后同对判定变化”
    batch2 = "CACHE-2"
    _seed(client, batch2)
    client.get(f"/batches/{batch2}/matching")  # 预热缓存

    # 试不合 B1-L1 入账（版本 +1，缓存失效）
    r = client.post(
        f"/batches/{batch2}/attempts",
        json={"body_piece_no": "B1", "lid_piece_no": "L1", "fit_ok": False},
    )
    assert r.status_code == 200 and r.json()["outcome"] == "excluded"

    # 查询反映新关系：排除清单 +1，且整批重新求解
    solver.reset_counters()
    snap = client.get(f"/batches/{batch2}/matching").json()
    assert snap["exclusion_count"] == 1
    assert _full_solves() == 1

    # 再试同一对 -> PAIR_EXCLUDED（判定基于入账后的新状态）
    r2 = client.post(
        f"/batches/{batch2}/attempts",
        json={"body_piece_no": "B1", "lid_piece_no": "L1", "fit_ok": True},
    )
    assert r2.status_code == 409
    assert r2.json()["detail"]["reason_code"] == "PAIR_EXCLUDED"


def test_cache_key_is_scoped_per_database_file(tmp_path) -> None:
    """两个不同 SQLite 文件的同 id 批次不得互相串缓存。"""
    from app import database, service

    solver.clear_cache()
    solver.reset_counters()
    db_a = str(tmp_path / "a.db")
    db_b = str(tmp_path / "b.db")
    try:
        for path, batch_no in ((db_a, "SAME-NO"), (db_b, "SAME-NO")):
            conn = database.connect(path)
            database.init_db(conn)
            service.create_batch(conn, batch_no, None)
            batch = service.get_batch(conn, batch_no)
            service.add_body(conn, batch["id"], "B1", 8.0, 9.0)
            service.add_lid(conn, batch["id"], "L1", 8.1)
            service.get_matching_snapshot(conn, batch_no)
            conn.close()
        # 两个库各触发一次独立整批求解，没有命中彼此的缓存
        assert _full_solves() == 2
    finally:
        solver.clear_cache()
        solver.reset_counters()


def test_stale_entry_is_refreshed_by_signature_when_db_changes_outside_service(
    client: TestClient, tmp_path
) -> None:
    """另一连接直接改库（不递增版本）时，状态指纹兜底强制重新求解。"""
    from app import database

    batch = "EXT-1"
    _seed(client, batch)
    # 经 API 预热缓存
    snap = client.get(f"/batches/{batch}/matching").json()
    assert snap["max_sets"] == 3
    solver.reset_counters()

    # 用独立连接直接 SQL 排除 B2-L1（绕过 service，版本不动），
    # 模拟其他进程/连接在库层面改了可配关系
    db_file = tmp_path / "test.db"
    other = database.connect(str(db_file))
    try:
        row = other.execute("SELECT id FROM batches WHERE batch_no = ?", (batch,)).fetchone()
        bid = other.execute(
            "SELECT id FROM bodies WHERE batch_id=? AND piece_no='B2'", (row["id"],)
        ).fetchone()["id"]
        lid = other.execute(
            "SELECT id FROM lids WHERE batch_id=? AND piece_no='L1'", (row["id"],)
        ).fetchone()["id"]
        other.execute(
            "INSERT INTO exclusions (batch_id, body_id, lid_id) VALUES (?, ?, ?)",
            (row["id"], bid, lid),
        )
        other.commit()
    finally:
        other.close()

    # 指纹（排除对数）不符 -> 缓存未命中、重新整批求解，结果反映新关系
    snap2 = client.get(f"/batches/{batch}/matching").json()
    assert snap2["exclusion_count"] == 1
    assert snap2["state_version"] == 1          # 版本确实没涨
    assert _full_solves() == 1                  # 但仍重新求解，没有误用旧缓存
    pair_map = {p["body_piece_no"]: p["lid_piece_no"] for p in snap2["pairs"]}
    assert pair_map["B2"] != "L1"

    # 试合判定同样基于新关系：B2-L1 被拒（PAIR_EXCLUDED）
    r = client.post(
        f"/batches/{batch}/attempts",
        json={"body_piece_no": "B2", "lid_piece_no": "L1", "fit_ok": True},
    )
    assert r.status_code == 409
    assert r.json()["detail"]["reason_code"] == "PAIR_EXCLUDED"
