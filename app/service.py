"""业务服务层：把 SQLite 状态、求解器和“发字 / 报完工”规则串起来。

关键不变量
----------
1. 一次开排（dispatch）必须：本批工位空闲（没有 ``dispatched`` 页）、
   所选页仍待排、且“该页打头”存在印完余页的可行顺序；全部满足才扣散字、
   置 ``dispatched``。任一不满足都抛 :class:`ServiceError`，事务回滚，
   散字照旧、页面状态不变。
2. 完工上报（complete）对同一页只入账一次：已 ``returned`` 的页再次上报只记
   重复流水；已 ``printed``（留版等对样）的页，若对样页不在同一请求完工，
   重报同样只记重复、不覆盖已登记实收。
3. 对样两页都报完工后，两版才在同一轮拆版，按各自登记的实收字数入散字。
   支持“同拆报工”：对样页报完工的**同一请求**里可一并点报留版页实收——
   填了以本次为准（填 0 计零），没填沿用先前登记的数；整单任一上报非法
   则全部回滚，各页状态、散字与已登记实收保持不变。
   实报哪怕导致余页无解也照常提交，规划端下次自然按实数试排。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any, Optional

from app import seed as seed_mod
from app.database import (
    apply_loose_delta,
    get_loose_vec,
    set_loose_seed,
)
from app.schemas import BatchCreate, CompleteRequest, LooseAdjustRequest
from app.solver import (
    Snapshot,
    PageSpec,
    diagnose,
    find_order,
    order_codes,
    trace_order,
)

MAX_PAGES = 14

STATUS_LABELS = {
    "pending": "待排",
    "dispatched": "已发字开排（工位占用）",
    "printed": "已印完，待对样齐后拆版",
    "returned": "已拆版还字入账",
}


class ServiceError(Exception):
    def __init__(self, status_code: int, code: str, message: str, details: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details


# ---------------------------------------------------------------------------
# 序列化
# ---------------------------------------------------------------------------

def vec_items(v: dict[tuple[str, int], int]) -> list[dict]:
    return [
        {"char": c, "size": s, "count": n}
        for (c, s), n in sorted(v.items(), key=lambda kv: (kv[0][1], kv[0][0]))
        if n
    ]


def loose_out(conn: sqlite3.Connection) -> dict:
    items = vec_items(get_loose_vec(conn))
    return {"items": items, "total_kinds": len(items)}


def page_to_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    usage = [
        {"char": u["char"], "size": u["size"], "count": u["count"]}
        for u in conn.execute(
            "SELECT char, size, count FROM usage_items WHERE page_id=? ORDER BY size, char",
            (row["id"],),
        ).fetchall()
    ]
    pair_code = None
    if row["pair_id"]:
        pr = conn.execute("SELECT code FROM pages WHERE id=?", (row["pair_id"],)).fetchone()
        pair_code = pr["code"] if pr else None
    actual = None
    ar = conn.execute(
        "SELECT actual_json FROM page_actuals WHERE page_id=?", (row["id"],)
    ).fetchone()
    if ar is not None:
        actual = json.loads(ar["actual_json"])
    return {
        "id": row["id"],
        "batch_id": row["batch_id"],
        "code": row["code"],
        "title": row["title"],
        "pair_id": row["pair_id"],
        "pair_code": pair_code,
        "position": row["position"],
        "status": row["status"],
        "status_label": STATUS_LABELS.get(row["status"], row["status"]),
        "usage": usage,
        "actual": actual,
        "dispatched_at": row["dispatched_at"],
        "completed_at": row["completed_at"],
        "returned_at": row["returned_at"],
    }


def batch_to_dict(conn: sqlite3.Connection, batch_id: str) -> dict:
    b = conn.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
    if b is None:
        raise ServiceError(404, "batch_not_found", f"批次 {batch_id} 不存在")
    pages = [
        page_to_dict(conn, r)
        for r in conn.execute(
            "SELECT * FROM pages WHERE batch_id=? ORDER BY position, code", (batch_id,)
        ).fetchall()
    ]
    return {
        "id": b["id"],
        "name": b["name"],
        "note": b["note"],
        "created_at": b["created_at"],
        "page_count": len(pages),
        "max_pages": MAX_PAGES,
        "pages": pages,
    }


def list_batches(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        """SELECT b.id, b.name, b.note, b.created_at,
                  (SELECT COUNT(*) FROM pages p WHERE p.batch_id=b.id) AS page_count
           FROM batches b ORDER BY b.created_at DESC, b.id"""
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# 快照
# ---------------------------------------------------------------------------

def build_snapshot(conn: sqlite3.Connection, batch_id: str) -> Snapshot:
    rows = conn.execute(
        "SELECT id, code, title, pair_id, status FROM pages WHERE batch_id=? ORDER BY position, code",
        (batch_id,),
    ).fetchall()
    pages: dict[str, PageSpec] = {}
    remaining: set[str] = set()
    prelocked: dict[str, dict[tuple[str, int], int]] = {}

    for r in rows:
        urows = conn.execute(
            "SELECT char, size, count FROM usage_items WHERE page_id=?", (r["id"],)
        ).fetchall()
        req = {(u["char"], int(u["size"])): int(u["count"]) for u in urows}
        pages[r["id"]] = PageSpec(r["id"], r["code"], r["title"], req, r["pair_id"])

        if r["status"] == "pending":
            remaining.add(r["id"])
        elif r["status"] == "printed":
            ar = conn.execute(
                "SELECT actual_json FROM page_actuals WHERE page_id=?", (r["id"],)
            ).fetchone()
            if ar is not None:
                items = json.loads(ar["actual_json"])
                prelocked[r["id"]] = {
                    (i["char"], int(i["size"])): int(i["count"]) for i in items
                }
            else:
                prelocked[r["id"]] = dict(req)
        elif r["status"] == "dispatched":
            # 已发字在版、尚未报完工：按用字表预估其未来还字。
            prelocked[r["id"]] = dict(req)
        # returned：字已入账，体现在 loose 中。

    return Snapshot(
        loose=get_loose_vec(conn),
        pages=pages,
        remaining=frozenset(remaining),
        prelocked=prelocked,
    )


# ---------------------------------------------------------------------------
# 无解决方案的提示文案
# ---------------------------------------------------------------------------

def no_solution_message(snap: Snapshot, diag: dict, first_page_id: Optional[str]) -> str:
    parts = ["当前散字与在版情况排不出能印完全部余页的顺序（无解），请补入活字、核对实收或等对样齐套后再试。"]
    if diag.get("shortage_keys"):
        sk = "；".join(
            f"{x['char']}({x['size']}号) 全批合计需 {x['total_demand']} 字、工坊存量仅 {x['total_type']} 字"
            for x in diag["shortage_keys"][:5]
        )
        parts.append("总量缺口：" + sk + "。")
    if diag.get("deficits"):
        d = diag["deficits"][0]
        miss = "、".join(
            f"{m['char']}({m['size']}号) 需{m['need']}/现有{m['have']}/缺{m['short']}"
            for m in d["missing"][:4]
        )
        pair = f"，对样页 {d['pair_code']}" if d.get("pair_code") else ""
        title = f"《{d['title']}》" if d.get("title") else ""
        if not diag.get("greedy_codes"):
            parts.append(f"首页候选 {d['code']}{title}{pair} 即无法发齐：{miss}。")
        else:
            parts.append(f"贪心推进到 {d['code']}{title}{pair} 时卡死：{miss}。")
    if first_page_id is not None and first_page_id in snap.pages:
        parts.append(f"指定 {snap.pages[first_page_id].code} 打头不存在可行方案，未发字、散字照旧。")
    return "".join(parts)


def feasible_message(snap: Snapshot, order: tuple[str, ...]) -> str:
    codes = order_codes(snap, order)
    pair_notes = []
    seen_pairs: set[str] = set()
    for pid in order:
        pair = snap.pages[pid].pair_id
        if pair and pair in snap.pages and pair not in seen_pairs:
            seen_pairs.add(pair)
            seen_pairs.add(pid)
            pair_notes.append(f"{snap.pages[pid].code}↔{snap.pages[pair].code} 须两页印完同拆")
    msg = f"可印完 {len(order)} 页余页，建议顺序：{' → '.join(codes)}。"
    if pair_notes:
        msg += " 对样约束已计入：" + "；".join(pair_notes) + "。"
    return msg


def build_plan_dict(conn: sqlite3.Connection, batch_id: str, first_page_id: Optional[str] = None) -> dict:
    # 先确认批次存在（build_snapshot 对空批次也能跑，但 404 要准确）。
    b = conn.execute("SELECT id FROM batches WHERE id=?", (batch_id,)).fetchone()
    if b is None:
        raise ServiceError(404, "batch_not_found", f"批次 {batch_id} 不存在")
    if first_page_id is not None:
        p = conn.execute(
            "SELECT id FROM pages WHERE id=? AND batch_id=?", (first_page_id, batch_id)
        ).fetchone()
        if p is None:
            raise ServiceError(404, "page_not_found", f"页 {first_page_id} 不属于批次 {batch_id}")

    snap = build_snapshot(conn, batch_id)
    order = find_order(snap, first_page_id)
    head = first_page_id if first_page_id in snap.pages else None

    if order is None:
        diag = diagnose(snap, head)
        return {
            "batch_id": batch_id,
            "feasible": False,
            "first_page_id": head,
            "order": [],
            "order_codes": [],
            "steps": [],
            "message": no_solution_message(snap, diag, head),
            "diagnosis": diag,
        }

    traces = trace_order(snap, order)
    steps = []
    for i, t in enumerate(traces, start=1):
        spec = snap.pages[t.page_id]
        steps.append(
            {
                "step": i,
                "page_id": t.page_id,
                "code": spec.code,
                "title": spec.title,
                "issued": vec_items(t.issued),
                "released": vec_items(t.released),
                "released_codes": [snap.pages[pid].code for pid in t.released_forms],
                "pool_after": vec_items(t.pool_after),
            }
        )
    return {
        "batch_id": batch_id,
        "feasible": True,
        "first_page_id": head,
        "order": list(order),
        "order_codes": order_codes(snap, order),
        "steps": steps,
        "message": feasible_message(snap, order),
        "diagnosis": None,
    }


# ---------------------------------------------------------------------------
# 建批 / 种子 / 重置
# ---------------------------------------------------------------------------

def _validate_pair_links(payload: BatchCreate) -> dict[str, str]:
    codes = [p.code for p in payload.pages]
    if len(set(codes)) != len(codes):
        raise ServiceError(400, "duplicate_page_code", "批次内页号 code 必须唯一")
    code_set = set(codes)
    partner: dict[str, str] = {}
    for p in payload.pages:
        if not p.pair_code:
            continue
        if p.pair_code not in code_set:
            raise ServiceError(400, "pair_not_found", f"页 {p.code} 的对样页 {p.pair_code} 不在本批")
        if p.pair_code == p.code:
            raise ServiceError(400, "pair_self", f"页 {p.code} 不能与自身对样")
        # 双向一致性：A 声明 B，B 若声明则必须是 A。
        existing = partner.get(p.code)
        if existing is not None and existing != p.pair_code:
            raise ServiceError(400, "pair_conflict", f"页 {p.code} 存在多个对样页声明")
        partner[p.code] = p.pair_code
        existing_rev = partner.get(p.pair_code)
        if existing_rev is not None and existing_rev != p.code:
            raise ServiceError(
                400, "pair_conflict",
                f"对样关系冲突：{p.pair_code} 已与 {existing_rev} 成对，不能再与 {p.code} 成对",
            )
        partner[p.pair_code] = p.code
    return partner


def _insert_batch(conn: sqlite3.Connection, payload: BatchCreate, batch_id: str) -> None:
    if len(payload.pages) > MAX_PAGES:
        raise ServiceError(400, "too_many_pages", f"每批最多 {MAX_PAGES} 页")
    partner = _validate_pair_links(payload)

    conn.execute(
        "INSERT INTO batches(id,name,note) VALUES(?,?,?)",
        (batch_id, payload.name, payload.note),
    )
    code_to_id: dict[str, str] = {}
    for pos, p in enumerate(payload.pages):
        pid = uuid.uuid4().hex
        code_to_id[p.code] = pid
        conn.execute(
            "INSERT INTO pages(id,batch_id,code,title,position,status) VALUES(?,?,?,?,?, 'pending')",
            (pid, batch_id, p.code, p.title, pos),
        )
        for item in p.usage:
            conn.execute(
                "INSERT INTO usage_items(page_id,char,size,count) VALUES(?,?,?,?)",
                (pid, item.char, item.size, item.count),
            )
    for code, pair_code in partner.items():
        conn.execute(
            "UPDATE pages SET pair_id=? WHERE id=?",
            (code_to_id[pair_code], code_to_id[code]),
        )


def create_batch(conn: sqlite3.Connection, payload: BatchCreate, batch_id: Optional[str] = None) -> dict:
    bid = batch_id or ("b_" + uuid.uuid4().hex[:12])
    conn.execute("BEGIN IMMEDIATE")
    try:
        if conn.execute("SELECT 1 FROM batches WHERE id=?", (bid,)).fetchone():
            raise ServiceError(409, "batch_exists", f"批次 id {bid} 已存在")
        _insert_batch(conn, payload, bid)
        conn.commit()
    except ServiceError:
        conn.rollback()
        raise
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        raise ServiceError(400, "create_failed", f"建批失败：{e}") from e
    return batch_to_dict(conn, bid)


def seed_demo_if_empty(conn: sqlite3.Connection) -> Optional[str]:
    n = conn.execute("SELECT COUNT(*) AS c FROM batches").fetchone()["c"]
    if n:
        return None
    conn.execute("BEGIN")
    try:
        set_loose_seed(conn, seed_mod.DEMO_LOOSE, seed_mod.DEMO_BATCH_ID)
        _insert_batch(conn, seed_mod.demo_batch_payload(), seed_mod.DEMO_BATCH_ID)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return seed_mod.DEMO_BATCH_ID


def reset_demo(conn: sqlite3.Connection) -> dict:
    """清空全部业务数据并重新写入演示种子（演示 / 自测反复使用）。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DELETE FROM completion_reports")
        conn.execute("DELETE FROM loose_ledger")
        conn.execute("DELETE FROM return_records")
        conn.execute("DELETE FROM page_actuals")
        conn.execute("DELETE FROM usage_items")
        conn.execute("DELETE FROM pages")
        conn.execute("DELETE FROM batches")
        conn.execute("DELETE FROM loose_type")
        set_loose_seed(conn, seed_mod.DEMO_LOOSE, seed_mod.DEMO_BATCH_ID)
        _insert_batch(conn, seed_mod.demo_batch_payload(), seed_mod.DEMO_BATCH_ID)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"batch": batch_to_dict(conn, seed_mod.DEMO_BATCH_ID), "loose": loose_out(conn)}


# ---------------------------------------------------------------------------
# 散字调整（补字 / 扣减，演示与排障用）
# ---------------------------------------------------------------------------

def adjust_loose(conn: sqlite3.Connection, req: LooseAdjustRequest) -> dict:
    items = [{"char": i.char, "size": i.size, "delta": i.delta} for i in req.items]
    conn.execute("BEGIN IMMEDIATE")
    try:
        try:
            apply_loose_delta(conn, items, "adjust")
        except ValueError as e:
            raise ServiceError(409, "loose_insufficient", str(e)) from e
        conn.commit()
    except ServiceError:
        conn.rollback()
        raise
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        raise ServiceError(400, "adjust_failed", f"散字调整失败：{e}") from e
    return loose_out(conn)


# ---------------------------------------------------------------------------
# 开排闸门：工位空闲 + 所选页打头可印完余页 -> 发齐用字开排
# ---------------------------------------------------------------------------

def dispatch_page(conn: sqlite3.Connection, batch_id: str, page_id: str) -> dict:
    conn.execute("BEGIN IMMEDIATE")
    try:
        batch = conn.execute("SELECT id,name FROM batches WHERE id=?", (batch_id,)).fetchone()
        if batch is None:
            raise ServiceError(404, "batch_not_found", f"批次 {batch_id} 不存在")
        page = conn.execute(
            "SELECT * FROM pages WHERE id=? AND batch_id=?", (page_id, batch_id)
        ).fetchone()
        if page is None:
            raise ServiceError(404, "page_not_found", f"页 {page_id} 不属于批次 {batch_id}")

        busy = conn.execute(
            "SELECT code FROM pages WHERE batch_id=? AND status='dispatched' ORDER BY position",
            (batch_id,),
        ).fetchall()
        if busy:
            codes = "、".join(r["code"] for r in busy)
            raise ServiceError(
                409, "station_busy",
                f"工位空闲检查未过：页 {codes} 已发字开排且尚未报完工，须先报完工再开下一页。",
            )
        if page["status"] != "pending":
            raise ServiceError(
                409, "page_not_pending",
                f"页 {page['code']} 当前状态为「{STATUS_LABELS[page['status']]}」，不能重复开排。",
            )

        # 闸门检查：用提交前的当前局面求“该页打头”的完整顺序。
        plan = build_plan_dict(conn, batch_id, page_id)
        if not plan["feasible"]:
            raise ServiceError(
                409, "head_cannot_finish",
                f"所选页 {page['code']} 打头也无法印完余页，按规则不发字、散字照旧。",
                details={"plan": plan},
            )

        # 通过：发齐该页用字（按用字表全额从散字扣出，锁入新版）。
        usage = conn.execute(
            "SELECT char,size,count FROM usage_items WHERE page_id=?", (page_id,)
        ).fetchall()
        issue_items = [
            {"char": u["char"], "size": u["size"], "delta": -int(u["count"])} for u in usage
        ]
        try:
            apply_loose_delta(conn, issue_items, "issue", batch_id, page_id)
        except ValueError as e:
            raise ServiceError(409, "insufficient_type", f"发字失败：{e}") from e

        conn.execute(
            "UPDATE pages SET status='dispatched', dispatched_at=datetime('now','localtime') WHERE id=?",
            (page_id,),
        )
        conn.execute(
            "INSERT INTO completion_reports(batch_id,page_id,result,reason,detail) VALUES(?,?, 'dispatch','started',?)",
            (batch_id, page_id, json.dumps({"code": page["code"]}, ensure_ascii=False)),
        )
        conn.commit()
    except ServiceError:
        conn.rollback()
        raise
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        raise ServiceError(500, "dispatch_failed", f"开排失败：{e}") from e

    page_out = page_to_dict(conn, conn.execute("SELECT * FROM pages WHERE id=?", (page_id,)).fetchone())
    issued = [
        {"char": u["char"], "size": u["size"], "count": u["count"]}
        for u in conn.execute(
            "SELECT char,size,count FROM usage_items WHERE page_id=? ORDER BY size,char",
            (page_id,),
        ).fetchall()
    ]
    return {
        "ok": True,
        "message": f"已发齐 {page_out['code']} 本页用字并开排；可行顺序已确认：{' → '.join(plan['order_codes'])}。",
        "page": page_out,
        "issued": issued,
        "plan": plan,
    }


# ---------------------------------------------------------------------------
# 报完工：登记实收、按对样规则拆版入账、同拆报工、重复上报幂等
# ---------------------------------------------------------------------------

def _usage_as_actual(conn: sqlite3.Connection, page_id: str) -> list[dict]:
    """按用字表全额估计的实收（空实报表的兜底）。"""
    return [
        {"char": u["char"], "size": u["size"], "count": u["count"]}
        for u in conn.execute(
            "SELECT char,size,count FROM usage_items WHERE page_id=?", (page_id,)
        ).fetchall()
    ]


def _registered_actual(conn: sqlite3.Connection, page_id: str) -> list[dict]:
    """该页先前登记的实收字数；没有登记（理论不可达）时按用字表全额估计。"""
    ar = conn.execute(
        "SELECT actual_json FROM page_actuals WHERE page_id=?", (page_id,)
    ).fetchone()
    if ar is not None:
        return json.loads(ar["actual_json"])
    return _usage_as_actual(conn, page_id)


def complete_reports(conn: sqlite3.Connection, batch_id: str, req: CompleteRequest) -> dict:
    conn.execute("BEGIN IMMEDIATE")
    accepted: list[dict] = []
    duplicates: list[dict] = []
    try:
        batch = conn.execute("SELECT id FROM batches WHERE id=?", (batch_id,)).fetchone()
        if batch is None:
            raise ServiceError(404, "batch_not_found", f"批次 {batch_id} 不存在")

        # 预扫描：本请求涉及的页及其当前状态（页不存在时 404 先于任何写入抛出，
        # 整单回滚）。借此识别“同拆报工”：留版页（printed）的对样页若在本请求中
        # 新完工（dispatched -> printed），两版本轮一起拆，留版页本次上报不是重复。
        pages_in_req: dict[str, sqlite3.Row] = {}
        for rep in req.reports:
            if rep.page_id in pages_in_req:
                continue
            page = conn.execute(
                "SELECT * FROM pages WHERE id=? AND batch_id=?", (rep.page_id, batch_id)
            ).fetchone()
            if page is None:
                raise ServiceError(404, "page_not_found", f"页 {rep.page_id} 不属于批次 {batch_id}")
            pages_in_req[rep.page_id] = page
        completing_now = {
            pid for pid, p in pages_in_req.items() if p["status"] == "dispatched"
        }

        seen_in_request: set[str] = set()
        for rep in req.reports:
            pid = rep.page_id
            page = pages_in_req[pid]

            if pid in seen_in_request:
                duplicates.append({
                    "page_id": pid, "code": page["code"],
                    "reason": "duplicate_in_same_request",
                    "message": "同一请求内重复出现，只处理第一次。",
                })
                conn.execute(
                    "INSERT INTO completion_reports(batch_id,page_id,result,reason) VALUES(?,?, 'duplicate','duplicate_in_same_request')",
                    (batch_id, pid),
                )
                continue
            seen_in_request.add(pid)

            if page["status"] == "returned":
                duplicates.append({
                    "page_id": pid, "code": page["code"],
                    "reason": "already_returned",
                    "message": "该页已拆版还字并入账，重复报同一页只入账一次。",
                })
                conn.execute(
                    "INSERT INTO completion_reports(batch_id,page_id,result,reason) VALUES(?,?, 'duplicate','already_returned')",
                    (batch_id, pid),
                )
                continue

            if page["status"] == "printed":
                pair_id = page["pair_id"]
                if pair_id and pair_id in completing_now:
                    # 同拆报工：对样页本轮完工，两版一起拆、一起入账。
                    if rep.actual:
                        # 本次点出的留版实收：以本次为准（填 0 计零），覆盖先前估数。
                        actual = [a.model_dump() for a in rep.actual]
                        conn.execute(
                            """UPDATE page_actuals
                               SET actual_json=?, reported_at=datetime('now','localtime'),
                                   report_count=report_count+1
                               WHERE page_id=?""",
                            (json.dumps(actual, ensure_ascii=False), pid),
                        )
                        reason = "same_split_actual"
                        note = "同拆报工：留版实收以本次上报为准（填 0 计零），两版本轮一起入账。"
                    else:
                        # 没填留版实收：沿用先前登记的数。
                        actual = _registered_actual(conn, pid)
                        reason = "same_split_keep_registered"
                        note = "同拆报工：留版实收未填，沿用先前登记的数，两版本轮一起入账。"
                    conn.execute(
                        "INSERT INTO completion_reports(batch_id,page_id,result,reason,detail) VALUES(?,?, 'accepted', ?, ?)",
                        (batch_id, pid, reason, json.dumps({"actual": actual}, ensure_ascii=False)),
                    )
                    accepted.append({
                        "page_id": pid, "code": page["code"], "title": page["title"],
                        "actual": actual, "same_split": True, "message": note,
                    })
                else:
                    duplicates.append({
                        "page_id": pid, "code": page["code"],
                        "reason": "already_reported_waiting_pair",
                        "message": "该页完工实收已登记，正在等对样页印完；重复上报不再覆盖、不再入账。"
                                   "（与对样页同一请求上报即按同拆报工受理）",
                    })
                    conn.execute(
                        "INSERT INTO completion_reports(batch_id,page_id,result,reason) VALUES(?,?, 'duplicate','already_reported_waiting_pair')",
                        (batch_id, pid),
                    )
                continue

            if page["status"] == "pending":
                raise ServiceError(
                    409, "not_dispatched",
                    f"页 {page['code']} 还是待排状态，未发字开排，不能报完工。",
                )

            # status == dispatched：本轮首次报完工，登记实收字数。
            actual = [a.model_dump() for a in rep.actual]
            if not actual:
                # 允许空实报表：按用字表全额预计实收（演示中可直接照抄用字表）。
                actual = _usage_as_actual(conn, pid)
            conn.execute(
                "INSERT INTO page_actuals(page_id, actual_json) VALUES(?,?)",
                (pid, json.dumps(actual, ensure_ascii=False)),
            )
            conn.execute(
                "UPDATE pages SET status='printed', completed_at=datetime('now','localtime') WHERE id=?",
                (pid,),
            )
            conn.execute(
                "INSERT INTO completion_reports(batch_id,page_id,result,reason,detail) VALUES(?,?, 'accepted','completed',?)",
                (batch_id, pid, json.dumps({"actual": actual}, ensure_ascii=False)),
            )
            accepted.append({
                "page_id": pid, "code": page["code"], "title": page["title"],
                "actual": actual,
            })

        # 本轮可拆各版：无对样、或对样页也已报完工（printed/returned）。
        posted: list[dict] = []
        waiting_pair: list[dict] = []
        printed_pages = conn.execute(
            "SELECT * FROM pages WHERE batch_id=? AND status='printed' ORDER BY position, code",
            (batch_id,),
        ).fetchall()
        for p in printed_pages:
            pair_code = None
            pair_status = None
            if p["pair_id"]:
                pair = conn.execute("SELECT code,status FROM pages WHERE id=?", (p["pair_id"],)).fetchone()
                if pair is not None:
                    pair_code, pair_status = pair["code"], pair["status"]
            if p["pair_id"] and pair_status not in ("printed", "returned"):
                waiting_pair.append({
                    "page_id": p["id"], "code": p["code"], "pair_code": pair_code,
                    "reason": "waiting_pair_printed",
                    "message": f"对样页 {pair_code} 尚未印完，本版留版，实收暂存，待两页齐后同拆入账。",
                })
                continue

            if conn.execute("SELECT 1 FROM return_records WHERE page_id=?", (p["id"],)).fetchone():
                continue  # 唯一约束之外的双保险

            # 入账实数：同拆报工可能刚更新过，这里一律重读登记值。
            actual = _registered_actual(conn, p["id"])

            delta_items = [
                {"char": a["char"], "size": int(a["size"]), "delta": int(a["count"])}
                for a in actual
            ]
            apply_loose_delta(conn, delta_items, "return", batch_id, p["id"])
            conn.execute(
                "INSERT INTO return_records(page_id,batch_id,posted_json) VALUES(?,?,?)",
                (p["id"], batch_id, json.dumps(actual, ensure_ascii=False)),
            )
            conn.execute(
                "UPDATE pages SET status='returned', returned_at=datetime('now','localtime') WHERE id=?",
                (p["id"],),
            )
            posted.append({
                "page_id": p["id"], "code": p["code"], "title": p["title"],
                "returns": [
                    {"char": a["char"], "size": int(a["size"]), "count": int(a["count"])}
                    for a in actual
                ],
            })

        conn.commit()
    except ServiceError:
        conn.rollback()
        raise
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        raise ServiceError(500, "complete_failed", f"完工上报失败：{e}") from e

    plan = build_plan_dict(conn, batch_id)
    return {
        "batch_id": batch_id,
        "accepted": accepted,
        "posted": posted,
        "waiting_pair": waiting_pair,
        "duplicates": duplicates,
        "plan": plan,
    }


# ---------------------------------------------------------------------------
# 核对用查询
# ---------------------------------------------------------------------------

def list_ledger(conn: sqlite3.Connection, batch_id: Optional[str] = None, limit: int = 200) -> list[dict]:
    if batch_id:
        rows = conn.execute(
            """SELECT id,batch_id,page_id,change_type,char,size,delta,balance_after,created_at
               FROM loose_ledger WHERE batch_id=? OR batch_id IS NULL
               ORDER BY id DESC LIMIT ?""",
            (batch_id, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            """SELECT id,batch_id,page_id,change_type,char,size,delta,balance_after,created_at
               FROM loose_ledger ORDER BY id DESC LIMIT ?""",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def list_return_records(conn: sqlite3.Connection, batch_id: str) -> list[dict]:
    rows = conn.execute(
        """SELECT r.page_id, p.code, r.posted_json, r.posted_at
           FROM return_records r JOIN pages p ON p.id = r.page_id
           WHERE r.batch_id=? ORDER BY r.posted_at, r.page_id""",
        (batch_id,),
    ).fetchall()
    out = []
    for r in rows:
        out.append({
            "page_id": r["page_id"], "code": r["code"],
            "returns": json.loads(r["posted_json"]), "posted_at": r["posted_at"],
        })
    return out
