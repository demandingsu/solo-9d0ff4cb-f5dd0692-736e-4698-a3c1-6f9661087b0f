"""排印顺序求解器（纯函数，不依赖数据库 / Web）。

领域模型
--------
* 字的种类由 ``(字形, 字号)`` 唯一确定，数量用整数计数。
* 每页有一张用字表 ``req``：开排时必须一次性发齐该页全部用字。
* 每页印完后本可拆版还字；但若该页有 ``pair_id`` 指向对样页，
  则必须等对样页也印完，两版才能一起拆、一起还字。
* 规划起点的资源由三部分组成：
  1. ``loose``：当前散字池（已入账的实收还字都在这里）；
  2. ``prelocked``：已经报完工、但因对样约束尚未拆版的各版，
     其字仍锁在版上，值为该轮登记的实收字数（没有实收时用用字表预估）；
  3. 待排页 ``remaining``：尚未开排的页，顺序由本求解器排出。

模拟一条顺序时，对每一页：

1. 开排前检查散字池是否盖得住该页用字表（发齐才开排）；
2. 扣减该页用字（字进入该页版）；
3. 报完工后决定哪些版本轮可拆：
   - 无对样页：本版立即拆，按预计（用字表）数量还字；
   - 对样页已在版上等待（出现在 ``held``）：两版同拆，
     等待版按其锁定向量（实收或预估）还字，本版按用字表预计还字；
   - 对样页尚未印完：本版继续留版，字保持锁定。

DFS + 记忆化搜索所有可行顺序；``n <= 14``，且资源约束会大量剪枝。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

#: (字形, 字号) -> 数量
Key = tuple[str, int]
Vec = dict[Key, int]


def freeze_vec(v: Optional[Vec]) -> tuple[tuple[str, int, int], ...]:
    """把向量冻成可哈希、可做缓存键的有序元组（丢弃 0 项）。"""
    if not v:
        return ()
    return tuple(sorted((c, s, n) for (c, s), n in v.items() if n))


def covers(pool: Vec, req: Vec) -> bool:
    """散字池是否能一次性发齐 ``req``。"""
    for k, need in req.items():
        if need <= 0:
            continue
        if pool.get(k, 0) < need:
            return False
    return True


def deduct(pool: Vec, req: Vec) -> Vec:
    """返回扣减后的新池（调用前应先 :func:`covers`）。"""
    out = dict(pool)
    for k, n in req.items():
        out[k] = out.get(k, 0) - n
        if out[k] == 0:
            del out[k]
    return out


def add_vec(pool: Vec, vec: Vec) -> Vec:
    """返回并入还字后的新池。"""
    out = dict(pool)
    for k, n in vec.items():
        if n:
            out[k] = out.get(k, 0) + n
    return out


def merge_vecs(*vecs: Vec) -> Vec:
    out: Vec = {}
    for v in vecs:
        for k, n in v.items():
            out[k] = out.get(k, 0) + n
    return out


@dataclass(frozen=True)
class PageSpec:
    id: str
    code: str
    title: Optional[str]
    req: Vec
    pair_id: Optional[str]


@dataclass
class Snapshot:
    """一次规划所需的全部当前局面。"""

    loose: Vec
    pages: dict[str, PageSpec]
    remaining: frozenset[str]
    #: 已完工但未拆版的页 id -> 该版锁定的还字向量（实收优先）
    prelocked: dict[str, Vec] = field(default_factory=dict)

    def page(self, pid: str) -> PageSpec:
        return self.pages[pid]


@dataclass
class StepTrace:
    page_id: str
    issued: Vec
    #: 本步实际拆版归还的合并向量
    released: Vec
    #: 本步被拆的版（可能含对样伙伴）
    released_forms: tuple[str, ...]
    pool_after: Vec
    held_after: dict[str, Vec]


def advance(
    pool: Vec, held: dict[str, Vec], p: str, pages: dict[str, PageSpec]
) -> Optional[tuple[Vec, dict[str, Vec], Vec, tuple[str, ...]]]:
    """模拟页 ``p`` 开排并报完工后的资源变化。

    资源不足（无法发齐）时返回 ``None``。
    """
    spec = pages[p]
    req = spec.req
    if not covers(pool, req):
        return None

    # 发齐该页用字：从散字池扣出，锁入本版。
    pool = deduct(pool, req)

    new_held = dict(held)
    released: Vec = {}
    released_forms: list[str] = []
    pair = spec.pair_id

    if pair is None:
        # 无对样页：印完即可拆版，按用字表预计还字。
        released = dict(req)
        released_forms = [p]
    elif pair in new_held:
        # 对样页已印完并在等待：两版本轮一起拆。
        partner_vec = new_held.pop(pair)
        released = merge_vecs(partner_vec, req)
        released_forms = [pair, p]
    else:
        # 对样页还没印：本版留版，字不退回。
        new_held[p] = dict(req)

    pool = add_vec(pool, released)
    return pool, new_held, released, tuple(released_forms)


def _candidate_score(p: str, pool: Vec, held: dict[str, Vec], pages: dict[str, PageSpec]):
    """启发式排序：越紧的页越先试；能立刻拆对样版还字的优先。"""
    spec = pages[p]
    tight = 0.0
    for k, need in spec.req.items():
        have = pool.get(k, 0)
        ratio = have / need if need else 999.0
        tight = max(tight, ratio)  # 最大的“勉强程度”
    closes_pair = 0 if spec.pair_id in held else 1
    is_pair_first = 0 if spec.pair_id is not None and spec.pair_id not in held else 1
    # 元组升序：先 closepair(0)，再 pair-first(0)，再紧张度小的
    return (closes_pair, is_pair_first, round(tight, 6), spec.code)


def _search(
    pool: Vec,
    rem: frozenset[str],
    held: dict[str, Vec],
    pages: dict[str, PageSpec],
    memo: dict,
) -> Optional[tuple[str, ...]]:
    if not rem:
        return ()

    key = (
        freeze_vec(pool),
        tuple(sorted((pid, freeze_vec(v)) for pid, v in held.items())),
        tuple(sorted(rem)),
    )
    if key in memo:
        return memo[key]

    candidates = [p for p in rem if covers(pool, pages[p].req)]
    candidates.sort(key=lambda p: _candidate_score(p, pool, held, pages))

    result: Optional[tuple[str, ...]] = None
    for p in candidates:
        tr = advance(pool, held, p, pages)
        if tr is None:
            continue
        npool, nheld, _rel, _forms = tr
        tail = _search(npool, rem - frozenset({p}), nheld, pages, memo)
        if tail is not None:
            result = (p,) + tail
            break

    memo[key] = result
    return result


def find_order(snap: Snapshot, first_page_id: Optional[str] = None) -> Optional[tuple[str, ...]]:
    """排出能印完 ``snap.remaining`` 的顺序；无解返回 ``None``。

    若指定 ``first_page_id``，则强制该页打头（用于“所选页打头也能印完”的闸门检查）。
    """
    if first_page_id is not None:
        if first_page_id not in snap.remaining:
            return None
        tr = advance(dict(snap.loose), dict(snap.prelocked), first_page_id, snap.pages)
        if tr is None:
            return None
        pool, held, _rel, _forms = tr
        tail = _search(
            pool,
            snap.remaining - frozenset({first_page_id}),
            held,
            snap.pages,
            {},
        )
        if tail is None:
            return None
        return (first_page_id,) + tail

    return _search(dict(snap.loose), frozenset(snap.remaining), dict(snap.prelocked), snap.pages, {})


def trace_order(snap: Snapshot, order: tuple[str, ...] | list[str]) -> list[StepTrace]:
    """按给定顺序重放，生成每一步的发字 / 还字 / 池余量明细。"""
    pool = dict(snap.loose)
    held = dict(snap.prelocked)
    traces: list[StepTrace] = []
    for pid in order:
        tr = advance(pool, held, pid, snap.pages)
        if tr is None:
            raise ValueError(f"顺序在页 {pid}（{snap.pages[pid].code}）处无法发齐用字")
        pool, held, released, forms = tr
        traces.append(
            StepTrace(
                page_id=pid,
                issued=dict(snap.pages[pid].req),
                released=dict(released),
                released_forms=forms,
                pool_after=dict(pool),
                held_after=dict(held),
            )
        )
    return traces


def greedy_path(snap: Snapshot, first_page_id: Optional[str] = None) -> tuple[list[str], Vec, dict[str, Vec], frozenset[str]]:
    """不带回溯的贪心走一遍，用于无解时给出卡点诊断。"""
    pool = dict(snap.loose)
    held = dict(snap.prelocked)
    rem = frozenset(snap.remaining)
    path: list[str] = []
    if first_page_id is not None and first_page_id in rem:
        tr = advance(pool, held, first_page_id, snap.pages)
        if tr is not None:
            pool, held, _r, _f = tr
            path.append(first_page_id)
            rem -= frozenset({first_page_id})
    while rem:
        candidates = [p for p in rem if covers(pool, snap.pages[p].req)]
        if not candidates:
            break
        candidates.sort(key=lambda p: _candidate_score(p, pool, held, snap.pages))
        p = candidates[0]
        tr = advance(pool, held, p, snap.pages)
        if tr is None:
            break
        pool, held, _r, _f = tr
        path.append(p)
        rem -= frozenset({p})
    return path, pool, held, rem


def diagnose(snap: Snapshot, first_page_id: Optional[str] = None) -> dict:
    """生成中文可操作的无解诊断（缺口 / 贪心卡点 / 涉及对样关系）。"""
    path, stuck_pool, held, stuck = greedy_path(snap, first_page_id)

    deficits = []
    for pid in sorted(stuck, key=lambda x: snap.pages[x].code):
        spec = snap.pages[pid]
        missing = []
        for k, need in sorted(spec.req.items(), key=lambda kv: (kv[0][1], kv[0][0])):
            have = stuck_pool.get(k, 0)
            short = max(0, need - have)
            if short > 0:
                missing.append(
                    {"char": k[0], "size": k[1], "need": need, "have": have, "short": short}
                )
        if missing:
            pair = spec.pair_id
            deficits.append(
                {
                    "page_id": pid,
                    "code": spec.code,
                    "title": spec.title,
                    "pair_code": snap.pages[pair].code if pair else None,
                    "missing": missing,
                }
            )

    # 全局结构性提示：哪些字即便所有版都拆完、按用字表全退也不够。
    total_stock = dict(snap.loose)
    for v in snap.prelocked.values():
        total_stock = add_vec(total_stock, v)
    structural = []
    demand: Vec = {}
    for pid in snap.remaining:
        demand = add_vec(demand, snap.pages[pid].req)
    for k, need_total in sorted(demand.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        stock_total = total_stock.get(k, 0)
        # 对样约束下同对两版要同时占字，按对合并峰值更准确；这里给总量视角。
        if stock_total < need_total:
            structural.append(
                {"char": k[0], "size": k[1], "total_demand": need_total, "total_type": stock_total}
            )

    return {
        "greedy_path": path,
        "greedy_codes": [snap.pages[p].code for p in path],
        "stuck_page_ids": sorted(stuck, key=lambda x: snap.pages[x].code),
        "deficits": deficits,
        "shortage_keys": structural,
        "held_forms": [
            {"page_id": pid, "code": snap.pages[pid].code, "vector": [
                {"char": c, "size": s, "count": n} for (c, s), n in sorted(v.items())
            ]}
            for pid, v in sorted(held.items(), key=lambda kv: snap.pages[kv[0]].code)
        ],
    }


def order_codes(snap: Snapshot, order: tuple[str, ...]) -> list[str]:
    return [snap.pages[p].code for p in order]
