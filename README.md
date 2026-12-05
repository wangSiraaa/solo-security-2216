# 成对公平交换的本地代存柜 (paired fair-exchange vault)

一个可重启的本地「代存处」：接收双方盖章的封包，在**同一个事务**里让双方的领取权
成对生效，并记录谁在何时取得权利、谁真正打开了哪一版。纯 Python + SQLite，无外部
依赖。

## 两条底线如何被强制

1. **先读后交不允许。** 领取凭证只在与「对方那版也已不可撤回入柜」同一事务内生成
   （`_settle`），因此甲方首次能读乙方原件的那一刻，甲方的对应原件也已成对生效；
   只交一边时订单停在 `PENDING`，根本不存在凭证。

2. **代存不能代签。** 代存处只保存**公钥**与**密文**（外加一份用收件人公钥加密的
   包密钥信封）。开封凭据必须由当事人终端用自己的私钥签名（`Terminal.open_claimed`
   → `report_open`）；`Vault` 没有私钥，结构上无法伪造凭据。

3. **保留期保证。** 成对生效时把两版 `retained_until` 统一设为「生效拍 + 保留拍数」，
   领取凭证的 `expiry_tick` 与之一致。约定保留期内复联即可 `claim` 取得密文与信封。

4. **重传不能覆盖已成对生效的交换。** 生效后再 `deposit`/`withdraw` 都被
   `ALREADY_SETTLED` 拒绝。

5. **旧授权不能释放新摘要。** 委托/确认被绑定到精确的
   `(a_ver, b_ver, a_digest, b_digest)`。任何一版被重传或就地篡改摘要，旧授权要么
   在重传时被撤销，要么因摘要不再匹配而无法组成「成对委托」——订单停在 `PENDING`。

## 交割者的自由裁量

`set_policy(order, policy, hold_ticks, expiry_action)` 决定：

| policy | 行为 |
|---|---|
| `NONE` | 只有双方**最终确认**（`CONFIRMATION`）才成对生效 |
| `EARLY_LOCK` | 双方已有有效**委托**（「即使我离线也可先锁两件」）即立即成对生效 |
| `HOLD_FOR_CONFIRMATION` | 预留 `hold_ticks` 窗口，期间不定案，给离线方改稿机会 |

窗口到期时按 `expiry_action` 处理：

* `ABORT`：无交换关闭，双方可取回（未生效的）原件；
* `FALLBACK_LOCK`：若双方委托仍然有效，此刻成对生效。

期间收到的**撤稿**（`revoke_auth` / `withdraw`）、**复联后的最终确认**
（`CONFIRMATION`）、**到期**（`advance`）都在同一个状态机里处理。

## 同样的入柜事实，两种政策重放

`python3 -m fair_exchange.scenarios` 在**同一组入柜事实**上重放：

> tick 0 开单、tick 1 双方各入柜一件、tick 2 双方各自给出有效委托后乙离线、甲在线、
> 保留 30 拍。

**A. 乙回来要改一字**

| | EARLY_LOCK | HOLD_FOR_CONFIRMATION |
|---|---|---|
| 返场时状态 | `EFFECTIVE`（已成对） | `PENDING`（窗口内） |
| 甲能否立即读 | 能 | 否（`WAITED:NO_TOKEN`） |
| 乙改稿 | `REJECTED:ALREADY_SETTLED` | `ALLOWED`（撤稿→重传→双方重新确认） |

**B. 乙仅在保留期末回来**

| | 结果 |
|---|---|
| EARLY_LOCK | 保留期内最后一拍可读；`retained_until+1` 起 `REJECTED` |
| HOLD + ABORT | 窗口到期无确认 → `ABORTED`，`tokens` 为空，`NOTHING_TO_READ` |
| HOLD + FALLBACK_LOCK | 到期时双方委托仍有效 → 迟延成对生效，乙在期末最后一拍仍可读 |

**强制交割**：在线双方都给出最终确认时，`NONE` 与 `HOLD` 都在同一拍成对生效
（`mandatory_both_online_confirm`）。

## 过期凭证不能记「已读」

`report_open` 先校验凭据由当事人签名，再校验令牌未过期（`tick > expiry_tick`
即 `TOKEN_EXPIRED` 并写 `OPEN_REJECTED` 台账），**不会**写入 `opens`。即使摘要是同
版同包的，过期领取凭证也记不了它已读。

## 台账分得清

每条 `ledger` 记录有 `tick / event / party / ver / digest`：

* `PAIR_EFFECTIVE` —— 成对生效（含 `reason`、两版 id/摘要、`retained_until`）
* `RIGHT_EFFECTIVE`（每人一条，同一拍）—— **甲/乙何时取得权利**
* `TOKENS_ISSUED` —— 成对凭证签发
* `CLAIM_RELEASED` —— 哪方用哪张凭证取料
* `OPENED` / `OPEN_REJECTED` —— **谁真正打开了哪版**（或被拒）

`opens` 表只记真正完成的读取。

## 物理柜位：过期 ≠ 清柜

`fair_exchange/warehouse.py` 在逻辑仓之上加了**物理格位**。每个版本可放进一个有
柜号的格子（`WIDE` 宽格可接新件 / `NARROW` 窄格不能），并假设格位编号稳定：

* **权利过期不等于柜已清空。** `EXPIRED` 只表示没人还能 `claim`；原件可能仍在格
  里。只有带**管理员清柜盘点签条**的 `clear()` 才把格子交回池子。
* 清柜分 `PENDING`（待清）→ `CLEARED`（真实清柜，需 `signoff_by` + `signoff_ref`）
  → `handover`（格位移交）三笔记录。
* **演练封包**（`DRILL`）的移存 `relocate` / 退回 `return_packet` 各留操作记录。
* `disposition(order, tick)` 给管理员对账：哪些格 `EMPTY_CLEARED`（真已回空）、
  哪些 `STALE_OCCUPIED`（旧权失效但尚未交接）、`may_say_cabinet_empty` 是否可
  据实说柜里没货。

### 接货岗 `IntakeDesk`

* `book_single` / `deliver_single`：只能预订**确为空且带实地清柜回单**的宽格；交付
  时再校验一次。只改回单（`invalidate_clearance`）会让已约的单件**失去该格**；
  即便恢复回单、再把格子改为 `NARROW`，格子仍空但**成对合同做不成**。
* `request_pair_window` / `try_fulfill_pair`：成对时窗预留，到场时分配两格并各发
  一张**收件号**；宽格不足则 `DEFERRED`（可续办，不静默丢弃）。
* `rebook_pair`：延后预约**只能与本人**重新约（`is_present` 校验）。
* `schedule_shift` / `shift_at`：人员换班排程；`summary` 汇总此刻实收、可成对者、
  被旧案占住者与延后者。
* 同一个 `book_/deliver_` 制度同时服务无竞争的旧案与当天的两位来客。

`protected_until`：某件入柜后到该拍之前谁也无权挪走（`CELL_PROTECTED`）。

### 按柜号/收件号重看

`Session.trace(cell_id=..., receipt_no=...)` 同时给出格位事件、清柜、收件单，并
回链到逻辑案的 `status` 与 `opens`（旧合同与曾经领取过的原件仍查得到）。

```bash
python3 -m fair_exchange.physical       # 物理柜位/清柜/接货全流程重放
```

| 子重放 | 要点 |
|---|---|
| `1_old_expiry_not_clearance` | 过期后旧权利 `REJECTED`，格仍 `STALE_OCCUPIED`，不可说柜空 |
| `2_clearance_stagger` | 第 2 拍只回一格，第 4 拍第二格才回；此后方可说柜空 |
| `3_drill_moves` | 演练封包移存/退回各留记录 |
| `4_first_intake` | 真办成：两格 + 两收件号，第一笔交易落地 |
| `5_receipt_void_and_narrow` | 改回单 → 已约格丢失；恢复 + 改窄 → 空但成对不成 |
| `6_staggered_single` | 当班入柜、第 5 拍前 `CELL_PROTECTED` 不可挪 |
| `7_yi_pair_appointment` | 宽格不足 → `DEFERRED`；仅本人在场可重约 |
| `8_cabinet_after_intake` | 按柜号核完接货；过期未清旧件仍不可开新单 |


## 快速开始

```bash
python3 -m unittest discover -s tests -v      # 45 个测试
python3 -m fair_exchange.scenarios            # 四种政策/复联组合重放
python3 -m fair_exchange.physical             # 物理柜位/清柜/接货全流程重放
```

CLI（每一步可独立进程，天然可重启，状态落在 `--root` 的 `vault.db`）：

```bash
python3 -m fair_exchange.cli --root W init --parties jia,yi
python3 -m fair_exchange.cli --root W order    --order o --a jia --b yi --retention 30 --tick 0
python3 -m fair_exchange.cli --root W deposit  --order o --party jia --text-file jia.txt --tick 1
python3 -m fair_exchange.cli --root W deposit  --order o --party yi  --text-file yi.txt  --tick 1
python3 -m fair_exchange.cli --root W policy   --order o --policy EARLY_LOCK --tick 2
python3 -m fair_exchange.cli --root W delegate --order o --party jia --tick 2
python3 -m fair_exchange.cli --root W delegate --order o --party yi  --tick 2   # 成对生效
python3 -m fair_exchange.cli --root W open     --order o --party jia --tick 3   # 读乙原件
python3 -m fair_exchange.cli --root W status   --order o
python3 -m fair_exchange.cli --root W ledger   --order o
python3 -m fair_exchange.cli --root W opens    --order o
```

物理柜位 / 接货（同样的分步可重启）。先走一笔真实成对交换，再放柜、清柜、对账：

```bash
python3 -m fair_exchange.cli --root W cell-add       --cell A --width WIDE --tick 0
python3 -m fair_exchange.cli --root W cell-add       --cell B --width WIDE --tick 0
python3 -m fair_exchange.cli --root W order          --order o --a jia --b yi --retention 10 --tick 1
python3 -m fair_exchange.cli --root W deposit        --order o --party jia --text-file jia.txt --tick 1
python3 -m fair_exchange.cli --root W deposit        --order o --party yi  --text-file yi.txt  --tick 1
python3 -m fair_exchange.cli --root W policy         --order o --policy EARLY_LOCK --tick 2
python3 -m fair_exchange.cli --root W delegate       --order o --party jia --tick 2
python3 -m fair_exchange.cli --root W delegate       --order o --party yi  --tick 2   # 成对生效
python3 -m fair_exchange.cli --root W place          --cell A --order o --party jia --ver 1 --kind REAL --tick 2
python3 -m fair_exchange.cli --root W place          --cell B --order o --party yi  --ver 2 --kind REAL --tick 2
python3 -m fair_exchange.cli --root W advance        --order o --tick 20             # 过了保留期 -> EXPIRED
python3 -m fair_exchange.cli --root W disposition    --order o --tick 20             # 仍不可说柜空
python3 -m fair_exchange.cli --root W pending-clear  --cell A --tick 30 --order o
python3 -m fair_exchange.cli --root W clear          --cell A --tick 31 --signoff-by admin --signoff-ref INV-A
python3 -m fair_exchange.cli --root W clear          --cell B --tick 31 --signoff-by admin --signoff-ref INV-B
python3 -m fair_exchange.cli --root W reconcile      --order o --tick 31 --signoff-by admin --signoff-ref INV
python3 -m fair_exchange.cli --root W present        --party jia --tick 32
python3 -m fair_exchange.cli --root W present        --party yi  --tick 32
python3 -m fair_exchange.cli --root W pair-window    --order new --parties jia,yi --start 32 --end 50 --tick 32
python3 -m fair_exchange.cli --root W pair-fulfill   --order new --tick 32
python3 -m fair_exchange.cli --root W desk-summary   --tick 32
python3 -m fair_exchange.cli --root W trace          --cell A
python3 -m fair_exchange.cli --root W trace          --receipt-no new-jia-R1
```

其余子命令：`cell-width`、`cell-list`、`cell-void`、`cell-restore`、`relocate`、
`return-packet`、`handover`、`shift`、`absent`、`book-single`、`deliver-single`、
`rebook`、`receipt`。

## 目录

| 文件 | 职责 |
|---|---|
| `fair_exchange/vault.py` | 状态机、成对生效、凭证、开封校验、台账、查单 |
| `fair_exchange/warehouse.py` | 物理格位、待清/真实清柜/格位移交、接货岗、收件号、换班 |
| `fair_exchange/physical.py` | 物理柜位/清柜/接货全流程重放 |
| `fair_exchange/terminal.py` | 各当事人私钥、封装、签名凭据、开封 |
| `fair_exchange/crypto.py` | RSA-1024 / PKCS#1 v1.5（纯 Python，仅用于演示分离） |
| `fair_exchange/seal.py` | 封包对称加密（HMAC-SHA256 流 + 标签） |
| `fair_exchange/session.py` | 绑定 Vault 与文件化 Terminal 的编排层 |
| `fair_exchange/scenarios.py` | 同一入柜事实的四种政策/复联重放 |
| `fair_exchange/cli.py` | 分步 CLI，支持跨进程重启 |

> 密码学说明：环境无可用密码库，`crypto.py` 为纯 Python 的 RSA-1024 + PKCS#1
> v1.5，仅为在本地练习中强制「公钥在代存、私钥在终端」的**键分离结构**；不是生产
> 密码学（无盲化、非常量时间、密钥偏小）。
