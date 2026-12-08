"""请求 / 响应模型。"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field, field_validator


# ----------------------------- 基础件 -----------------------------

class GlyphCount(BaseModel):
    char: str = Field(..., min_length=1, max_length=16, description="字形（单个汉字/符号）")
    size: int = Field(..., ge=1, le=999, description="字号（正整数，磅/号编码）")
    count: int = Field(..., ge=1, le=100000, description="数量")


class ActualCount(BaseModel):
    char: str = Field(..., min_length=1, max_length=16)
    size: int = Field(..., ge=1, le=999)
    count: int = Field(..., ge=0, le=100000, description="实收字数，允许 0（损耗/缺失）")


class LooseDelta(BaseModel):
    char: str = Field(..., min_length=1, max_length=16)
    size: int = Field(..., ge=1, le=999)
    delta: int = Field(..., ge=-100000, le=100000, description="正数补字，负数扣减")


# ----------------------------- 建批 -----------------------------

class PageIn(BaseModel):
    code: str = Field(..., min_length=1, max_length=20, description="页号，批次内唯一，如 P01")
    title: Optional[str] = Field(None, max_length=80)
    pair_code: Optional[str] = Field(None, max_length=20, description="对样页页号；服务自动双向成对")
    usage: list[GlyphCount] = Field(..., min_length=1, description="该页用字表（按字形+字号计数）")

    @field_validator("usage")
    @classmethod
    def no_duplicate_keys(cls, v: list[GlyphCount]) -> list[GlyphCount]:
        seen: set[tuple[str, int]] = set()
        for item in v:
            k = (item.char, item.size)
            if k in seen:
                raise ValueError(f"用字表中 {item.char}({item.size}号) 重复，请合并计数")
            seen.add(k)
        return v


class BatchCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    note: Optional[str] = Field(None, max_length=300)
    # 硬约束：一批最多 14 页（含对样页，对样页本身也是页）。
    pages: list[PageIn] = Field(..., min_length=1, max_length=14)


# ----------------------------- 排产 / 开排 -----------------------------

class PlanRequest(BaseModel):
    first_page_id: Optional[str] = Field(None, description="指定打头的页 id；不传则求任意可行顺序")


class DispatchRequest(BaseModel):
    page_id: str = Field(..., min_length=1, max_length=64)


class CompletionReport(BaseModel):
    page_id: str = Field(..., min_length=1, max_length=64)
    actual: list[ActualCount] = Field(default_factory=list, description="本轮拆版实收字数")


class CompleteRequest(BaseModel):
    reports: list[CompletionReport] = Field(..., min_length=1)


class LooseAdjustRequest(BaseModel):
    items: list[LooseDelta] = Field(..., min_length=1)


# ----------------------------- 响应 -----------------------------

class GlyphCountOut(BaseModel):
    char: str
    size: int
    count: int


class PageOut(BaseModel):
    id: str
    batch_id: str
    code: str
    title: Optional[str]
    pair_id: Optional[str]
    pair_code: Optional[str]
    position: int
    status: str
    status_label: str
    usage: list[GlyphCountOut]
    actual: Optional[list[GlyphCountOut]] = None
    dispatched_at: Optional[str] = None
    completed_at: Optional[str] = None
    returned_at: Optional[str] = None


class BatchOut(BaseModel):
    id: str
    name: str
    note: Optional[str]
    created_at: Optional[str]
    page_count: int
    max_pages: int = 14
    pages: list[PageOut]


class PlanStepOut(BaseModel):
    step: int
    page_id: str
    code: str
    title: Optional[str]
    issued: list[GlyphCountOut]
    released: list[GlyphCountOut]
    released_codes: list[str]
    pool_after: list[GlyphCountOut]


class DiagnosisOut(BaseModel):
    greedy_codes: list[str]
    stuck_page_ids: list[str]
    deficits: list[dict]
    shortage_keys: list[dict]
    held_forms: list[dict]


class PlanResponse(BaseModel):
    batch_id: str
    feasible: bool
    first_page_id: Optional[str]
    order: list[str]
    order_codes: list[str]
    steps: list[PlanStepOut]
    message: str
    diagnosis: Optional[DiagnosisOut] = None


class PostedFormOut(BaseModel):
    page_id: str
    code: str
    returns: list[GlyphCountOut]


class CompleteResponse(BaseModel):
    batch_id: str
    accepted: list[dict]
    posted: list[PostedFormOut]
    waiting_pair: list[dict]
    duplicates: list[dict]
    plan: PlanResponse


class DispatchResponse(BaseModel):
    ok: bool
    message: str
    page: PageOut
    issued: list[GlyphCountOut]
    plan: PlanResponse


class LooseOut(BaseModel):
    items: list[GlyphCountOut]
    total_kinds: int


class OkMessage(BaseModel):
    ok: bool = True
    message: str
