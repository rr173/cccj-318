"""SQLite 连接管理与建表。

并发安全要点：
- 每个请求一个连接（check_same_thread=False + 请求级依赖）；
- 打开 WAL，读写不互相阻塞；busy_timeout 让锁等待而不是立即报错；
- 退款结算在单事务内先对 orders 行加 EXCLUSIVE 锁（BEGIN IMMEDIATE），
  配合 refund_items 对 item_id 的 UNIQUE 约束，保证同一退件绝不会
  在两个并发结算里被使用两次。
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator

DEFAULT_DB_PATH = os.environ.get(
    "MALL_REFUND_DB", os.path.join(os.path.dirname(__file__), "..", "mall_refund.db")
)

# 演示用门店与商场密钥。生产环境应通过环境变量/密钥管理注入。
DEFAULT_MALL_KEY = os.environ.get("MALL_ADMIN_KEY", "mall-admin-key")
SEED_STORES = [
    ("S01", "一号门店", "store-S01-key"),
    ("S02", "二号门店", "store-S02-key"),
]

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

-- 门店：各店持有独立 api_key，只能看到/操作本店数据
CREATE TABLE IF NOT EXISTS stores (
    store_id     TEXT PRIMARY KEY,
    store_name   TEXT NOT NULL,
    api_key      TEXT NOT NULL UNIQUE
);

-- 订单：签单时冻结门槛/满减额/原价合计/应付（满减由商场承担，仅一档）
CREATE TABLE IF NOT EXISTS orders (
    order_id            TEXT PRIMARY KEY,
    threshold_cents     INTEGER NOT NULL CHECK (threshold_cents >= 0),
    discount_cents      INTEGER NOT NULL CHECK (discount_cents >= 0
                                                 AND discount_cents <= threshold_cents),
    original_total      INTEGER NOT NULL CHECK (original_total >= 0),
    -- 签单应付（冻结）：原价合计 - 签单时满减
    payable_cents       INTEGER NOT NULL CHECK (payable_cents >= 0),
    paid_cents          INTEGER,          -- 首次本地收款，未收为 NULL
    paid_at             TEXT,
    created_at          TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 订单商品（每件独立编号）。settlement_cents 在签单时冻结为原价，
-- 即商户按原价结算；满减不摊到任何门店，由商场承担。
CREATE TABLE IF NOT EXISTS order_items (
    item_id             TEXT PRIMARY KEY,
    order_id            TEXT NOT NULL REFERENCES orders(order_id),
    store_id            TEXT NOT NULL REFERENCES stores(store_id),
    name                TEXT NOT NULL,
    price_cents         INTEGER NOT NULL CHECK (price_cents >= 0),
    settlement_cents    INTEGER NOT NULL CHECK (settlement_cents = price_cents),
    -- 当前状态：signed 已签单 / confirmed 本店已验收 / refunded 已进入退款结算
    status              TEXT NOT NULL DEFAULT 'signed'
                        CHECK (status IN ('signed', 'confirmed', 'refunded')),
    UNIQUE (order_id, item_id)
);
CREATE INDEX IF NOT EXISTS idx_items_order ON order_items(order_id);
CREATE INDEX IF NOT EXISTS idx_items_store ON order_items(store_id, order_id);

-- 门店验收记录：同店确认同一退件只有一行（重复确认不能重复退）
CREATE TABLE IF NOT EXISTS return_confirmations (
    confirmation_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id             TEXT NOT NULL REFERENCES order_items(item_id),
    store_id            TEXT NOT NULL REFERENCES stores(store_id),
    order_id            TEXT NOT NULL REFERENCES orders(order_id),
    confirmed_at        TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (item_id)
);

-- 退款批次（一次退款动作，可覆盖多店已确认退件）
CREATE TABLE IF NOT EXISTS refunds (
    refund_id           INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id            TEXT NOT NULL REFERENCES orders(order_id),
    -- 本轮重判后保留商品的应付（保留原价合计 - 重判满减）
    retained_payable    INTEGER NOT NULL CHECK (retained_payable >= 0),
    -- 本轮完成后客户累计应退 = 原实付 - 保留应付；
    -- 满减失效导致其为负时，表示客户净欠商场（由待补款体现），故允许负值
    cumulative_due      INTEGER NOT NULL,
    -- 本轮新增的客户实退（先冲待补后的剩余，待补未冲平则为 0）
    customer_refund     INTEGER NOT NULL CHECK (customer_refund >= 0),
    -- 本轮新增/冲减的客户待补（正数表示新增待补，负数表示冲减待补）
    receivable_delta    INTEGER NOT NULL,
    -- 本轮商户冲回（按本店实际进退款的件的原结算额汇总）
    merchant_chargeback INTEGER NOT NULL CHECK (merchant_chargeback >= 0),
    -- 本轮商场承担额的减少量（因满减失效而少承担的部分）
    mall_bearing_delta  INTEGER NOT NULL,
    created_at          TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_refunds_order ON refunds(order_id);

-- 退款-商品明细：UNIQUE(item_id) 是「同一退件不得结算两次」的最终防线，
-- 即使两个并发事务同时选中该件，第二个也会因约束失败而整体回滚。
CREATE TABLE IF NOT EXISTS refund_items (
    refund_id           INTEGER NOT NULL REFERENCES refunds(refund_id),
    item_id             TEXT NOT NULL REFERENCES order_items(item_id),
    order_id            TEXT NOT NULL REFERENCES orders(order_id),
    store_id            TEXT NOT NULL REFERENCES stores(store_id),
    -- 冻结的原结算额（=原价），商户据此冲回
    settlement_cents    INTEGER NOT NULL CHECK (settlement_cents >= 0),
    PRIMARY KEY (refund_id, item_id),
    UNIQUE (item_id)
);

-- ------------------------------------------------------------------ 商户打款
-- 打款单：财务以单号 + 每店一行金额开具。status:
--   draft 已开单未送银行 / sent 已送银行（银行指令冻结） / cancelled 已撤销
-- fingerprint 是开单内容的规范化摘要，用于「同一单号重复提交」幂等判定。
CREATE TABLE IF NOT EXISTS payouts (
    payout_id    TEXT PRIMARY KEY,
    status       TEXT NOT NULL DEFAULT 'draft'
                 CHECK (status IN ('draft', 'sent', 'cancelled')),
    fingerprint  TEXT NOT NULL,
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    sent_at      TEXT,
    cancelled_at TEXT
);

-- 打款行：每单每店至多一行。requested_cents 是起初申请额（只增不减地留档），
-- amount_cents 是当前金额：草稿期为「待送占用」，送出后即为银行指令金额；
-- 退款冲回导致额度不足时只会把草稿行从新到旧削减，永不自动恢复。
CREATE TABLE IF NOT EXISTS payout_lines (
    payout_id       TEXT NOT NULL REFERENCES payouts(payout_id),
    store_id        TEXT NOT NULL REFERENCES stores(store_id),
    requested_cents INTEGER NOT NULL CHECK (requested_cents > 0),
    amount_cents    INTEGER NOT NULL CHECK (amount_cents >= 0),
    PRIMARY KEY (payout_id, store_id)
);
CREATE INDEX IF NOT EXISTS idx_payout_lines_store ON payout_lines(store_id);

-- 银行指令行：送出时按当时非零金额一次性定格，之后即使再退货也不可更改。
-- result: pending 在途 / arrived 已到账 / failed 失败（释放占用）。
CREATE TABLE IF NOT EXISTS bank_instructions (
    instruction_id INTEGER PRIMARY KEY AUTOINCREMENT,
    payout_id      TEXT NOT NULL REFERENCES payouts(payout_id),
    store_id       TEXT NOT NULL REFERENCES stores(store_id),
    line_no        INTEGER NOT NULL CHECK (line_no > 0),
    amount_cents   INTEGER NOT NULL CHECK (amount_cents > 0),
    result         TEXT NOT NULL DEFAULT 'pending'
                   CHECK (result IN ('pending', 'arrived', 'failed')),
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    resolved_at    TEXT,
    UNIQUE (payout_id, store_id),
    UNIQUE (payout_id, line_no)
);
CREATE INDEX IF NOT EXISTS idx_bank_instructions_store
    ON bank_instructions(store_id, result);

-- 银行回执：每条指令行只接受一份回执。重复提交同一结果幂等，
-- 相反结果/不同金额视为矛盾回执而拒绝。
CREATE TABLE IF NOT EXISTS bank_receipts (
    instruction_id INTEGER PRIMARY KEY
                   REFERENCES bank_instructions(instruction_id),
    payout_id      TEXT NOT NULL,
    store_id       TEXT NOT NULL,
    result         TEXT NOT NULL CHECK (result IN ('arrived', 'failed')),
    amount_cents   INTEGER NOT NULL CHECK (amount_cents > 0),
    created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

-- ============================================================== 到店提货预约
-- SKU：商场维护名称与统一售价。预约创建时冻结名称/单价，之后改价改名
-- 不影响已成立的预约。
CREATE TABLE IF NOT EXISTS skus (
    sku_id       TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    price_cents  INTEGER NOT NULL CHECK (price_cents >= 0),
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 门店报量：本店各 SKU 的未售实物「总数」（含已为预约留着的货、
-- 含已留待发的调拨货，不含在途调拨货）。
-- 预约只做可行性匹配，不逐件占用行；能否兑现由全局匹配计算决定。
-- version 单调递增：每次报量、调拨库存变动（发出/收到/退回）、
-- 预约成交扣减都 +1，作为门店盘点「报量依据」的失效戳——
-- 取得依据后发生过任何变动，即使件数变回原值，旧盘点也整次拒绝。
CREATE TABLE IF NOT EXISTS store_inventory (
    store_id      TEXT NOT NULL REFERENCES stores(store_id),
    sku_id        TEXT NOT NULL REFERENCES skus(sku_id),
    unsold_count  INTEGER NOT NULL CHECK (unsold_count >= 0),
    version       INTEGER NOT NULL DEFAULT 0 CHECK (version >= 0),
    updated_at    TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (store_id, sku_id)
);
CREATE INDEX IF NOT EXISTS idx_inventory_sku ON store_inventory(sku_id);

-- 预约主单。status:
--   active    未失效、未撤销、未成交（含已固定/已备妥的进行中预约）
--   cancelled 商场撤销
--   expired   到达失效时间（惰性标记；库存释放以 expires_at 时间谓词为准，
--             不依赖该行被清理）
--   completed 已成交为普通联营订单
-- fingerprint 为创建内容规范化摘要，支撑「同号同内容重试幂等」。
CREATE TABLE IF NOT EXISTS reservations (
    reservation_id        TEXT PRIMARY KEY,
    status                TEXT NOT NULL DEFAULT 'active'
                          CHECK (status IN ('active', 'cancelled', 'expired', 'completed')),
    -- 归一化 UTC 文本 'YYYY-MM-DD HH:MM:SS'，可直接做字典序时间比较
    expires_at            TEXT NOT NULL,
    threshold_cents       INTEGER NOT NULL CHECK (threshold_cents >= 0),
    discount_cents        INTEGER NOT NULL CHECK (discount_cents >= 0
                                                 AND discount_cents <= threshold_cents),
    original_total        INTEGER NOT NULL CHECK (original_total >= 0),
    -- 预约时冻结的应付 = 原价合计 - 按预约条件判断的满减
    payable_cents         INTEGER NOT NULL CHECK (payable_cents >= 0),
    fingerprint           TEXT NOT NULL,
    completed_paid_cents  INTEGER,          -- 成交实收，重试据此识别矛盾金额
    order_id              TEXT,             -- 成交生成的普通联营订单
    created_at            TEXT NOT NULL DEFAULT (datetime('now')),
    fixed_at              TEXT,
    cancelled_at          TEXT,
    expired_at            TEXT,
    completed_at          TEXT
);
CREATE INDEX IF NOT EXISTS idx_reservations_status ON reservations(status, expires_at);

-- 预约商品单位：同一 SKU 要多件即多行，每行一件。
-- status: held 未固定门店 / fixed 已固定门店 / ready 本店已备妥。
-- 固定后 store_id 非空且永不可改；name/price_cents 在预约创建时冻结。
CREATE TABLE IF NOT EXISTS reservation_items (
    reservation_id  TEXT NOT NULL REFERENCES reservations(reservation_id),
    line_no         INTEGER NOT NULL CHECK (line_no >= 1),
    sku_id          TEXT NOT NULL,
    name            TEXT NOT NULL,
    price_cents     INTEGER NOT NULL CHECK (price_cents >= 0),
    status          TEXT NOT NULL DEFAULT 'held'
                    CHECK (status IN ('held', 'fixed', 'ready')),
    store_id        TEXT REFERENCES stores(store_id),
    ready_at        TEXT,
    PRIMARY KEY (reservation_id, line_no)
);
CREATE INDEX IF NOT EXISTS idx_ritems_reservation ON reservation_items(reservation_id);
CREATE INDEX IF NOT EXISTS idx_ritems_store ON reservation_items(store_id);
CREATE INDEX IF NOT EXISTS idx_ritems_sku ON reservation_items(sku_id);

-- 每件单位可接受的取货门店（一件可接受多家）。固定门店只能取自此表。
CREATE TABLE IF NOT EXISTS reservation_item_stores (
    reservation_id  TEXT NOT NULL,
    line_no         INTEGER NOT NULL,
    store_id        TEXT NOT NULL REFERENCES stores(store_id),
    PRIMARY KEY (reservation_id, line_no, store_id),
    FOREIGN KEY (reservation_id, line_no)
        REFERENCES reservation_items(reservation_id, line_no)
);
CREATE INDEX IF NOT EXISTS idx_ristores_store ON reservation_item_stores(store_id);

-- ============================================================== 门店间调拨
-- 调拨单：商场开具，整单留货。调拨不是销售——不产生订单、退款或商户结算。
-- status:
--   open      已开单留货（实物仍计在发货店未售总数里，但不再承诺给预约）
--   shipped   发货店已确认整单发出（货从发货店未售总数扣除，全部在途）
--   cancelled 商场撤销（仅 open 可撤销，留货立即释放）
--   settled   整单各件去向（收到/退回/损失）全部明确，结清
-- fingerprint 为开单内容规范化摘要，支撑「同号同内容重试幂等、异内容 409」。
CREATE TABLE IF NOT EXISTS transfers (
    transfer_id  TEXT PRIMARY KEY,
    from_store   TEXT NOT NULL REFERENCES stores(store_id),
    to_store     TEXT NOT NULL REFERENCES stores(store_id),
    status       TEXT NOT NULL DEFAULT 'open'
                 CHECK (status IN ('open', 'shipped', 'cancelled', 'settled')),
    fingerprint  TEXT NOT NULL,
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    shipped_at   TEXT,
    cancelled_at TEXT,
    settled_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_transfers_from ON transfers(from_store, status);
CREATE INDEX IF NOT EXISTS idx_transfers_to ON transfers(to_store, status);

-- 调拨 SKU 行：quantity 为开单件数；received/returned/lost 为已交接去向累计。
-- 在途件数 = quantity - received - returned - lost（仅 shipped 状态有意义）；
-- 一件只能有一种最终去向由 CHECK (received + returned + lost <= quantity) 兜底。
CREATE TABLE IF NOT EXISTS transfer_lines (
    transfer_id  TEXT NOT NULL REFERENCES transfers(transfer_id),
    sku_id       TEXT NOT NULL REFERENCES skus(sku_id),
    quantity     INTEGER NOT NULL CHECK (quantity > 0),
    received     INTEGER NOT NULL DEFAULT 0 CHECK (received >= 0),
    returned     INTEGER NOT NULL DEFAULT 0 CHECK (returned >= 0),
    lost         INTEGER NOT NULL DEFAULT 0 CHECK (lost >= 0),
    PRIMARY KEY (transfer_id, sku_id),
    CHECK (received + returned + lost <= quantity)
);
CREATE INDEX IF NOT EXISTS idx_transfer_lines_sku ON transfer_lines(sku_id);

-- 调拨交接操作：收货店确认收到 / 发货店确认退回 / 商场确认损失。
-- (transfer_id, op_id) 唯一：同一单内操作号同内容重试幂等，异内容拒绝。
CREATE TABLE IF NOT EXISTS transfer_ops (
    transfer_id  TEXT NOT NULL REFERENCES transfers(transfer_id),
    op_id        TEXT NOT NULL,
    op_type      TEXT NOT NULL CHECK (op_type IN ('receive', 'return', 'loss')),
    actor_store  TEXT,                 -- receive=收货店 / return=发货店 / loss=NULL(商场)
    fingerprint  TEXT NOT NULL,
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (transfer_id, op_id)
);

CREATE TABLE IF NOT EXISTS transfer_op_lines (
    transfer_id  TEXT NOT NULL,
    op_id        TEXT NOT NULL,
    sku_id       TEXT NOT NULL,
    quantity     INTEGER NOT NULL CHECK (quantity > 0),
    PRIMARY KEY (transfer_id, op_id, sku_id),
    FOREIGN KEY (transfer_id, op_id) REFERENCES transfer_ops(transfer_id, op_id)
);
"""


def get_connection(db_path: str | None = None) -> sqlite3.Connection:
    path = db_path or DEFAULT_DB_PATH
    # isolation_level=None：autocommit 模式，事务全部由服务层显式
    # BEGIN/BEGIN IMMEDIATE 控制，避免隐式事务与锁升级带来的不确定性。
    conn = sqlite3.connect(path, timeout=30, check_same_thread=False,
                           isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db(db_path: str | None = None) -> None:
    """建表并写入演示门店（幂等）。"""
    conn = get_connection(db_path)
    try:
        conn.executescript(SCHEMA)
        # 旧库迁移：store_inventory 增加盘点依据版本列
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(store_inventory)")}
        if "version" not in cols:
            conn.execute(
                "ALTER TABLE store_inventory "
                "ADD COLUMN version INTEGER NOT NULL DEFAULT 0"
            )
        for store_id, name, key in SEED_STORES:
            conn.execute(
                "INSERT OR IGNORE INTO stores(store_id, store_name, api_key) "
                "VALUES (?, ?, ?)",
                (store_id, name, key),
            )
        conn.commit()
    finally:
        conn.close()


def get_conn() -> Iterator[sqlite3.Connection]:
    """FastAPI 依赖：请求级连接，结束时关闭。"""
    conn = get_connection()
    try:
        yield conn
    finally:
        conn.close()
