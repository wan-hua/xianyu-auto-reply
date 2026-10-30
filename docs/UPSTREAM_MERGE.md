# 上游选择性合并记录

日期：2026-10-30  
本地基线：`acbc68d`（2018K/MiniDaily/社交/旧会话保护）  
上游参考：`Lumorian/xianyu-auto-reply` `main@4bff0dd`

## 决策

- 保留本地 2018K/MiniDaily/社交/旧会话/先确认后发卡架构。
- P0 全部适配；P1 按模块适配；P2 暂缓。
- `3bbea03` 明确排除（与本地“确认失败不发卡”语义冲突）。
- `520ca40` 暂不适用（new-api 专属；本地 2018K 已有删卡回滚）。
- **没有执行整体 merge / pull**。

## 已适配

### P0

| 上游块 | 本地落地 |
|---|---|
| `f70e252` 订单归属与原子认领 | 所有付款触发（含系统卡片）都查订单；新增 `Database.mark_sending`，发送前原子认领，重复路径只能有一个成功 |
| `b291e3a` 管理后台加固 | Host 白名单、CSRF 同源校验、安全响应头、口令失败限流、出站接口限流；`ALLOW_REMOTE` 无口令时失败关闭；`XY_ALLOWED_HOSTS` |
| `f148638` 卡片伪造防护 | 卡片形态不再作为免核实依据；统一以订单归属核实结果为准 |
| `0830d24` 凭据/登录态/入参 | AES-256-GCM Cookie 加密落库 + 明文迁移；`cookie.key` 0600；`verify_login` 业务接口自检；Cookie 清洗（去 Cookie: 前缀、拒绝 CR/LF/NUL/非法名） |

### P1

| 上游块 | 本地落地 |
|---|---|
| `e90c2d7` 订单原子/消息重试 | `record_order` 改为 BEGIN IMMEDIATE 原子写；新增 `unmark_messages_seen`、`prune_history`；消息处理异常撤销 seen，最多重试 3 次 |
| `04e5ab1` 备份/迁移 | 新增 `app/backup.py`；`ctl.py backup` / `inspect-backup`；SQLite 在线快照、manifest 校验、密钥可选 |
| `08b67ac` 进程健壮性 | 端口探测支持 IPv6 |
| `4bff0dd` 卖家消息 | 会话历史同步时把 `from_me` 消息记为 outgoing（推送路径的卖家消息尚未补齐） |
| `968a921` 小内存/后台安全 | **部分合并**：进程缓存上限、RSS 监控、请求体上限、低内存自动配置、禁用 OpenAPI 文档、模板缓存、GET 副作用同源校验、回环/代理头收紧、请求字段长度限制 |

## 暂缓 / 未做

- `968a921` 的**媒体库/Pillow/ffmpeg/模板重写**未合并：本地当前没有聊天媒体功能，直接引入会带进未使用的依赖和大面积 UI 冲突。
- `ead5b20` 依赖锁：P2 暂缓。
- `3bbea03`：明确排除。
- `520ca40`：new-api 专属，本地不适用。
- 完整订单历史同步、new-api/recharge/redeem/account、登录态提前预警、媒体库：未迁入。

## 验证

- 本地全量：`361 passed`（ruff clean）。
- 远端全量：`361 passed`（968a 适配后）。
- 远端迁移包实测：`/tmp/xianyu-p1-test.tar.gz`，accounts=1/rules=3/orders=47/messages=321。
- 生产服务：active，health=200，闲鱼 IM 已连接，2018K 两个实例正常。
- 正常停服时心跳协程的 `ConnectionClosed` 已吞掉，避免 shutdown 噪声。
- 数据库备份：`/root/xianyu-db-before-p0-security-20261030-224325.db`
- Cookie 密钥备份：`/root/xianyu-cookie-key-after-p0-20261030-224426.key`（0600，务必单独保管）

## 风险提示

Cookie 密钥丢失会导致所有账号 Cookie 无法解密，只能重新扫码。备份数据库时不要把密钥放在同一个可被他人读取的位置。
