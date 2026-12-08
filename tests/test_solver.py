"""求解器纯逻辑测试：对样延迟还字、资源峰值、强制打头、性能。"""

import time

from app.solver import (
    Snapshot,
    PageSpec,
    advance,
    find_order,
    trace_order,
)


def spec(pid, req, pair=None, code=None):
    return PageSpec(id=pid, code=code or pid, title=None, req=dict(req), pair_id=pair)


def snap(loose, pages, remaining, prelocked=None):
    return Snapshot(
        loose=dict(loose),
        pages={p.id: p for p in pages},
        remaining=frozenset(remaining),
        prelocked=dict(prelocked or {}),
    )


def test_unpaired_page_is_net_zero_and_any_order_works():
    pages = [spec("p1", {("一", 16): 3}), spec("p2", {("一", 16): 2})]
    s = snap({("一", 16): 5}, pages, ["p1", "p2"])
    order = find_order(s)
    assert order is not None and set(order) == {"p1", "p2"}
    traces = trace_order(s, order)
    # 每步拆版后池余量都回到初始（按用字表全额预计还字）
    for t in traces:
        assert t.pool_after.get(("一", 16)) == 5


def test_pair_requires_combined_peak_stock():
    # 对样 A 用 3、B 用 2，同键合计 5；存量只有 4 => 无解。
    pages = [
        spec("A", {("甲", 16): 3}, pair="B"),
        spec("B", {("甲", 16): 2}, pair="A"),
    ]
    s = snap({("甲", 16): 4}, pages, ["A", "B"])
    assert find_order(s) is None

    s_ok = snap({("甲", 16): 5}, pages, ["A", "B"])
    order = find_order(s_ok)
    assert order == ("A", "B") or order == ("B", "A")
    traces = trace_order(s_ok, order)
    # 第一页印完不还字（对样未齐），池被占用
    first = traces[0]
    assert first.released == {}
    assert first.released_forms == ()
    assert first.pool_after.get(("甲", 16)) == 2  # 5 - 3（若 A 打头）
    # 第二页完工两版同拆，归还合计 5
    second = traces[1]
    assert set(second.released_forms) == {"A", "B"}
    assert second.pool_after.get(("甲", 16)) == 5


def test_forced_head_can_fail_even_though_head_is_issuable():
    # 局面：H 已印完留版，锁甲×3（实收），散字只剩甲×2，伙伴 Q 待排；
    # 新对样 C(甲×2)-D(甲×3)。选 C 打头能发字但随后卡死；Q 打头可拆 H 放行。
    pages = [
        spec("H", {("甲", 16): 3}, pair="Q"),
        spec("Q", {("甲", 16): 2}, pair="H"),
        spec("C", {("甲", 16): 2}, pair="D"),
        spec("D", {("甲", 16): 3}, pair="C"),
    ]
    s = snap(
        {("甲", 16): 2},
        pages,
        ["Q", "C", "D"],
        prelocked={"H": {("甲", 16): 3}},
    )
    assert find_order(s, first_page_id="C") is None
    order_q = find_order(s, first_page_id="Q")
    assert order_q is not None and order_q[0] == "Q"
    # Q 第一步即与留版 H 同拆，实际锁定向量 3 也归还
    traces = trace_order(s, order_q)
    assert ("H", "Q") == tuple(traces[0].released_forms) or set(traces[0].released_forms) == {"H", "Q"}
    assert traces[0].pool_after.get(("甲", 16)) == 5


def test_forced_head_not_in_remaining():
    pages = [spec("p1", {("一", 12): 1})]
    s = snap({("一", 12): 1}, pages, ["p1"], prelocked={"old": {("一", 12): 1}})
    assert find_order(s, first_page_id="old") is None


def test_search_handles_14_pages_quickly_when_unsolvable():
    # 14 页共享一个稀缺字、每页需求大于存量 => 快速失败，不发生阶乘爆炸。
    pages = [spec(f"p{i:02d}", {("稀", 24): 4}, pair=(f"p{i+1:02d}" if i % 2 == 0 else f"p{i-1:02d}"))
              for i in range(14)]
    s = snap({("稀", 24): 1}, pages, [f"p{i:02d}" for i in range(14)])
    t0 = time.perf_counter()
    order = find_order(s)
    elapsed = time.perf_counter() - t0
    assert order is None
    assert elapsed < 2.0, f"求解耗时过长：{elapsed:.2f}s"


def test_advance_returns_none_when_insufficient():
    p = spec("p", {("字", 16): 5})
    tr = advance({("字", 16): 3}, {}, "p", {"p": p})
    assert tr is None
