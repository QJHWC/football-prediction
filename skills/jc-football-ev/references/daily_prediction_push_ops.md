# 每日预测推送运维

## 安全边界

- 该链路只读取 Polymarket、Binance 快照、模型/比分评估和统一计划 artifact，只产生“预测/观望”卡片。
- 卡片固定写明“非自动下单”。本组脚本和 unit 不包含真钱授权参数，也不调用订单或卖出组件。
- `notification_outbox.sqlite3` 是独立通知账本，不是执行账本；不要与执行代理维护的 ledger 合并或覆盖。
- 密钥只保存在部署机现有 `skills/jc-football-ev/.env`，权限设为 `0600`。不要把密钥写入 unit、路径配置、命令行、日志或工单。

## 配置

在现有 `.env` 中维护以下字段，真实值只在服务器本机编辑：

```dotenv
FEISHU_WEBHOOK=
FEISHU_SECRET=
BAILU_API_KEY=
BAILU_DAILY_MODEL=bailu-turing
```

每日预测和 `summarize_and_push.py` 优先读取 `BAILU_DAILY_MODEL`，兼容回退 `BAILU_MODEL`。其他非每日 LLM 用途仍按原来的 `BAILU_MODEL` 工作。白鹿不可用时卡片自动降级为确定性硬数据，不会虚构摘要。

复制路径配置：

```bash
sudo install -d -m 0750 /etc/jc-football-ev
sudo install -m 0640 deploy/systemd/prediction.env.example /etc/jc-football-ev/prediction.env
sudoedit /etc/jc-football-ev/prediction.env
```

默认 release 路径为 `/opt/jc-football-ev/current`，状态路径为 `/var/lib/jc-football-ev`。原子部署时只更新 `current` 软链接；如上游 artifact 放在其他持久目录，修改 `JC_DATA_DIR` 和 `JC_REPORT_DIR`，不要复制运行数据进 release。

## Timer 设计

- `jc-prediction-daily@.timer`：按 `Asia/Shanghai` 每天 20:30 运行；数据缺失时先尝试一次只读公共数据扫描，仍不足则推“数据不足/观望”。
- `jc-prediction-refresh@.timer`：每 15 分钟检查一次；仅在开赛前 45–90 分钟内且该场相关 artifact 指纹变化时入队。
- `jc-notification-outbox@.timer`：每分钟发送到期事件；HTTP 成功但飞书业务 `code` 非零仍视为失败，指数退避，成功后才 ack。
- `jc-notification-heartbeat@.timer`：每 5 分钟检查 sender 心跳、15 分钟以上积压和 dead 事件；异常以非零退出并写 `CRITICAL` 日志。

producer dedupe 与 outbox 都持久化在 SQLite/WAL 中。它提供稳定事件 ID 和至少一次投递；若飞书已接收而进程在本地 ack 前崩溃，外部 webhook 仍可能出现一次重复，这是 webhook 不提供幂等接口时无法消除的窗口。

## 父代理原子部署步骤

以下步骤留给统一部署阶段执行，本子任务不在远端运行：

1. 将已验证 release 放入带 commit SHA 的只读目录，并原子更新 `/opt/jc-football-ev/current`。
2. 创建持久目录并授权给运行用户：

   ```bash
   sudo install -d -o <运行用户> -g <运行组> -m 0750 \
     /var/lib/jc-football-ev/data \
     /var/lib/jc-football-ev/reports \
     /var/lib/jc-football-ev/ops
   ```

3. 安装静态 unit 并校验：

   ```bash
   sudo install -m 0644 deploy/systemd/*.service deploy/systemd/*.timer /etc/systemd/system/
   sudo systemd-analyze verify /etc/systemd/system/jc-prediction-*.service \
     /etc/systemd/system/jc-prediction-*.timer \
     /etc/systemd/system/jc-notification-*.service \
     /etc/systemd/system/jc-notification-*.timer
   sudo systemctl daemon-reload
   ```

4. 用实际系统用户替换 `<运行用户>`，启用四个 timer：

   ```bash
   sudo systemctl enable --now \
     jc-prediction-daily@<运行用户>.timer \
     jc-prediction-refresh@<运行用户>.timer \
     jc-notification-outbox@<运行用户>.timer \
     jc-notification-heartbeat@<运行用户>.timer
   ```

5. 先执行 dry-run，再手工触发一次 producer 与 sender：

   ```bash
   python3 scripts/daily_prediction_push.py --mode daily --dry-run --no-llm
   sudo systemctl start jc-prediction-daily@<运行用户>.service
   sudo systemctl start jc-notification-outbox@<运行用户>.service
   ```

不要与旧的高频摘要 timer 重复启用，避免同一份信息从两条链路推送。

## 停用与回滚

```bash
sudo systemctl disable --now \
  jc-prediction-daily@<运行用户>.timer \
  jc-prediction-refresh@<运行用户>.timer \
  jc-notification-outbox@<运行用户>.timer \
  jc-notification-heartbeat@<运行用户>.timer
```

停 timer 不会删除 outbox。需要保留未发送事件时，回滚 release 后继续使用同一个 `JC_OUTBOX_DB`；不要直接删除 SQLite、`-wal` 或 `-shm` 文件。

## 日志与故障降级

```bash
journalctl -u 'jc-prediction-*' -u 'jc-notification-*' --since today
systemctl list-timers 'jc-prediction-*' 'jc-notification-*'
python3 scripts/notification_outbox.py heartbeat \
  --db /var/lib/jc-football-ev/ops/notification_outbox.sqlite3
```

- daily artifact 缺失：尝试只读扫描；失败后仍入队“数据不足/观望”卡片。
- 模型、比分或统一计划缺失：不计算虚假概率/edge，主次推荐降级为观望。
- unknown 钱包：只显示为未分类持仓，绝不显示为聪明钱。
- 市场未逐项报价：receipt 显示缺项并固定标记“部分分析，不得称完整分析”。
- 飞书 transport/业务错误：事件保留在 outbox 重试；达到上限进入 dead，sender 和 heartbeat 非零退出，不静默吞错。
- refresher 数据不足、窗口外或 artifact 未变化：只写正常日志，不产生卡片，避免刷屏。
