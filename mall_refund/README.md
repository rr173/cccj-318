# 商场联营订单退款核账后端

基于 **Python + FastAPI + SQLite** 实现，所有金额以**整数分**存储与传输。

## 1. 业务规则与核账模型

### 签单冻结
- 订单含多店商品，每件有全局独立编号 `item_id`；
- 冻结每件原价 `price_cents`，并冻结**等于原价的商户结算额** `settlement_cents`
  （满减不摊给任何门店）；
- 订单只使用**一档**满减：冻结门槛 `threshold_cents` 与满减额 `discount_cents`，
  满减额不得高于门槛；原价合计达到门槛时满减生效，**由商场承担**；
- 签单应付 = 原价合计 − 签单满减。

### 首次收款（本地录入，不接支付系统）
- 收款结果由本地人工录入，金额必须与签单应付**完全一致**，否则拒绝；
- 首次收款只能登记一次，重复登记返回 409。

### 门店验收（多店隔离）
- 各店持独立 `X-Store-Key`，只能验收本店退件、读取本店商品明细；
- 本店不能替另一店验收：他店商品对本店统一表现为 404（不泄露存在性）；
- 重复确认不能重复退：`return_confirmations.item_id` 唯一约束 + 状态机
  （`signed → confirmed → refunded` 单向流转）。

### 退款结算
- 一次退款动作可覆盖**多店**已确认的退件；只有经本店确认的单位才能进入结算；
- 每轮结算后，以**保留商品的原价总额**重新判断满减是否仍有效
  （保留额 ≥ 门槛则继续有效，否则满减失效）；
- 客户累计应退 `A = 原实付 − 保留商品应付`。

#### 为什么多次退与一次退的最终净额必然一致
设本轮退件原价合计为 R，轮前/轮后满减为 D0/D1（取值仅为 0 或固定满减额 D）：

```
本轮新增应退 ΔA = R − (D0 − D1)
```

待补余额 B 与累计实退 F 的更新规则保证恒等式 **F − B = A** 始终成立：

1. `ΔA < 0`（满减失效且退件价值小于释放的满减额）：不产生负数退款，
   登记客户待补 `−ΔA`，本轮实退为 0；
2. `ΔA ≥ 0`：应退款先冲待补 `min(ΔA, B)`，冲平后的余额才是本轮实际退款。

因此无论分多少轮、每轮退哪些件，只要最终保留商品相同，累计应退 A 就相同，
净客户差额 F − B 也必然相同；已登记的退款不改写，待补款只登记不收款。

### 商户与商场侧
- 商户侧：按本店**实际进入退款**的商品，逐件冲回其冻结的原结算额，
  各店冲回互不混同；
- 商场侧：满减失效只减少商场承担额（`mall_bearing_delta`），
  释放的承担额不挪到任何门店；
- 核账接口可查客户实际退款、待补款、各店冲回明细与商场承担额（签单/已释放/当前）。

### 并发安全
- 退款结算在单个 `BEGIN IMMEDIATE` 事务内完成，先取订单级写锁；
- `refund_items.item_id` 上有 UNIQUE 约束，是「同一退件不得结算两次」的最终防线，
  并发冲突时第二个事务整体回滚并返回 409；
- SQLite 开启 WAL + `busy_timeout`，配合请求级连接。

## 2. 接口一览

| 角色 | 方法 | 路径 | 说明 |
|---|---|---|---|
| 商场 | POST | `/mall/orders` | 签单（冻结价格、结算额、满减） |
| 商场 | POST | `/mall/orders/{id}/payment` | 录入首次收款（须等于应付） |
| 商场 | POST | `/mall/orders/{id}/refunds` | 退款结算（可一次覆盖多店已确认件） |
| 商场 | GET | `/mall/orders/{id}/reconciliation` | 全量核账表 |
| 商场 | GET | `/mall/orders/{id}/customer-ledger` | 客户台账 |
| 门店 | GET | `/store/items?order_id=` | 查看本店商品明细 |
| 门店 | POST | `/store/items/{item_id}/confirm` | 本店验收退件 |
| 客户 | GET | `/customer/orders/{id}/ledger` | 查实际退款与待补（无门店明细） |

鉴权头：商场 `X-Mall-Key`，门店 `X-Store-Key`。

## 3. 快速开始

```bash
python3 -m venv --without-pip .venv        # 若系统无 ensurepip
python3 get-pip.py                          # 引导 pip（按需）
.venv/bin/pip install -r requirements.txt
./run.sh                                    # 或 .venv/bin/uvicorn app.main:app --reload
```

演示密钥（生产请用环境变量覆盖）：

- 商场：`mall-admin-key`（`MALL_ADMIN_KEY`）
- 门店 S01：`store-S01-key`；门店 S02：`store-S02-key`（见 `app/db.py`）

交互式文档：启动后访问 `http://localhost:8000/docs`。

## 4. 运行测试

```bash
.venv/bin/python -m pytest tests/ -v
```

测试覆盖：签单冻结、收款一致性与幂等、金额严格整数（拒绝布尔/浮点）、
门店隔离、重复确认、多轮与一轮退款净额一致性、待补登记与冲抵、
单轮即待补、并发结算不重复使用退件（10 线程 + 同件竞争）。

## 5. 目录结构

```
app/
  db.py        # 连接、WAL、建表、门店种子
  schemas.py   # 请求/响应模型（StrictInt 金额校验）
  security.py  # 商场/门店鉴权
  services.py  # 签单、收款、验收、退款结算、核账
  routers/     # mall / store / customer 三组路由
  main.py      # 应用入口与统一业务错误处理
tests/
  test_refund.py
```
