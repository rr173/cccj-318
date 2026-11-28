"""Pydantic 请求/响应模型。

金额字段统一为「整数分」。使用 StrictInt：
- 拒绝 12.5 这类浮点（货币不能用浮点）；
- 拒绝 True/False（bool 虽是 int 子类，但绝不能当成 1/0 分入账）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, StrictInt, field_validator, model_validator


class ItemIn(BaseModel):
    item_id: str = Field(min_length=1, max_length=64)
    store_id: str = Field(min_length=1, max_length=32)
    name: str = Field(min_length=1, max_length=128)
    price_cents: StrictInt = Field(ge=0)


class OrderCreateIn(BaseModel):
    order_id: str = Field(min_length=1, max_length=64)
    # 满减门槛与满减额，签单冻结；满减额不得高于门槛
    threshold_cents: StrictInt = Field(ge=0)
    discount_cents: StrictInt = Field(ge=0)
    items: list[ItemIn] = Field(min_length=1)

    @model_validator(mode="after")
    def _discount_within_threshold(self) -> "OrderCreateIn":
        if self.discount_cents > self.threshold_cents:
            raise ValueError("满减额不得高于满减门槛")
        return self


class PaymentIn(BaseModel):
    # 首次收款结果由本地人工录入，不接支付系统
    paid_cents: StrictInt = Field(ge=0)


class RefundSettleIn(BaseModel):
    # 一次退款动作可覆盖多店已确认退件
    item_ids: list[str] = Field(min_length=1)


# ---------- 响应模型 ----------


class ItemOut(BaseModel):
    item_id: str
    order_id: str
    store_id: str
    name: str
    price_cents: int
    settlement_cents: int
    status: str


class OrderOut(BaseModel):
    order_id: str
    threshold_cents: int
    discount_cents: int
    original_total: int
    payable_cents: int
    paid_cents: int | None
    items: list[ItemOut]


class ConfirmationOut(BaseModel):
    item_id: str
    store_id: str
    order_id: str
    confirmed_at: str


class StoreChargebackOut(BaseModel):
    store_id: str
    item_count: int
    chargeback_cents: int


class RefundOut(BaseModel):
    refund_id: int
    order_id: str
    item_ids: list[str]
    retained_payable: int
    cumulative_due: int
    customer_refund: int
    receivable_delta: int
    merchant_chargeback: int
    mall_bearing_delta: int
    store_chargebacks: list[StoreChargebackOut]
    created_at: str


class ReconciliationOut(BaseModel):
    order_id: str
    original_total: int
    threshold_cents: int
    discount_cents: int
    signed_payable: int
    paid_cents: int | None
    # 客户侧
    total_customer_refunded: int   # 累计实际退款
    total_customer_receivable: int # 累计待补款（尚未冲平部分）
    # 商户侧：各店冲回
    store_chargebacks: list[StoreChargebackOut]
    # 商场侧
    mall_bearing_signed: int       # 签单时商场承担的满减
    mall_bearing_released: int     # 因退件满减失效已释放的承担额
    mall_bearing_current: int      # 当前仍承担的满减
    # 当前保留商品
    retained_original: int
    retained_payable: int
    refund_count: int
    refunds: list[RefundOut]


class CustomerLedgerOut(BaseModel):
    order_id: str
    paid_cents: int | None
    total_customer_refunded: int
    total_customer_receivable: int


# ---------- 商户打款 ----------


class PayoutLineIn(BaseModel):
    # 每店一行，申请金额必须为正整数分
    store_id: str = Field(min_length=1, max_length=32)
    amount_cents: StrictInt = Field(gt=0)


class PayoutCreateIn(BaseModel):
    # 财务以单号 + 各店金额开单；同店不允许出现两行
    payout_id: str = Field(min_length=1, max_length=64)
    lines: list[PayoutLineIn] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_stores(self) -> "PayoutCreateIn":
        seen = [line.store_id for line in self.lines]
        if len(seen) != len(set(seen)):
            raise ValueError("打款单内同一门店只能有一行")
        return self


class ReceiptIn(BaseModel):
    # result: arrived 全额到账 / failed 失败；金额必须与原指令一致
    result: Literal["arrived", "failed"]
    amount_cents: StrictInt = Field(gt=0)


class PayoutLineOut(BaseModel):
    payout_id: str
    payout_status: str
    store_id: str
    requested_cents: int     # 起初申请
    amount_cents: int        # 当前待送 / 已送金额
    instruction_id: int | None = None
    line_no: int | None = None
    bank_result: str | None = None


class PayoutOut(BaseModel):
    payout_id: str
    status: str
    created_at: str
    sent_at: str | None = None
    cancelled_at: str | None = None
    total_requested_cents: int
    total_amount_cents: int
    lines: list[PayoutLineOut]


class StorePayoutLineOut(BaseModel):
    payout_id: str
    payout_status: str
    store_id: str
    requested_cents: int
    amount_cents: int
    instruction_id: int | None = None
    line_no: int | None = None
    bank_result: str | None = None
    created_at: str
    sent_at: str | None = None


class StoreAccountOut(BaseModel):
    store_id: str
    accrued_cents: int
    arrived_cents: int
    in_transit_cents: int
    draft_hold_cents: int
    available_cents: int
    owed_cents: int


# ============================================================== 到店提货预约


class SkuIn(BaseModel):
    # 商场维护 SKU 名称与统一售价（整数分）
    name: str = Field(min_length=1, max_length=128)
    price_cents: StrictInt = Field(ge=0)


class SkuOut(BaseModel):
    sku_id: str
    name: str
    price_cents: int
    created_at: str
    updated_at: str


class InventoryLineIn(BaseModel):
    # 门店报量：本店该 SKU 的未售实物总数（含已为预约留着的货），全量覆盖
    sku_id: str = Field(min_length=1, max_length=64)
    unsold_count: StrictInt = Field(ge=0)


class InventoryReportIn(BaseModel):
    lines: list[InventoryLineIn] = Field(min_length=1)
    # 可选盘点依据：GET /store/inventory/basis 取得的各 SKU 版本戳。
    # 携带时须覆盖全部所报 SKU；任一所报 SKU 在取依据后发生过报量、
    # 调拨库存变动或预约成交扣减（版本不一致），整次盘点拒绝。
    basis: list["InventoryBasisLineIn"] | None = None

    @model_validator(mode="after")
    def _unique_basis_skus(self) -> "InventoryReportIn":
        if self.basis is not None:
            ids = [b.sku_id for b in self.basis]
            if len(ids) != len(set(ids)):
                raise ValueError("盘点依据内同一 SKU 只能出现一行")
        return self


class InventoryBasisLineIn(BaseModel):
    sku_id: str = Field(min_length=1, max_length=64)
    version: StrictInt = Field(ge=0)


class InventoryBasisLineOut(BaseModel):
    sku_id: str
    unsold_count: int
    version: int


class InventoryBasisOut(BaseModel):
    # 本店各 SKU 的报量依据：取得时刻的版本戳与未售总数
    store_id: str
    captured_at: str
    lines: list[InventoryBasisLineOut]


class InventoryOut(BaseModel):
    store_id: str
    sku_id: str
    unsold_count: int
    version: int
    updated_at: str


class ReservationItemIn(BaseModel):
    # 需要的商品单位：同一 SKU 可出现多行（多件），各行可接受门店可不同
    sku_id: str = Field(min_length=1, max_length=64)
    quantity: StrictInt = Field(ge=1)
    acceptable_stores: list[str] = Field(min_length=1)

    @field_validator("acceptable_stores")
    @classmethod
    def _unique_stores(cls, v: list[str]) -> list[str]:
        if len(v) != len(set(v)):
            raise ValueError("同一件的可接受门店不能重复")
        return v


class ReservationCreateIn(BaseModel):
    reservation_id: str = Field(min_length=1, max_length=64)
    # 必须带时区的绝对失效时间，服务端统一转 UTC 存储
    expires_at: datetime
    threshold_cents: StrictInt = Field(ge=0)
    discount_cents: StrictInt = Field(ge=0)
    items: list[ReservationItemIn] = Field(min_length=1)

    @model_validator(mode="after")
    def _discount_within_threshold(self) -> "ReservationCreateIn":
        if self.discount_cents > self.threshold_cents:
            raise ValueError("满减额不得高于满减门槛")
        return self

    @field_validator("expires_at")
    @classmethod
    def _expires_must_be_aware(cls, v: datetime) -> datetime:
        # 不接受无时区的本地时间，避免不同部署环境解释不一致
        if v.tzinfo is None or v.utcoffset() is None:
            raise ValueError("expires_at 必须带时区（如 2026-12-01T10:00:00+08:00）")
        return v


class FixLineIn(BaseModel):
    # 固定清单的一行；line_no 为取货清单内单位序号（从 1 开始，按 SKU 顺序展开）
    line_no: StrictInt = Field(ge=1)
    store_id: str = Field(min_length=1, max_length=32)


class FixPickListIn(BaseModel):
    # 为空表示由系统按可行性自动固定全部单位；非空则逐件指定
    assignments: list[FixLineIn] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_lines(self) -> "FixPickListIn":
        nos = [a.line_no for a in self.assignments]
        if len(nos) != len(set(nos)):
            raise ValueError("同一单位不能指定两家门店")
        return self


class CompleteReservationIn(BaseModel):
    # 本地收款结果（不接支付系统），必须等于按预约条件冻结的应付
    paid_cents: StrictInt = Field(ge=0)
    # 可选：商场指定成交订单号；不传则默认 RO-<预约号>。
    # 重试时传同一号即幂等返回；与既有订单撞号且非本预约订单则 409。
    order_id: str | None = Field(default=None, min_length=1, max_length=64)


class ReservationItemOut(BaseModel):
    line_no: int
    sku_id: str
    name: str
    price_cents: int
    status: str
    store_id: str | None = None
    ready_at: str | None = None
    acceptable_stores: list[str] = Field(default_factory=list)


class ReservationOut(BaseModel):
    reservation_id: str
    status: str
    expires_at: str
    threshold_cents: int
    discount_cents: int
    original_total: int
    payable_cents: int
    order_id: str | None = None
    created_at: str
    fixed_at: str | None = None
    cancelled_at: str | None = None
    expired_at: str | None = None
    completed_at: str | None = None
    items: list[ReservationItemOut]


class StoreReservationItemOut(BaseModel):
    # 门店视角：只含本店被分到的单位，绝不含他店备货明细或他店可接受范围
    reservation_id: str
    line_no: int
    sku_id: str
    name: str
    price_cents: int
    status: str          # fixed 已分到本店待备妥 / ready 已备妥
    ready_at: str | None = None


# ============================================================== 门店间调拨


class TransferLineIn(BaseModel):
    # 调拨/交接的 SKU 行：件数为正整数
    sku_id: str = Field(min_length=1, max_length=64)
    quantity: StrictInt = Field(ge=1)


class TransferCreateIn(BaseModel):
    # 商场开调拨单：单号 + 发货店 + 收货店 + 各 SKU 正整数件数，整单留货
    transfer_id: str = Field(min_length=1, max_length=64)
    from_store: str = Field(min_length=1, max_length=32)
    to_store: str = Field(min_length=1, max_length=32)
    lines: list[TransferLineIn] = Field(min_length=1)

    @model_validator(mode="after")
    def _valid_transfer(self) -> "TransferCreateIn":
        if self.from_store == self.to_store:
            raise ValueError("发货店与收货店不能是同一门店")
        ids = [line.sku_id for line in self.lines]
        if len(ids) != len(set(ids)):
            raise ValueError("同一 SKU 在一张调拨单内只能出现一行")
        return self


class TransferOpIn(BaseModel):
    # 一次交接操作：单内操作号 + 所处理的 SKU 与件数。
    # 同操作号同内容重试幂等；同操作号不同内容拒绝。
    op_id: str = Field(min_length=1, max_length=64)
    lines: list[TransferLineIn] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_skus(self) -> "TransferOpIn":
        ids = [line.sku_id for line in self.lines]
        if len(ids) != len(set(ids)):
            raise ValueError("同一 SKU 在一次交接操作内只能出现一行")
        return self


class TransferLineOut(BaseModel):
    sku_id: str
    ordered: int        # 开单件数
    pending: int        # 待发（open 状态仍留在发货店的件数）
    in_transit: int     # 在途（已发出但尚未交接的件数）
    received: int       # 收货店已确认收到
    returned: int       # 发货店已确认退回
    lost: int           # 商场已确认损失


class TransferOut(BaseModel):
    # 商场与两家当事门店共用的调拨视图：只含本单件数，
    # 不含任何门店的库存总数或顾客/预约明细
    transfer_id: str
    status: str          # open / shipped / cancelled / settled
    from_store: str
    to_store: str
    created_at: str
    shipped_at: str | None = None
    cancelled_at: str | None = None
    settled_at: str | None = None
    lines: list[TransferLineOut]
