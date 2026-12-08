#!/usr/bin/env python3
"""关键流程 HTTP 自测（仅标准库）。

对已经用 `docker compose up` 或 `uvicorn app.main:app` 启动的服务跑一遍：
  1. 健康检查与 /docs；
  2. 演示种子批次：规划 -> 按顺序开排 -> 全额实收报完工 -> 散字守恒、10 页入账；
  3. 重复报同一页只入账一次；
  4. 开排闸门陷阱：所选页能发字但打头无解 -> 409 且散字照旧，改走可行头后结清；
  5. 实报损耗使余页无解：完工仍照收、规划报无解；补字后按实数重排并走完；
  6. 同拆报工：对样两页同一请求一起拆，留版实收以本次上报为准（不再误判重复按估数还字）；
  7. 同拆请求夹带非法上报：整单退回，各页原状态、散字和实收保留；
  8. 同拆实收填 0 计零；余页无解这笔实收也照常入账。

用法：
    python3 scripts/selftest.py [BASE_URL]
默认 BASE_URL=http://127.0.0.1:8000
退出码 0 表示全部关键流程通过。
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
DEMO = "demo-qianziwen"
PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {name} {detail}")
    else:
        FAIL += 1
        print(f"  ❌ {name} {detail}")


def call(method: str, path: str, body=None, expect_status=None):
    url = BASE + path
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            status = resp.status
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        status = e.code
    try:
        payload = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        payload = raw
    if expect_status is not None:
        check(f"{method} {path} -> {expect_status}", status == expect_status, f"(实际 {status})")
    return status, payload


def loose_map():
    _, data = call("GET", "/api/loose")
    return {(i["char"], i["size"]): i["count"] for i in data["items"]}


def batch(bid):
    _, data = call("GET", f"/api/batches/{bid}")
    return data


def page(b, code):
    return next(p for p in b["pages"] if p["code"] == code)


def main() -> int:
    print(f"== 排印工坊 HTTP 自测，目标 {BASE} ==")

    print("\n[1] 健康检查 / Swagger 文档")
    st, h = call("GET", "/health", expect_status=200)
    check("health ok", h and h.get("status") == "ok", str(h))
    try:
        with urllib.request.urlopen(BASE + "/docs", timeout=10) as r:
            docs_html = r.read().decode("utf-8", "ignore")
            check("/docs 可访问", r.status == 200 and "swagger" in docs_html.lower())
    except Exception as e:  # noqa: BLE001
        check("/docs 可访问", False, repr(e))

    print("\n[2] 重置演示种子并求排产顺序")
    call("POST", "/api/admin/reset-demo", {}, expect_status=200)
    before = loose_map()
    _, plan = call("POST", f"/api/batches/{DEMO}/plan", {}, expect_status=200)
    check("种子方案可行", plan["feasible"] is True, "顺序：" + " → ".join(plan["order_codes"]))
    check("共 10 页", len(plan["order"]) == 10)
    codes = plan["order_codes"]
    check("对样 P03/P04 相邻同拆", codes.index("P03") + 1 == codes.index("P04"))
    check("对样 P07/P08 相邻同拆", codes.index("P07") + 1 == codes.index("P08"))

    print("\n[3] 按规划顺序开排 + 全额实收报完工")
    for pid in plan["order"]:
        b = batch(DEMO)
        p = next(x for x in b["pages"] if x["id"] == pid)
        st, d = call("POST", f"/api/batches/{DEMO}/dispatch", {"page_id": pid}, expect_status=200)
        check(f"开排 {p['code']} 闸门放行", d and d.get("ok") is True)
        st, c = call(
            "POST", f"/api/batches/{DEMO}/complete",
            {"reports": [{"page_id": pid, "actual": p["usage"]}]},
            expect_status=200,
        )
        check(f"报完工 {p['code']} 受理", c is not None and any(a["page_id"] == pid for a in c["accepted"]))

    b = batch(DEMO)
    check("10 页全部 returned", all(p["status"] == "returned" for p in b["pages"]))
    after = loose_map()
    check("全额实收后散字守恒", after == before, f"种类 {len(before)} -> {len(after)}")
    _, recs = call("GET", f"/api/batches/{DEMO}/returns")
    check("入账记录恰好 10 条（每页一次）", len(recs["items"]) == 10, f"实际 {len(recs['items'])}")

    print("\n[4] 重复上报同一页只入账一次")
    p01 = page(b, "P01")
    st, dup = call("POST", f"/api/batches/{DEMO}/complete",
                   {"reports": [{"page_id": p01["id"],
                                 "actual": [{"char": "千", "size": 24, "count": 999}]}]},
                   expect_status=200)
    check("重复上报被标记 duplicate",
          any(x["page_id"] == p01["id"] and x["reason"] == "already_returned" for x in dup["duplicates"]))
    _, recs2 = call("GET", f"/api/batches/{DEMO}/returns")
    check("入账仍为 10 条", len(recs2["items"]) == 10)
    check("千(24) 仍为种子存量 3", loose_map().get(("千", 24)) == 3, str(loose_map().get(("千", 24))))

    print("\n[5] 开排闸门陷阱：C 能发字但打头无解必须被拒且散字照旧")
    call("POST", "/api/admin/reset-demo", {}, expect_status=200)
    call("POST", "/api/loose/adjust", {"items": [{"char": "甲", "size": 16, "delta": 5}]}, expect_status=200)
    trap = {
        "name": "闸门陷阱",
        "pages": [
            {"code": "H", "pair_code": "Q", "usage": [{"char": "甲", "size": 16, "count": 3}]},
            {"code": "Q", "pair_code": "H", "usage": [{"char": "甲", "size": 16, "count": 2}]},
            {"code": "C", "pair_code": "D", "usage": [{"char": "甲", "size": 16, "count": 2}]},
            {"code": "D", "pair_code": "C", "usage": [{"char": "甲", "size": 16, "count": 3}]},
        ],
    }
    st, tb = call("POST", "/api/batches", trap, expect_status=201)
    bid = tb["id"]
    ids = {p["code"]: p["id"] for p in batch(bid)["pages"]}
    call("POST", f"/api/batches/{bid}/dispatch", {"page_id": ids["H"]}, expect_status=200)
    call("POST", f"/api/batches/{bid}/complete",
         {"reports": [{"page_id": ids["H"], "actual": [{"char": "甲", "size": 16, "count": 3}]}]},
         expect_status=200)
    check("H 等 Q 期间甲散字剩 2", loose_map().get(("甲", 16)) == 2)
    st, rejected = call("POST", f"/api/batches/{bid}/dispatch", {"page_id": ids["C"]},
                        expect_status=409)
    check("C 打头被闸门拒绝", rejected["error"]["code"] == "head_cannot_finish",
          rejected["error"]["message"])
    check("拒绝后散字照旧（甲=2）", loose_map().get(("甲", 16)) == 2)
    b2 = batch(bid)
    check("C 仍为待排、H 仍为已印待对样",
          page(b2, "C")["status"] == "pending" and page(b2, "H")["status"] == "printed")
    st, pq = call("POST", f"/api/batches/{bid}/plan", {"first_page_id": ids["Q"]}, expect_status=200)
    check("Q 打头存在可行顺序", pq["feasible"] and pq["order_codes"][0] == "Q")

    call("POST", f"/api/batches/{bid}/dispatch", {"page_id": ids["Q"]}, expect_status=200)
    _, cq = call("POST", f"/api/batches/{bid}/complete",
                 {"reports": [{"page_id": ids["Q"], "actual": [{"char": "甲", "size": 16, "count": 2}]}]},
                 expect_status=200)
    check("Q 完工一轮同拆 H/Q", {f["code"] for f in cq["posted"]} == {"H", "Q"})
    check("同拆后甲回到 5", loose_map().get(("甲", 16)) == 5)
    call("POST", f"/api/batches/{bid}/dispatch", {"page_id": ids["C"]}, expect_status=200)
    call("POST", f"/api/batches/{bid}/complete",
         {"reports": [{"page_id": ids["C"], "actual": [{"char": "甲", "size": 16, "count": 2}]}]},
         expect_status=200)
    call("POST", f"/api/batches/{bid}/dispatch", {"page_id": ids["D"]}, expect_status=200)
    _, cd = call("POST", f"/api/batches/{bid}/complete",
                 {"reports": [{"page_id": ids["D"], "actual": [{"char": "甲", "size": 16, "count": 3}]}]},
                 expect_status=200)
    check("C/D 对样同拆结清", {f["code"] for f in cd["posted"]} == {"C", "D"})
    check("全部页 returned", all(p["status"] == "returned" for p in batch(bid)["pages"]))

    print("\n[6] 实报致余页无解也照收，下次按实数试排")
    call("POST", "/api/admin/reset-demo", {}, expect_status=200)
    call("POST", "/api/loose/adjust", {"items": [{"char": "丙", "size": 16, "delta": 5}]}, expect_status=200)
    short = {
        "name": "损耗批次",
        "pages": [
            {"code": "P1", "usage": [{"char": "丙", "size": 16, "count": 3}]},
            {"code": "A", "pair_code": "B", "usage": [{"char": "丙", "size": 16, "count": 2}]},
            {"code": "B", "pair_code": "A", "usage": [{"char": "丙", "size": 16, "count": 3}]},
        ],
    }
    _, sb = call("POST", "/api/batches", short, expect_status=201)
    sid = sb["id"]
    sids = {p["code"]: p["id"] for p in batch(sid)["pages"]}
    call("POST", f"/api/batches/{sid}/dispatch", {"page_id": sids["P1"]}, expect_status=200)
    st, sc = call("POST", f"/api/batches/{sid}/complete",
                  {"reports": [{"page_id": sids["P1"],
                                 "actual": [{"char": "丙", "size": 16, "count": 1}]}]},
                  expect_status=200)
    check("损耗实报仍被受理（200）", sc is not None and sc["accepted"])
    check("实收后丙散字=3", loose_map().get(("丙", 16)) == 3)
    _, np1 = call("GET", f"/api/batches/{sid}/plan", expect_status=200)
    check("按实数试排判定无解并提示", np1["feasible"] is False and "无解" in np1["message"])
    call("POST", "/api/loose/adjust", {"items": [{"char": "丙", "size": 16, "delta": 2}]}, expect_status=200)
    _, np2 = call("GET", f"/api/batches/{sid}/plan", expect_status=200)
    check("补字后重排可行", np2["feasible"] is True, "顺序：" + " → ".join(np2["order_codes"]))
    call("POST", f"/api/batches/{sid}/dispatch", {"page_id": sids["A"]}, expect_status=200)
    call("POST", f"/api/batches/{sid}/complete",
         {"reports": [{"page_id": sids["A"], "actual": [{"char": "丙", "size": 16, "count": 2}]}]},
         expect_status=200)
    call("POST", f"/api/batches/{sid}/dispatch", {"page_id": sids["B"]}, expect_status=200)
    call("POST", f"/api/batches/{sid}/complete",
         {"reports": [{"page_id": sids["B"], "actual": [{"char": "丙", "size": 16, "count": 3}]}]},
         expect_status=200)
    check("补字后余页全部印完", all(p["status"] == "returned" for p in batch(sid)["pages"]))

    # ------------------------------------------------------------ 同拆报工
    def setup_same_split(stock=6):
        call("POST", "/api/admin/reset-demo", {}, expect_status=200)
        call("POST", "/api/loose/adjust",
             {"items": [{"char": "丁", "size": 16, "delta": stock}]}, expect_status=200)
        payload = {
            "name": "同拆报工",
            "pages": [
                {"code": "S1", "usage": [{"char": "丁", "size": 16, "count": 2}]},
                {"code": "A", "pair_code": "B", "usage": [{"char": "丁", "size": 16, "count": 3}]},
                {"code": "B", "pair_code": "A", "usage": [{"char": "丁", "size": 16, "count": 2}]},
            ],
        }
        _, nb = call("POST", "/api/batches", payload, expect_status=201)
        nid = nb["id"]
        nids = {p["code"]: p["id"] for p in batch(nid)["pages"]}
        return nid, nids

    print("\n[7] 同拆报工：对样两页同一请求一起拆，留版实收以本次上报为准")
    sid, sids = setup_same_split()
    # A 先印完：空实收 -> 按用字表估数 丁×3 登记，留版等 B
    call("POST", f"/api/batches/{sid}/dispatch", {"page_id": sids["A"]}, expect_status=200)
    _, ca = call("POST", f"/api/batches/{sid}/complete",
                 {"reports": [{"page_id": sids["A"], "actual": []}]}, expect_status=200)
    check("A 对样未齐留版（本轮无入账）", ca["posted"] == [])
    check("A 留版估数登记后丁=3", loose_map().get(("丁", 16)) == 3)
    call("POST", f"/api/batches/{sid}/dispatch", {"page_id": sids["B"]}, expect_status=200)
    check("B 发字后丁=1", loose_map().get(("丁", 16)) == 1)
    # 同一请求同拆报工：A 实收 丁×2（损耗 1）、B 实收 丁×2
    st, sc = call("POST", f"/api/batches/{sid}/complete",
                  {"reports": [
                      {"page_id": sids["A"], "actual": [{"char": "丁", "size": 16, "count": 2}]},
                      {"page_id": sids["B"], "actual": [{"char": "丁", "size": 16, "count": 2}]},
                  ]}, expect_status=200)
    check("留版页同拆受理（非重复）",
          any(a["page_id"] == sids["A"] and a.get("same_split") for a in sc["accepted"]))
    check("留版页未被误判重复", not any(d["page_id"] == sids["A"] for d in sc["duplicates"]))
    posted = {f["code"]: f["returns"] for f in sc["posted"]}
    check("两版一起入账", set(posted) == {"A", "B"})
    check("A 按实收 2 入账（不是估数 3）", posted.get("A") == [{"char": "丁", "size": 16, "count": 2}])
    check("B 按实收 2 入账", posted.get("B") == [{"char": "丁", "size": 16, "count": 2}])
    check("同拆后丁=5（1 余 + 2 + 2）", loose_map().get(("丁", 16)) == 5)
    b7 = batch(sid)
    check("页详情显示 A 入账实数 2",
          page(b7, "A")["actual"] == [{"char": "丁", "size": 16, "count": 2}]
          and page(b7, "A")["status"] == "returned")
    _, recs7 = call("GET", f"/api/batches/{sid}/returns")
    rmap7 = {r["code"]: r["returns"] for r in recs7["items"]}
    check("还字记录显示入账实数",
          rmap7.get("A") == [{"char": "丁", "size": 16, "count": 2}]
          and rmap7.get("B") == [{"char": "丁", "size": 16, "count": 2}])
    # 拆版后重报两页都标重复，散字与入账不变
    _, dup7 = call("POST", f"/api/batches/{sid}/complete",
                   {"reports": [
                       {"page_id": sids["A"], "actual": [{"char": "丁", "size": 16, "count": 9}]},
                       {"page_id": sids["B"], "actual": [{"char": "丁", "size": 16, "count": 9}]},
                   ]}, expect_status=200)
    check("同拆后重报标 already_returned",
          {d["reason"] for d in dup7["duplicates"]} == {"already_returned"})
    check("重报后丁仍为 5", loose_map().get(("丁", 16)) == 5)
    _, recs7b = call("GET", f"/api/batches/{sid}/returns")
    check("入账仍 2 条", len(recs7b["items"]) == 2)

    print("\n[8] 同拆请求夹带未开排页：整单退回，原状态/散字/实收保留")
    sid, sids = setup_same_split()
    call("POST", f"/api/batches/{sid}/dispatch", {"page_id": sids["A"]}, expect_status=200)
    call("POST", f"/api/batches/{sid}/complete",
         {"reports": [{"page_id": sids["A"], "actual": [{"char": "丁", "size": 16, "count": 2}]}]},
         expect_status=200)
    call("POST", f"/api/batches/{sid}/dispatch", {"page_id": sids["B"]}, expect_status=200)
    st, rb = call("POST", f"/api/batches/{sid}/complete",
                  {"reports": [
                      {"page_id": sids["A"], "actual": [{"char": "丁", "size": 16, "count": 1}]},
                      {"page_id": sids["B"], "actual": [{"char": "丁", "size": 16, "count": 2}]},
                      {"page_id": sids["S1"], "actual": []},
                  ]}, expect_status=409)
    check("整单退回 409 not_dispatched", rb["error"]["code"] == "not_dispatched")
    b8 = batch(sid)
    check("A 仍 printed 且实收保留 丁×2",
          page(b8, "A")["status"] == "printed"
          and page(b8, "A")["actual"] == [{"char": "丁", "size": 16, "count": 2}])
    check("B 仍 dispatched、S1 仍 pending",
          page(b8, "B")["status"] == "dispatched" and page(b8, "S1")["status"] == "pending")
    check("散字照旧 丁=1", loose_map().get(("丁", 16)) == 1)
    _, recs8 = call("GET", f"/api/batches/{sid}/returns")
    check("退回后无入账记录", recs8["items"] == [])
    _, ok8 = call("POST", f"/api/batches/{sid}/complete",
                  {"reports": [
                      {"page_id": sids["A"], "actual": [{"char": "丁", "size": 16, "count": 1}]},
                      {"page_id": sids["B"], "actual": [{"char": "丁", "size": 16, "count": 2}]},
                  ]}, expect_status=200)
    check("退回后同拆照常入账 丁=4", loose_map().get(("丁", 16)) == 4,
          str(loose_map().get(("丁", 16))))

    print("\n[9] 同拆实收填 0 计零；余页无解这笔实收也照常入账")
    sid, sids = setup_same_split()
    call("POST", f"/api/batches/{sid}/dispatch", {"page_id": sids["A"]}, expect_status=200)
    call("POST", f"/api/batches/{sid}/complete",
         {"reports": [{"page_id": sids["A"], "actual": []}]}, expect_status=200)
    call("POST", f"/api/batches/{sid}/dispatch", {"page_id": sids["B"]}, expect_status=200)
    st, zc = call("POST", f"/api/batches/{sid}/complete",
                  {"reports": [
                      {"page_id": sids["A"], "actual": [{"char": "丁", "size": 16, "count": 0}]},
                      {"page_id": sids["B"], "actual": [{"char": "丁", "size": 16, "count": 0}]},
                  ]}, expect_status=200)
    zposted = {f["code"]: f["returns"] for f in zc["posted"]}
    check("实收 0 计零入账", zposted.get("A") == [{"char": "丁", "size": 16, "count": 0}]
          and zposted.get("B") == [{"char": "丁", "size": 16, "count": 0}])
    check("0 实收不还字 丁=1", loose_map().get(("丁", 16)) == 1)
    check("余页无解这笔实收也照常入账（响应 plan 无解）", zc["plan"]["feasible"] is False)
    b9 = batch(sid)
    check("A/B 已 returned、S1 仍 pending",
          page(b9, "A")["status"] == "returned" and page(b9, "B")["status"] == "returned"
          and page(b9, "S1")["status"] == "pending")
    _, np9 = call("GET", f"/api/batches/{sid}/plan", expect_status=200)
    check("规划按实际散字判无解并提示", np9["feasible"] is False and "无解" in np9["message"])

    print(f"\n== 结果：{PASS} 项通过，{FAIL} 项失败 ==")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
