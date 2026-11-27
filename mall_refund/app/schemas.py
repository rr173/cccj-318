"""Pydantic 请求/响应模型。

金额字段统一为「整数分」。使用 StrictInt：
- 拒绝 12.5 这类浮点（货币不能用浮点）；
- 拒绝 True/False（bool 虽是 int 子类，但绝不能当成 1/0 分入账）。
"""

from __future__ import annotations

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
