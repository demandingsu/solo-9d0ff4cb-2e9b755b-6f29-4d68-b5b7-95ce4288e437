"""进程内整批求解缓存：让配盖查询与试合登记共用同一批 Kuhn 求解结果。

缓存对象
--------
同一服务进程内，每个批次在某个“已入账状态”下的整批求解结果
（余件邻接表、最多套数、一种最优配对，以及构造它的状态快照）只求解一次，
封装为不可变的 :class:`SolveEntry` 缓存起来。

复用规则
--------
- 配盖查询（``GET .../matching``）：状态指纹命中缓存时直接复用，不再求解；
- 试合登记：先用缓存的整批结果得到“登记前最多套数”，只对锁定该对后的
  余件图补一次**残量求解**；登记成功后把残量结果直接作为新状态的缓存，
  下一次查询/试合命中缓存，无须从头求解；
- 任何改变可配关系的入账（新增壶身/盖、试不合排除、试合成套）都会让旧
  缓存失效或被新状态结果替换；试合被拒绝不改变状态，缓存保持有效；
- 缓存以 ``(库文件, 批次 id)`` 为键，并带状态指纹（版本 + 各类件数）。
  指纹不符（例如另一进程/连接改了库，或补录未递增版本）会自动重新求解，
  绝不会复用过期结果。

求解计数
--------
:func:`get_counters` 统计本进程累计的整批求解（``full``）与残量求解
（``residual``）次数，以及缓存命中/未命中次数，供测试与优化核对使用。
"""
from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass
from typing import Any

from . import matching

# 进程级缓存锁（可重入）。只保护缓存字典与计数器，不做 DB I/O 时不长持。
_cache_lock = threading.RLock()
_solve_cache: dict[tuple[str, int], "SolveEntry"] = {}

# 单进程累计统计：整批求解 / 残量求解 / 缓存命中 / 缓存未命中
_solve_counts = {"full": 0, "residual": 0, "cache_hits": 0, "cache_misses": 0}


@dataclass(frozen=True)
class SolveEntry:
    """某个批次某个已入账状态下的一次整批求解结果（容器均不可变）。"""

    signature: tuple[int, ...]
    # 余件二分图邻接表（值冻结为元组）
    adjacency: dict[int, tuple[int, ...]]
    # 余件最大套数与达到该套数的一种最优配对
    max_sets: int
    pairs: tuple[tuple[int, int], ...]
    # 构造该结果时的状态快照（只读复用，禁止修改）
    bodies: tuple[matching.Body, ...]
    lids: tuple[matching.Lid, ...]
    body_by_id: dict[int, matching.Body]
    lid_by_id: dict[int, matching.Lid]
    excluded_pairs: frozenset[tuple[int, int]]
    matched_pairs: tuple[tuple[int, int], ...]
    matched_body_ids: frozenset[int]
    matched_lid_ids: frozenset[int]


# ---------- 缓存键与状态指纹 ----------
def db_key(conn: sqlite3.Connection) -> str:
    """返回连接对应的主库文件标识，作为缓存键的一部分。

    不同 SQLite 文件（如各测试用的临时库）即使批次 id 相同也不会串缓存。
    """
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main":
            return row[2] or f"conn-{id(conn)}"
    return f"conn-{id(conn)}"


def make_signature(
    state_version: int,
    body_count: int,
    lid_count: int,
    exclusion_count: int,
    matched_count: int,
) -> tuple[int, ...]:
    """状态指纹：版本 + 壶身/盖/排除对/成套数。

    补录壶身/盖不一定递增 ``state_version``，因此件数必须进入指纹，
    保证“版本没变但可配关系已变”时旧缓存不会被误用。
    """
    return (state_version, body_count, lid_count, exclusion_count, matched_count)


# ---------- 计数与缓存维护 ----------
def get_counters() -> dict[str, int]:
    with _cache_lock:
        return dict(_solve_counts)


def reset_counters() -> dict[str, int]:
    """清零计数（测试用），返回清零后的计数快照。"""
    with _cache_lock:
        for key in _solve_counts:
            _solve_counts[key] = 0
        return dict(_solve_counts)


def clear_cache() -> None:
    """清空全部批次的进程缓存（测试隔离用）。"""
    with _cache_lock:
        _solve_cache.clear()


def cache_size() -> int:
    """当前缓存的批次条目数（运维观察用）。"""
    with _cache_lock:
        return len(_solve_cache)


def invalidate(database: str, batch_id: int) -> None:
    """使某批次的缓存失效。状态指纹兜底之外的显式失效，及时释放内存。"""
    with _cache_lock:
        _solve_cache.pop((database, batch_id), None)


def get_cached(
    database: str, batch_id: int, signature: tuple[int, ...]
) -> SolveEntry | None:
    """指纹一致才返回缓存条目；否则视为未命中。"""
    with _cache_lock:
        entry = _solve_cache.get((database, batch_id))
        if entry is not None and entry.signature == signature:
            _solve_counts["cache_hits"] += 1
            return entry
        _solve_counts["cache_misses"] += 1
        return None


def store(database: str, batch_id: int, entry: SolveEntry) -> None:
    with _cache_lock:
        _solve_cache[(database, batch_id)] = entry


# ---------- 整批求解与成套后的派生求解 ----------
def solve_full(
    snapshot: dict[str, Any], signature: tuple[int, ...]
) -> SolveEntry:
    """基于一份状态快照做一次整批 Kuhn 求解并封装成缓存条目。"""
    adjacency = matching.build_adjacency(
        snapshot["bodies"],
        snapshot["lids"],
        snapshot["excluded_pairs"],
        snapshot["matched_body_ids"],
        snapshot["matched_lid_ids"],
    )
    with _cache_lock:
        _solve_counts["full"] += 1
    max_sets, pairs = matching.solve_adjacency(adjacency)
    return _build_entry(snapshot, signature, adjacency, max_sets, pairs)


def solve_and_store(
    database: str,
    batch_id: int,
    signature: tuple[int, ...],
    snapshot: dict[str, Any],
) -> SolveEntry:
    """整批求解后写入缓存并返回（双重检查，避免并发重复写入）。"""
    entry = solve_full(snapshot, signature)
    with _cache_lock:
        existing = _solve_cache.get((database, batch_id))
        if existing is not None and existing.signature == signature:
            return existing
        _solve_cache[(database, batch_id)] = entry
        return entry


def derive_after_match(
    entry: SolveEntry,
    body_id: int,
    lid_id: int,
    new_signature: tuple[int, ...],
) -> SolveEntry:
    """试合成套后的派生求解：复用整批邻接表，只对剩余余件求解一次。

    新条目的余件图即“锁定该对”后的残量图，其最大匹配就是成套后的
    余件最多套数；登记成功后可直接作为新状态的缓存发布，无须整批重算。
    """
    residual_adjacency = matching.lock_pair_adjacency(
        entry.adjacency, body_id, lid_id
    )
    with _cache_lock:
        _solve_counts["residual"] += 1
    residual_size, residual_pairs = matching.solve_adjacency(residual_adjacency)

    matched_pairs = entry.matched_pairs + ((body_id, lid_id),)
    return SolveEntry(
        signature=new_signature,
        adjacency={bid: tuple(neighbors) for bid, neighbors in residual_adjacency.items()},
        max_sets=residual_size,
        pairs=tuple(residual_pairs),
        bodies=entry.bodies,
        lids=entry.lids,
        body_by_id=entry.body_by_id,
        lid_by_id=entry.lid_by_id,
        excluded_pairs=entry.excluded_pairs,
        matched_pairs=matched_pairs,
        matched_body_ids=entry.matched_body_ids | frozenset((body_id,)),
        matched_lid_ids=entry.matched_lid_ids | frozenset((lid_id,)),
    )


def _build_entry(
    snapshot: dict[str, Any],
    signature: tuple[int, ...],
    adjacency: dict[int, list[int]],
    max_sets: int,
    pairs: list[tuple[int, int]],
) -> SolveEntry:
    return SolveEntry(
        signature=signature,
        adjacency={bid: tuple(neighbors) for bid, neighbors in adjacency.items()},
        max_sets=max_sets,
        pairs=tuple(pairs),
        bodies=tuple(snapshot["bodies"]),
        lids=tuple(snapshot["lids"]),
        body_by_id=snapshot["body_by_id"],
        lid_by_id=snapshot["lid_by_id"],
        excluded_pairs=frozenset(snapshot["excluded_pairs"]),
        matched_pairs=tuple(snapshot["matched_pairs"]),
        matched_body_ids=frozenset(snapshot["matched_body_ids"]),
        matched_lid_ids=frozenset(snapshot["matched_lid_ids"]),
    )
