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

## 2. 商户打款（本地交接指令 + 录入回执，不接银行）

### 门店额度（按店独立，绝不跨店抵扣）

```
应付款 accrued   = 已登记首次收款的订单中「未退款」商品的冻结结算额之和
                 （仅验收未退款的商品仍计入，退款结算后才冲回）
已到账 arrived   = 银行回执为 arrived 的指令金额之和
在途   in_transit= 已送出但尚无回执（pending）的指令金额之和
待送占用 draft_hold = 未送出（draft）打款行金额之和
余额   balance   = accrued - arrived - in_transit - draft_hold
可再安排 available = max(0, balance)      本店欠额 owed = max(0, -balance)
```

- 只有**银行已确认到账**的钱才真正从应付款扣除；已送未回、未送出的行都只是占用额度；
- 可再安排额按店分别计算，不拿别的门店的额度补；
- 退款冲回后余额可能为负，已送银行的指令不可更改，负余额保留为**本店欠额**，
  由后续新订单的应付款自然冲抵。

### 开单 → 撤销 → 送出 → 回执

| 动作 | 规则 |
|---|---|
| 开单 `POST /mall/payouts` | 单号 + 每店一行、金额为正整数分；任一行超出**本店**可再安排额则整单不成立（不落库）；同店不可两行；同一单号同内容重试幂等、不同内容返回 409 |
| 撤销 `POST /mall/payouts/{id}/cancel` | 仅 `draft` 可撤销；撤销释放占用；已送出返回 409；重复撤销幂等 |
| 送银行 `POST /mall/payouts/{id}/send` | 按各行**当时的非零金额**生成固定银行指令（`line_no` 从 1 递增，全零则 400/不能送）；送出后指令金额永不变，重试返回同一批指令；新开单必须重新检查当时额度，不能沿用旧指令 |
| 回执 `POST /mall/payouts/{id}/instructions/{iid}/receipt` | `result` 为 `arrived`/`failed`，金额必须与原指令一致；到账才扣钱，失败只释放在途占用（不抹掉此前发生的退款冲回）；同回执重试幂等，矛盾回执返回 409 |

### 退款冲回对未送出的打款行

退款仍正常生效；若冲回后本店余额不足以覆盖其未送出打款行的占用，
只对**本店 `draft` 行**按**开单先后从新到旧**削减，削到够为止；仍不够则全部减至零。
削减**永不自动恢复**——后续新订单入账只增加可再安排额，不会把已削减行的金额加回去。
已送出的指令行金额与银行行号始终不变。

### 并发

所有写操作（开单/撤销/送出/回执/退款结算）都在单个 `BEGIN IMMEDIATE` 事务内完成，
SQLite 单写者锁把并发请求串行化为某个实际先后顺序；退款削减与退款结算同事务提交，
因此不会出现半张单、一半更新或同一指令重复扣钱。多表读取使用只读快照。

### 查询

- 商场：`GET /mall/payouts`、`GET /mall/payouts/{id}` 返回各店**起初申请**、
  **当前待送/已送金额**、银行指令号与结果；`GET /mall/stores/accounts`、
  `GET /mall/stores/{id}/account` 返回本店应付款、已到账、在途、待送占用、可再安排、欠额。
- 门店：`GET /store/account`、`GET /store/payouts`、`GET /store/payouts/{id}`
  只返回本店那一行与本店额度；不在本单上统一 404，不泄露其他门店金额。

开单可使用任何已有订单与退款记录，无需重新录入。

## 3. 接口一览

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
| 商场 | POST | `/mall/payouts` | 开打款单（每店一行，正整数分） |
| 商场 | GET | `/mall/payouts`、`/mall/payouts/{id}` | 查打款单各行金额与银行结果 |
| 商场 | POST | `/mall/payouts/{id}/cancel` | 撤销未送出的打款单 |
| 商场 | POST | `/mall/payouts/{id}/send` | 送银行（定格非零行金额，生成指定指令） |
| 商场 | POST | `/mall/payouts/{id}/instructions/{iid}/receipt` | 录入到账/失败回执 |
| 商场 | GET | `/mall/stores/accounts`、`/mall/stores/{id}/account` | 各店额度台账 |
| 门店 | GET | `/store/account` | 本店已付/在途/待送/可再安排/欠额 |
| 门店 | GET | `/store/payouts`、`/store/payouts/{id}` | 本店打款行（不含他店） |

鉴权头：商场 `X-Mall-Key`，门店 `X-Store-Key`。

## 4. 快速开始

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

## 5. 运行测试

```bash
.venv/bin/python -m pytest tests/ -v
```

测试覆盖：签单冻结、收款一致性与幂等、金额严格整数（拒绝布尔/浮点）、
门店隔离、重复确认、多轮与一轮退款净额一致性、待补登记与冲抵、
单轮即待补、并发结算不重复使用退件（10 线程 + 同件竞争）；
商户打款另见 `tests/test_payout.py`：应付款只认已收款订单、退款冲回、
仅验收不冲回、可再安排额按店独立、超额度整单不成立、撤销释放占用、
全零不能送、送出后指令金额不可变且退款不改变指令、欠额保留并由后续入账冲抵、
退款从新到旧削减草稿行且不自动恢复、回执到账/失败、失败不抹掉冲回、
开单/送出/回执幂等、矛盾回执与单号内容冲突被拒、门店隔离、
并发开单不超占/并发回执只扣一次/开单撤销无半张单。

## 6. 目录结构

```
app/
  db.py        # 连接、WAL、建表、门店种子
  schemas.py   # 请求/响应模型（StrictInt 金额校验）
  security.py  # 商场/门店鉴权
  services.py  # 签单、收款、验收、退款结算、核账
  payouts.py   # 商户打款：额度台账、开单、削减、送出、回执
  routers/     # mall / store / customer 三组路由
  main.py      # 应用入口与统一业务错误处理
tests/
  test_refund.py
  test_payout.py
  conftest.py  # 固定独立测试库
```
