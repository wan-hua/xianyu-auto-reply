# 闲鱼自动发货 · 端到端工作流

> 依据当前仓库实现整理：`app/runner.py`、`app/engine.py`、`app/client.py`、`app/social.py`、`app/web.py`、`app/db.py`。  
> 配图：![工作流总览](workflow.png)

## 1. 总览图

```mermaid
flowchart TD
    subgraph BOOT["① 启动 / 登录 / 接入"]
        B1["start.sh / systemd"]
        B2["FastAPI 管理后台 + SQLite"]
        B3["扫码登录 / 手工 Cookie（清洗）"]
        B4["Cookie 加密落库 / 明文迁移"]
        B5["WorkerManager 同步启用账号"]
        B6["AccountWorker：心跳 → /reg → ackDiff"]
        B7["登录态自检 verify_login"]
        B1 --> B2 --> B3 --> B4 --> B5 --> B6 --> B7
    end

    subgraph ING["② 消息入口"]
        I0["旧会话保护：最后消息 > 1 天忽略"]
        I1["WebSocket 推送"]
        I2["会话列表轮询 + 历史补拉"]
        I3["messageId / seen_messages 去重"]
        I4["解析买家 / 商品 / 订单号，补买家名"]
        I5["from_me → outgoing 流水，不回复不发货"]
        I6["写 messages 流水（chat / trade）"]
        I7["处理异常：撤销 seen，最多重试 3 次"]
        I1 --> I0
        I2 --> I0
        I0 --> I3
        I3 --> I4
        I4 --> I5
        I4 --> I6
        I6 --> I7
    end

    subgraph ROUTE["③ 分流与鉴权"]
        R1{"系统交易消息？"}
        R2["关闭自动回复"]
        R3["社交事件：领花 / 提醒 / 求花 / 好评"]
        R4["自动回复：商品 / 关键词规则"]
        R5{"付款触发？"}
        R6["查闲鱼订单：待发货 + buyerId 归属 + 商品/金额"]
        R7["blocked / skip"]
        I6 --> R1
        R1 -- 是 --> R2 --> R3
        R1 -- 否 --> R4
        I6 --> R5
        R5 -- 是 --> R6
        R5 -- 否 --> X1["结束"]
        R6 -- 不通过 --> R7
    end

    subgraph SHIP["④ 发货执行"]
        D0["数据库原子认领 mark_sending"]
        D1{"规则模式"}
        D2["2018K：查金额 → 算天数 → 建卡"]
        D3["MiniDaily：生成一次性邀请链接"]
        D4["本地卡池：锁定卡密"]
        D5["固定文案：变量渲染"]
        D6{"auto_confirm？"}
        D7["确认发货"]
        D8["发送卡密 / 文案"]
        D9["delivered + 写 outgoing 流水"]
        D10["confirm_failed：确认被明确拒绝，不发送"]
        D11["send_failed：未确认时明确发送失败且回滚成功"]
        D12["upstream_failed / invite_failed"]
        D13["confirm_unknown：确认未成功且结果不明"]
        D14["send_unknown：发送取消或结果未知"]
        D15["resource_cleanup_failed：本地资源回滚失败"]
        D16["confirmed_send_failed：确认成功后消息明确未发送"]
        D17["upstream_unknown：建卡结果不明，人工核对"]
        R6 -- 通过 --> D1
        D1 --> D2
        D1 --> D3
        D1 --> D4
        D1 --> D5
        D2 -- "超时 / 坏响应 / 结果不明" --> D17
        D2 --> D0
        D3 --> D0
        D4 --> D0
        D5 --> D0
        D0 -- 认领失败 --> R7
        D0 -- 认领成功 --> D6
        D6 -- 是 --> D7
        D7 -- "SUCCESS / ORDER_ALREADY_DELIVERY" --> D8
        D7 -- "明确拒绝，回滚成功" --> D10
        D7 -- "明确拒绝，回滚失败" --> D15
        D7 -- "中断 / 结果不明（尚未确认成功）" --> D13
        D6 -- 否 --> D8
        D8 -- 成功 --> D9
        D8 -- "明确失败（未确认，回滚成功）" --> D11
        D8 -- "明确失败（未确认，回滚失败）" --> D15
        D8 -- "明确失败（确认已成功）" --> D16
        D8 -- "取消 / 结果未知" --> D14
        D2 -- 建卡失败 --> D12
        D3 -- 生成失败 --> D12
    end

    subgraph POLL["⑤ 订单兜底"]
        P1["订单轮询（默认 30s）"]
        P2["收到推送 → 提前唤醒轮询"]
        P3["待发货订单列表"]
        P4["mark_sending 原子认领 / 已发与未知状态去重"]
        P2 --> P1 --> P3 --> P4 --> D1
    end

    B6 --> I1
    B6 --> I2
    B6 --> P1
    R3 --> S1["order_actions 去重"]
    S1 --> S2["自动领取小红花"]
    S1 --> S3["求花 / 提醒收货 / 好评"]
    D9 --> DB["SQLite：accounts / rules / cards / orders / messages / order_actions"]
    D10 --> DB
    D11 --> DB
    D12 --> DB
    D13 --> DB
    D14 --> DB
    D15 --> DB
    D16 --> DB
    R4 --> DB
    ADMIN["管理后台：Host / CSRF / token / 限流"] --> DB
    BACKUP["ctl.py backup / inspect-backup"] --> DB
```

## 2. 发货关键时序

```mermaid
sequenceDiagram
    autonumber
    actor Buyer
    participant XY as 闲鱼
    participant W as AccountWorker
    participant DB as SQLite
    participant UP as 2018K / MiniDaily

    Buyer->>XY: 拍下并付款
    XY-->>W: 系统付款卡片 / 未读推送
    W->>DB: messageId / seen_messages 去重 + 旧会话保护
    W->>XY: 查订单：待发货 + buyerId 归属 + 商品/金额
    W->>DB: 读规则 / 金额 / 卡池
    W->>UP: 建 2018K 卡密或生成 MiniDaily 邀请
    W->>DB: mark_sending 原子认领
    alt 认领失败
        W->>UP: 回滚刚创建的资源
        W->>DB: 记 skipped / 不发送
    else 认领成功
        alt 已开启自动确认
            W->>XY: 确认发货（confirm_shipping）
            alt SUCCESS / ORDER_ALREADY_DELIVERY
                W->>XY: 发送卡密 / 文案
                alt 消息明确发送成功
                    W->>DB: 记 delivered + outgoing 流水
                else 消息明确未发送
                    W->>DB: 记 confirmed_send_failed，保留资源并禁止自动重放
                else 发送取消 / 结果未知
                    W->>DB: 记 send_unknown，保留资源并禁止自动重放
                end
            else 确认被明确拒绝
                W->>UP: 回滚已创建资源
                W->>DB: 记 confirm_failed；回滚失败则 resource_cleanup_failed
            else 确认请求中断 / 结果不明（尚未确认成功）
                W->>DB: 记 confirm_unknown，保留资源并禁止自动重放
            end
        else 未启用自动确认
            W->>XY: 发送卡密 / 文案
            alt 消息明确发送成功
                W->>DB: 记 delivered + outgoing 流水
            else 消息明确未发送
                W->>UP: 回滚已创建资源
                W->>DB: 记 send_failed；回滚失败则 resource_cleanup_failed
            else 发送取消 / 结果未知
                W->>DB: 记 send_unknown，保留资源并禁止自动重放
            end
        end
    end
```

## 3. 各环节说明

| 环节 | 入口 / 实现 | 关键动作 |
| --- | --- | --- |
| 启动 | `start.sh`、`main.py`、`app/web.py` | 单实例检查、FastAPI、SQLite、Cookie 加密/明文迁移、加载面板配置 |
| 账号接入 | `app/runner.py` 的 `AccountWorker._once()` | 扫码 Cookie（清洗）、WebSocket、心跳、`/reg`、ackDiff、`verify_login` |
| 管理安全 | `app/web.py` | 管理 token、Host 白名单、CSRF 同源校验、口令失败限流、安全响应头 |
| 规则配置 | `app/engine.py`、后台规则页 | 商品匹配、实例绑定、固定天数 / SKU / 按金额、四种发货模式 |
| 消息接入 | `_process_incoming()` | 推送 + 轮询双通道、`messageId` 去重、旧会话保护、买家名回填、失败撤销 seen 重试 |
| 卖家消息 | `_sync_conversation()` | 历史同步中的 `from_me` 消息只记 outgoing，不回复、不发货 |
| 自动回复 | `app/autoreply.py`、`_maybe_auto_reply()` | 商品 / 关键词匹配；系统交易消息强制跳过；冷却与会话去重 |
| 发货决策 | `DeliveryEngine.decide()` / `decide_order()` | **所有付款触发都核实订单**；系统卡片不绕过；已发货 / 处理中 / 未知结果去重、规则匹配、卡密出库 |
| 发货执行 | `_deliver_once_inner()` | 建卡 / 邀请 / 卡池 / 文案；`mark_sending` 原子认领；启用自动确认时先确认成功再发送 |
| 异常回滚 | 同上 | 明确确认拒绝记 `confirm_failed`；成功确认后的明确发送失败记 `confirmed_send_failed`；未启用确认时的明确发送失败记 `send_failed`；发送取消/结果未知（确认成功或未启用确认时）记 `send_unknown`；确认成功前中断/结果不明记 `confirm_unknown`；资源回滚失败记 `resource_cleanup_failed`；2018K 建卡结果不明记 `upstream_unknown` 并禁止重试；`upstream_failed` / `invite_failed` 明确失败终态 |
| 订单兜底 | `_order_poll_loop()` | 默认 30 秒拉待发货；推送唤醒；多单并发；原子认领 + 已发/未知状态去重 |
| 社交自动化 | `app/social.py`、`_handle_social_event()` | 送花自动领取；发货提醒/求花；确认收货求花/好评；按订单去重 |
| 面板与数据 | `app/web.py`、`app/db.py` | 规则、订单、消息、账号、2018K 配置、健康检查 |
| 备份 | `ctl.py backup` / `inspect-backup` | SQLite 在线快照、manifest 校验、可选打包 Cookie 密钥 |

## 4. 订单状态

| 状态 | 含义 |
| --- | --- |
| `sending` | 已原子认领，正在确认/发送 |
| `delivered` | 卡密/文案已成功发送 |
| `confirm_failed` | 确认发货被明确拒绝，**未发送卡密**；尝试回滚已创建资源 |
| `confirmed_send_failed` | 确认已知成功后，消息明确未发送；保留资源并禁止自动重放，需人工补发/核对 |
| `resource_cleanup_failed` | 本地卡密/账号链接回滚失败；禁止自动重放，需人工清理 |
| `send_failed` | 未启用确认且消息明确未发送；尝试回滚资源 |
| `send_unknown` | 未启用确认或确认已知成功后，发送被取消或写入结果未知；保留资源并禁止自动重试，需人工核对 |
| `confirm_unknown` | 确认成功前请求被中断或确认结果不明；保留资源并禁止自动重放，需人工核对订单状态 |
| `upstream_unknown` | 2018K 建卡请求超时、响应无效或结果不明；禁止自动重试，需核对 2018K 后台 |
| `upstream_failed` | 2018K 建卡明确失败或金额/实例校验失败 |
| `invite_failed` | MiniDaily 邀请生成失败 |
| `blocked` | 付款触发但订单核实未通过 |

## 5. 需要知道的边界

- 系统交易消息（收货、评价、付款卡片等）**不会触发自动回复**。
- **卡片形态不等于订单归属可信**：所有付款触发都必须查订单，确认「待发货 + buyerId 是当前买家」。
- 订单轮询和 WebSocket 共用 `mark_sending` 与已发/未知结果状态，加上 `messageId` 去重，避免重复发货或重复处理。
- **旧会话保护**：会话最后一条消息距当前超过 `XY_MESSAGE_STALE_SECONDS`（默认 1 天）时，整段历史都不处理；即使后来会话重新活跃，也只处理新消息。
- 社交自动化只由交易消息事件触发，不做订单轮询；提醒收货按自然日去重。
- 2018K 健康检查只在启动、保存配置或手动点击时执行，不做定时轮询；建卡失败只记订单级原因，不再翻转全局连接状态。
- 管理后台通过域名访问时必须配置 `XY_ALLOWED_HOSTS`；Cookie 密钥必须与数据库分开备份，丢失后只能重新扫码。
- 请求体默认上限 32 MB；进程内正则/Token/未知消息形态缓存有上限，RSS 超阈值会写告警日志。
