"""端到端关键流程测试（FastAPI TestClient + 临时 SQLite）。"""

import pytest

from conftest import page_by_code, usage_items


DEMO = "demo-qianziwen"


# ---------------------------------------------------------------- 基础

def test_health_docs_openapi(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["status"] == "ok"
    r = client.get("/docs")
    assert r.status_code == 200 and "swagger" in r.text.lower()
    r = client.get("/openapi.json")
    assert r.status_code == 200
    paths = r.json()["paths"]
    for p in ["/api/batches/{batch_id}/plan",
              "/api/batches/{batch_id}/dispatch",
              "/api/batches/{batch_id}/complete"]:
        assert p in paths
    # 根路径跳转 /docs
    r = client.get("/", follow_redirects=False)
    assert r.status_code in (302, 307) and r.headers["location"] == "/docs"


def test_seed_batch_has_10_pages_and_two_pairs(client):
    b = client.get(f"/api/batches/{DEMO}").json()
    assert b["page_count"] == 10 and b["max_pages"] == 14
    codes = {p["code"] for p in b["pages"]}
    assert {"P01", "P03", "P04", "P07", "P08", "P10"} <= codes
    by_code = {p["code"]: p for p in b["pages"]}
    assert by_code["P03"]["pair_code"] == "P04"
    assert by_code["P04"]["pair_code"] == "P03"
    assert by_code["P07"]["pair_code"] == "P08"
    assert by_code["P08"]["pair_code"] == "P07"
    assert all(p["usage"] for p in b["pages"])
    loose = client.get("/api/loose").json()
    assert loose["total_kinds"] >= 40


def test_demo_plan_is_feasible_and_pairs_are_adjacent(client):
    plan = client.get(f"/api/batches/{DEMO}/plan").json()
    assert plan["feasible"] is True
    assert len(plan["order"]) == 10
    codes = plan["order_codes"]
    assert len(set(codes)) == 10
    assert codes[codes.index("P03") + 1] == "P04"
    assert codes[codes.index("P07") + 1] == "P08"
    assert len(plan["steps"]) == 10
    assert "无解" not in plan["message"]


# ---------------------------------------------------------------- 完整幸福路径

def test_full_happy_path_conserves_type_and_records_once(client, loose_map):
    client.post("/api/admin/reset-demo", json={})
    before = loose_map()
    plan = client.post(f"/api/batches/{DEMO}/plan", json={}).json()
    order = plan["order"]

    for pid in order:
        batch = client.get(f"/api/batches/{DEMO}").json()
        page = next(p for p in batch["pages"] if p["id"] == pid)
        # 闸门：按规划顺序选该页打头，必须放行
        d = client.post(f"/api/batches/{DEMO}/dispatch", json={"page_id": pid})
        assert d.status_code == 200, d.text
        assert d.json()["ok"] is True
        assert d.json()["page"]["status"] == "dispatched"

        # 报完工：实收照抄用字表（无损耗）
        c = client.post(
            f"/api/batches/{DEMO}/complete",
            json={"reports": [{"page_id": pid, "actual": usage_items(page)}]},
        )
        assert c.status_code == 200, c.text
        body = c.json()
        assert any(a["page_id"] == pid for a in body["accepted"])

    batch = client.get(f"/api/batches/{DEMO}").json()
    assert all(p["status"] == "returned" for p in batch["pages"])

    # 全额实收、全部拆版 => 散字与开工前完全一致（守恒）
    after = loose_map()
    assert after == before

    recs = client.get(f"/api/batches/{DEMO}/returns").json()["items"]
    assert len(recs) == 10  # 每页一条入账记录

    ledger = client.get(f"/api/batches/{DEMO}/ledger?limit=1000").json()["items"]
    return_rows = [r for r in ledger if r["change_type"] == "return"]
    issue_rows = [r for r in ledger if r["change_type"] == "issue"]
    # 每个字形明细一行账本；但每页各有一组 issue / return 事件
    assert len({r["page_id"] for r in return_rows}) == 10
    assert len({r["page_id"] for r in issue_rows}) == 10
    assert len(return_rows) == sum(len(p["usage"]) for p in batch["pages"])

    # 重复报同一页：只入账一次，散字不变
    p01 = next(p for p in batch["pages"] if p["code"] == "P01")
    loose_before_dup = loose_map()
    dup = client.post(
        f"/api/batches/{DEMO}/complete",
        json={"reports": [{"page_id": p01["id"],
                           "actual": [{"char": "千", "size": 24, "count": 999}]}]},
    )
    assert dup.status_code == 200
    assert any(d["page_id"] == p01["id"] and d["reason"] == "already_returned"
               for d in dup.json()["duplicates"])
    assert loose_map() == loose_before_dup
    assert len(client.get(f"/api/batches/{DEMO}/returns").json()["items"]) == 10

    # 同一请求里重复页也只处理一次
    dup2 = client.post(
        f"/api/batches/{DEMO}/complete",
        json={"reports": [
            {"page_id": p01["id"], "actual": []},
            {"page_id": p01["id"], "actual": []},
        ]},
    )
    assert dup2.status_code == 200
    assert len(dup2.json()["duplicates"]) >= 2


# ---------------------------------------------------------------- 开排闸门陷阱

TRAP_BATCH = {
    "name": "闸门陷阱批次",
    "pages": [
        {"code": "H", "title": "留版对样甲", "pair_code": "Q",
         "usage": [{"char": "甲", "size": 16, "count": 3}]},
        {"code": "Q", "title": "伙伴Q", "pair_code": "H",
         "usage": [{"char": "甲", "size": 16, "count": 2}]},
        {"code": "C", "title": "新对样C", "pair_code": "D",
         "usage": [{"char": "甲", "size": 16, "count": 2}]},
        {"code": "D", "title": "新对样D", "pair_code": "C",
         "usage": [{"char": "甲", "size": 16, "count": 3}]},
    ],
}


def _setup_trap(client):
    r = client.post("/api/loose/adjust", json={"items": [{"char": "甲", "size": 16, "delta": 5}]})
    assert r.status_code == 200, r.text
    r = client.post("/api/batches", json=TRAP_BATCH)
    assert r.status_code == 201, r.text
    bid = r.json()["id"]
    batch = client.get(f"/api/batches/{bid}").json()
    ids = {p["code"]: p["id"] for p in batch["pages"]}
    return bid, ids


def test_gate_rejects_trap_head_without_touching_loose(client, loose_map):
    bid, ids = _setup_trap(client)

    # 先把 H 印完并报完工（实收足额），H 因等 Q 而留版，散字中甲剩 2。
    assert client.post(f"/api/batches/{bid}/dispatch", json={"page_id": ids["H"]}).status_code == 200
    c = client.post(f"/api/batches/{bid}/complete",
                    json={"reports": [{"page_id": ids["H"],
                                       "actual": [{"char": "甲", "size": 16, "count": 3}]}]})
    assert c.status_code == 200
    assert c.json()["posted"] == []  # H 的对样 Q 未印，本轮不可拆
    assert loose_map().get(("甲", 16)) == 2

    # C 现在确实能发齐（池有 2），但 C 打头无法印完余页 => 409，散字照旧
    r = client.post(f"/api/batches/{bid}/dispatch", json={"page_id": ids["C"]})
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "head_cannot_finish"
    assert err["details"]["plan"]["feasible"] is False
    assert loose_map().get(("甲", 16)) == 2  # 关键：退回时散字照旧
    batch = client.get(f"/api/batches/{bid}").json()
    st = {p["code"]: p["status"] for p in batch["pages"]}
    assert st["C"] == "pending" and st["H"] == "printed"
    # 只读规划同样判定 C 打头无解、Q 打头有解
    p_c = client.post(f"/api/batches/{bid}/plan", json={"first_page_id": ids["C"]}).json()
    assert p_c["feasible"] is False
    p_q = client.post(f"/api/batches/{bid}/plan", json={"first_page_id": ids["Q"]}).json()
    assert p_q["feasible"] is True and p_q["order_codes"][0] == "Q"

    # 走可行的 Q 打头：Q 完工时与 H 同拆，实收 3+2 入账，甲回到 5
    assert client.post(f"/api/batches/{bid}/dispatch", json={"page_id": ids["Q"]}).status_code == 200
    cq = client.post(f"/api/batches/{bid}/complete",
                     json={"reports": [{"page_id": ids["Q"],
                                        "actual": [{"char": "甲", "size": 16, "count": 2}]}]})
    assert cq.status_code == 200
    posted_codes = {f["code"] for f in cq.json()["posted"]}
    assert posted_codes == {"H", "Q"}
    assert loose_map().get(("甲", 16)) == 5

    # 再印 C-D 对样并结清
    assert client.post(f"/api/batches/{bid}/dispatch", json={"page_id": ids["C"]}).status_code == 200
    client.post(f"/api/batches/{bid}/complete",
                json={"reports": [{"page_id": ids["C"],
                                   "actual": [{"char": "甲", "size": 16, "count": 2}]}]})
    assert loose_map().get(("甲", 16)) == 3  # C 留版，字未还
    assert client.post(f"/api/batches/{bid}/dispatch", json={"page_id": ids["D"]}).status_code == 200
    cd = client.post(f"/api/batches/{bid}/complete",
                     json={"reports": [{"page_id": ids["D"],
                                        "actual": [{"char": "甲", "size": 16, "count": 3}]}]})
    assert {f["code"] for f in cd.json()["posted"]} == {"C", "D"}
    assert loose_map().get(("甲", 16)) == 5
    batch = client.get(f"/api/batches/{bid}").json()
    assert all(p["status"] == "returned" for p in batch["pages"])


# ---------------------------------------------------------------- 实报致无解仍照收

SHORT_BATCH = {
    "name": "实报损耗批次",
    "pages": [
        {"code": "P1", "title": "单页", "usage": [{"char": "丙", "size": 16, "count": 3}]},
        {"code": "A", "title": "对样A", "pair_code": "B",
         "usage": [{"char": "丙", "size": 16, "count": 2}]},
        {"code": "B", "title": "对样B", "pair_code": "A",
         "usage": [{"char": "丙", "size": 16, "count": 3}]},
    ],
}


def test_actual_shortfall_accepted_then_plan_uses_real_counts(client, loose_map):
    client.post("/api/loose/adjust", json={"items": [{"char": "丙", "size": 16, "delta": 5}]})
    bid = client.post("/api/batches", json=SHORT_BATCH).json()["id"]
    ids = {p["code"]: p["id"] for p in client.get(f"/api/batches/{bid}").json()["pages"]}

    # P1 开排需要丙×3，存量 5 足够；报完工只实收 1（2 字损耗）
    assert client.post(f"/api/batches/{bid}/dispatch", json={"page_id": ids["P1"]}).status_code == 200
    c = client.post(f"/api/batches/{bid}/complete",
                    json={"reports": [{"page_id": ids["P1"],
                                       "actual": [{"char": "丙", "size": 16, "count": 1}]}]})
    assert c.status_code == 200  # 实报哪怕让余页无解也照收
    assert loose_map().get(("丙", 16)) == 3  # 5 - 3(发) + 1(实收还)

    plan = client.get(f"/api/batches/{bid}/plan").json()
    assert plan["feasible"] is False
    assert "无解" in plan["message"]
    assert any(k["char"] == "丙" for k in plan["diagnosis"]["shortage_keys"])

    # 补 2 字后按实数（散字）重新试排 => 有解并能走完
    assert client.post("/api/loose/adjust",
                      json={"items": [{"char": "丙", "size": 16, "delta": 2}]}).status_code == 200
    plan2 = client.get(f"/api/batches/{bid}/plan").json()
    assert plan2["feasible"] is True
    order = plan2["order_codes"]
    assert order[:2] == ["A", "B"] or set(order[:2]) == {"A", "B"}

    assert client.post(f"/api/batches/{bid}/dispatch", json={"page_id": ids["A"]}).status_code == 200
    client.post(f"/api/batches/{bid}/complete",
                json={"reports": [{"page_id": ids["A"],
                                   "actual": [{"char": "丙", "size": 16, "count": 2}]}]})
    assert client.post(f"/api/batches/{bid}/dispatch", json={"page_id": ids["B"]}).status_code == 200
    client.post(f"/api/batches/{bid}/complete",
                json={"reports": [{"page_id": ids["B"],
                                   "actual": [{"char": "丙", "size": 16, "count": 3}]}]})
    assert all(p["status"] == "returned"
               for p in client.get(f"/api/batches/{bid}").json()["pages"])
    assert loose_map().get(("丙", 16)) == 5  # 3 + 2 补字；对样全退 5


# ---------------------------------------------------------------- 同拆报工（对样两页同一请求一起拆）

SAME_SPLIT_BATCH = {
    "name": "同拆报工批次",
    "pages": [
        {"code": "S1", "title": "单页", "usage": [{"char": "丁", "size": 16, "count": 2}]},
        {"code": "A", "title": "对样A", "pair_code": "B",
         "usage": [{"char": "丁", "size": 16, "count": 3}]},
        {"code": "B", "title": "对样B", "pair_code": "A",
         "usage": [{"char": "丁", "size": 16, "count": 2}]},
    ],
}


def _setup_same_split(client, stock=6):
    """丁(16) 补到 stock，建 S1(单页) + A↔B(对样) 批次，返回 (batch_id, {code: page_id})。"""
    r = client.post("/api/loose/adjust", json={"items": [{"char": "丁", "size": 16, "delta": stock}]})
    assert r.status_code == 200, r.text
    r = client.post("/api/batches", json=SAME_SPLIT_BATCH)
    assert r.status_code == 201, r.text
    bid = r.json()["id"]
    ids = {p["code"]: p["id"] for p in client.get(f"/api/batches/{bid}").json()["pages"]}
    return bid, ids


def _dispatch(client, bid, pid):
    r = client.post(f"/api/batches/{bid}/dispatch", json={"page_id": pid})
    assert r.status_code == 200, r.text


def _complete(client, bid, reports):
    return client.post(f"/api/batches/{bid}/complete", json={"reports": reports})


def test_same_split_report_posts_retained_actual_not_estimate(client, loose_map):
    """留版页同一请求点出的实收，不得被当成重复上报而按估数还字。"""
    bid, ids = _setup_same_split(client)

    # A 先印完：空实收 -> 按用字表估数 丁×3 登记，留版等 B
    _dispatch(client, bid, ids["A"])
    c = _complete(client, bid, [{"page_id": ids["A"], "actual": []}])
    assert c.status_code == 200 and c.json()["posted"] == []  # 对样未齐，留版
    assert loose_map().get(("丁", 16)) == 3  # 6 - 3（发字）

    # B 开排后，同一请求同拆报工：A 实收 丁×2（损耗 1），B 实收 丁×2
    _dispatch(client, bid, ids["B"])
    assert loose_map().get(("丁", 16)) == 1
    r = _complete(client, bid, [
        {"page_id": ids["A"], "actual": [{"char": "丁", "size": 16, "count": 2}]},
        {"page_id": ids["B"], "actual": [{"char": "丁", "size": 16, "count": 2}]},
    ])
    assert r.status_code == 200, r.text
    body = r.json()
    # A 是同拆受理，不是重复
    assert any(a["page_id"] == ids["A"] and a.get("same_split") for a in body["accepted"])
    assert not any(d["page_id"] == ids["A"] for d in body["duplicates"])
    # 两版一起入账，A 按实收 2（不是估数 3）
    posted = {f["code"]: f["returns"] for f in body["posted"]}
    assert set(posted) == {"A", "B"}
    assert posted["A"] == [{"char": "丁", "size": 16, "count": 2}]
    assert posted["B"] == [{"char": "丁", "size": 16, "count": 2}]
    # 散字按实收入账：1 + 2 + 2 = 5
    assert loose_map().get(("丁", 16)) == 5

    # 页详情与还字记录都显示入账实数
    batch = client.get(f"/api/batches/{bid}").json()
    pa = next(p for p in batch["pages"] if p["code"] == "A")
    assert pa["status"] == "returned"
    assert pa["actual"] == [{"char": "丁", "size": 16, "count": 2}]
    recs = {r["code"]: r["returns"] for r in client.get(f"/api/batches/{bid}/returns").json()["items"]}
    assert recs["A"] == [{"char": "丁", "size": 16, "count": 2}]
    assert recs["B"] == [{"char": "丁", "size": 16, "count": 2}]

    # 拆版后重报两页都标重复，散字与入账不变
    dup = _complete(client, bid, [
        {"page_id": ids["A"], "actual": [{"char": "丁", "size": 16, "count": 9}]},
        {"page_id": ids["B"], "actual": [{"char": "丁", "size": 16, "count": 9}]},
    ])
    assert dup.status_code == 200
    assert {d["reason"] for d in dup.json()["duplicates"]} == {"already_returned"}
    assert loose_map().get(("丁", 16)) == 5
    assert len(client.get(f"/api/batches/{bid}/returns").json()["items"]) == 2


def test_same_split_report_order_in_request_does_not_matter(client, loose_map):
    """同一请求先列哪版都一样：先列新完工页、再列留版页，结果相同。"""
    bid, ids = _setup_same_split(client)
    _dispatch(client, bid, ids["A"])
    _complete(client, bid, [{"page_id": ids["A"],
                             "actual": [{"char": "丁", "size": 16, "count": 3}]}])
    _dispatch(client, bid, ids["B"])
    # 先列 B（新完工）再列 A（留版同拆）
    r = _complete(client, bid, [
        {"page_id": ids["B"], "actual": [{"char": "丁", "size": 16, "count": 1}]},
        {"page_id": ids["A"], "actual": [{"char": "丁", "size": 16, "count": 2}]},
    ])
    assert r.status_code == 200, r.text
    body = r.json()
    assert any(a["page_id"] == ids["A"] and a.get("same_split") for a in body["accepted"])
    posted = {f["code"]: f["returns"] for f in body["posted"]}
    assert posted["A"] == [{"char": "丁", "size": 16, "count": 2}]
    assert posted["B"] == [{"char": "丁", "size": 16, "count": 1}]
    assert loose_map().get(("丁", 16)) == 4  # 1 + 2 + 1


def test_same_split_empty_actual_keeps_registered(client, loose_map):
    """同拆请求里没填留版实收，沿用先前登记的数。"""
    bid, ids = _setup_same_split(client)
    _dispatch(client, bid, ids["A"])
    # A 首次报完工即登记实收 丁×2
    _complete(client, bid, [{"page_id": ids["A"],
                             "actual": [{"char": "丁", "size": 16, "count": 2}]}])
    _dispatch(client, bid, ids["B"])
    r = _complete(client, bid, [
        {"page_id": ids["A"], "actual": []},  # 留版实收未填
        {"page_id": ids["B"], "actual": [{"char": "丁", "size": 16, "count": 2}]},
    ])
    assert r.status_code == 200, r.text
    body = r.json()
    acc_a = next(a for a in body["accepted"] if a["page_id"] == ids["A"])
    assert acc_a["same_split"] is True
    assert acc_a["actual"] == [{"char": "丁", "size": 16, "count": 2}]  # 沿用登记数
    posted = {f["code"]: f["returns"] for f in body["posted"]}
    assert posted["A"] == [{"char": "丁", "size": 16, "count": 2}]
    assert loose_map().get(("丁", 16)) == 5  # 1 + 2 + 2


def test_same_split_zero_actual_counts_as_zero_and_posts_despite_unsolvable(client, loose_map):
    """实收填 0 就计零；即使余页因此无解，这笔实收也照常入账。"""
    bid, ids = _setup_same_split(client)
    _dispatch(client, bid, ids["A"])
    _complete(client, bid, [{"page_id": ids["A"], "actual": []}])  # 估数 丁×3 登记
    _dispatch(client, bid, ids["B"])
    r = _complete(client, bid, [
        {"page_id": ids["A"], "actual": [{"char": "丁", "size": 16, "count": 0}]},
        {"page_id": ids["B"], "actual": [{"char": "丁", "size": 16, "count": 0}]},
    ])
    assert r.status_code == 200, r.text  # 余页无解也照收
    body = r.json()
    posted = {f["code"]: f["returns"] for f in body["posted"]}
    assert posted["A"] == [{"char": "丁", "size": 16, "count": 0}]
    assert posted["B"] == [{"char": "丁", "size": 16, "count": 0}]
    assert loose_map().get(("丁", 16)) == 1  # 6 - 3 - 2，0 实收不还字
    # 余页 S1 需 丁×2，散字仅 1 -> 无解；但两版已入账
    assert body["plan"]["feasible"] is False
    batch = client.get(f"/api/batches/{bid}").json()
    st = {p["code"]: p["status"] for p in batch["pages"]}
    assert st["A"] == "returned" and st["B"] == "returned" and st["S1"] == "pending"
    recs = {r["code"]: r["returns"] for r in client.get(f"/api/batches/{bid}/returns").json()["items"]}
    assert recs["A"] == [{"char": "丁", "size": 16, "count": 0}]


def test_same_split_request_rolls_back_cleanly_on_error(client, loose_map):
    """同拆请求夹带非法上报：整单退回，各页原状态、散字和实收都保留。"""
    bid, ids = _setup_same_split(client)
    _dispatch(client, bid, ids["A"])
    _complete(client, bid, [{"page_id": ids["A"],
                             "actual": [{"char": "丁", "size": 16, "count": 2}]}])
    _dispatch(client, bid, ids["B"])
    assert loose_map().get(("丁", 16)) == 1

    # 同一请求同拆报工，但夹带未开排的 S1 -> 整单 409 回滚
    r = _complete(client, bid, [
        {"page_id": ids["A"], "actual": [{"char": "丁", "size": 16, "count": 1}]},
        {"page_id": ids["B"], "actual": [{"char": "丁", "size": 16, "count": 2}]},
        {"page_id": ids["S1"], "actual": []},
    ])
    assert r.status_code == 409 and r.json()["error"]["code"] == "not_dispatched"

    batch = client.get(f"/api/batches/{bid}").json()
    by_code = {p["code"]: p for p in batch["pages"]}
    assert by_code["A"]["status"] == "printed"      # 原状态保留
    assert by_code["A"]["actual"] == [{"char": "丁", "size": 16, "count": 2}]  # 实收未被改写
    assert by_code["B"]["status"] == "dispatched"
    assert by_code["S1"]["status"] == "pending"
    assert loose_map().get(("丁", 16)) == 1          # 散字照旧
    assert client.get(f"/api/batches/{bid}/returns").json()["items"] == []

    # 退回后正常同拆仍可用
    r2 = _complete(client, bid, [
        {"page_id": ids["A"], "actual": [{"char": "丁", "size": 16, "count": 1}]},
        {"page_id": ids["B"], "actual": [{"char": "丁", "size": 16, "count": 2}]},
    ])
    assert r2.status_code == 200
    assert {f["code"] for f in r2.json()["posted"]} == {"A", "B"}
    assert loose_map().get(("丁", 16)) == 4  # 1 + 1 + 2


def test_retained_page_report_without_pair_in_request_is_duplicate(client, loose_map):
    """留版页的对样页不在同一请求完工时，重报仍是重复（原有幂等语义不变）。"""
    bid, ids = _setup_same_split(client)
    _dispatch(client, bid, ids["A"])
    _complete(client, bid, [{"page_id": ids["A"],
                             "actual": [{"char": "丁", "size": 16, "count": 3}]}])

    # B 还未开排：重报 A -> 重复
    r = _complete(client, bid, [{"page_id": ids["A"],
                                 "actual": [{"char": "丁", "size": 16, "count": 1}]}])
    assert r.status_code == 200
    assert [d["reason"] for d in r.json()["duplicates"]] == ["already_reported_waiting_pair"]

    # B 已开排但不在本请求中：重报 A 仍是重复
    _dispatch(client, bid, ids["B"])
    r2 = _complete(client, bid, [{"page_id": ids["A"],
                                  "actual": [{"char": "丁", "size": 16, "count": 1}]}])
    assert [d["reason"] for d in r2.json()["duplicates"]] == ["already_reported_waiting_pair"]
    batch = client.get(f"/api/batches/{bid}").json()
    pa = next(p for p in batch["pages"] if p["code"] == "A")
    assert pa["status"] == "printed"
    assert pa["actual"] == [{"char": "丁", "size": 16, "count": 3}]  # 登记数未被覆盖


# ---------------------------------------------------------------- 工位 / 校验 / 404

def test_station_busy_blocks_second_dispatch(client):
    p01 = client.get(f"/api/batches/{DEMO}").json()["pages"][0]
    assert client.post(f"/api/batches/{DEMO}/dispatch",
                       json={"page_id": p01["id"]}).status_code == 200
    p02 = client.get(f"/api/batches/{DEMO}").json()["pages"][1]
    r = client.post(f"/api/batches/{DEMO}/dispatch", json={"page_id": p02["id"]})
    assert r.status_code == 409 and r.json()["error"]["code"] == "station_busy"
    # 完工后工位释放
    c = client.post(f"/api/batches/{DEMO}/complete",
                    json={"reports": [{"page_id": p01["id"], "actual": p01["usage"]}]})
    assert c.status_code == 200


def test_batch_size_and_pair_validation(client):
    fifteen = {"name": "超页", "pages": [
        {"code": f"P{i:02d}", "usage": [{"char": "字", "size": 12, "count": 1}]}
        for i in range(15)]}
    r = client.post("/api/batches", json=fifteen)
    assert r.status_code == 422  # pydantic max_length=14

    fourteen = {"name": "十四页", "pages": [
        {"code": f"P{i:02d}", "usage": [{"char": "字", "size": 12, "count": 1}]}
        for i in range(14)]}
    assert client.post("/api/batches", json=fourteen).status_code == 201

    bad_pair = {"name": "错对样", "pages": [
        {"code": "A", "pair_code": "X", "usage": [{"char": "字", "size": 12, "count": 1}]},
        {"code": "B", "usage": [{"char": "字", "size": 12, "count": 1}]},
    ]}
    r = client.post("/api/batches", json=bad_pair)
    assert r.status_code == 400 and r.json()["error"]["code"] == "pair_not_found"

    dup_code = {"name": "重号", "pages": [
        {"code": "A", "usage": [{"char": "字", "size": 12, "count": 1}]},
        {"code": "A", "usage": [{"char": "字", "size": 12, "count": 1}]},
    ]}
    assert client.post("/api/batches", json=dup_code).status_code == 400

    dup_key = {"name": "用字表重复键", "pages": [
        {"code": "A", "usage": [
            {"char": "字", "size": 12, "count": 1},
            {"char": "字", "size": 12, "count": 2}]}]}
    assert client.post("/api/batches", json=dup_key).status_code == 422


def test_not_found_and_illegal_complete(client):
    assert client.get("/api/batches/nope").status_code == 404
    r = client.post(f"/api/batches/{DEMO}/dispatch", json={"page_id": "nope"})
    assert r.status_code == 404
    p = client.get(f"/api/batches/{DEMO}").json()["pages"][0]
    r = client.post(f"/api/batches/{DEMO}/complete",
                    json={"reports": [{"page_id": p["id"], "actual": []}]})
    assert r.status_code == 409 and r.json()["error"]["code"] == "not_dispatched"
    r = client.post(f"/api/batches/{DEMO}/complete",
                    json={"reports": [{"page_id": "ghost", "actual": []}]})
    assert r.status_code == 404


def test_loose_adjust_negative_beyond_balance_rejected(client):
    r = client.post("/api/loose/adjust",
                    json={"items": [{"char": "不存在的字", "size": 99, "delta": -1}]})
    assert r.status_code == 409 and r.json()["error"]["code"] == "loose_insufficient"


def test_reset_demo_restores_seed(client):
    client.post("/api/loose/adjust", json={"items": [{"char": "杂", "size": 1, "delta": 9}]})
    r = client.post("/api/admin/reset-demo", json={})
    assert r.status_code == 200
    data = r.json()
    assert data["batch"]["id"] == DEMO and data["batch"]["page_count"] == 10
    chars = {i["char"] for i in data["loose"]["items"]}
    assert "杂" not in chars  # 重置清掉了测试补字
    plan = client.get(f"/api/batches/{DEMO}/plan").json()
    assert plan["feasible"] is True
