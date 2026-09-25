#!/usr/bin/env bash
# 一键配置 jc-football-ev 运行环境（Ubuntu 24.04 / Azure B2als_v2）。
# 用法：在服务器上 cd 到本 skill 目录后执行  bash scripts/setup_server.sh
# 幂等：可重复运行。
set -euo pipefail

SKILL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_USER="${SUDO_USER:-$(whoami)}"

echo "==> skill 目录: $SKILL_DIR"
echo "==> 运行用户: $RUN_USER"

echo "[1/5] 配置 2G swap（幂等）"
if ! sudo swapon --show | grep -q '/swapfile'; then
  sudo fallocate -l 2G /swapfile
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile
  sudo swapon /swapfile
  grep -q '/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
  echo "    swap 已创建"
else
  echo "    swap 已存在，跳过"
fi

echo "[2/5] 安装依赖（python3 / git / tmux）"
sudo apt-get update -y
sudo apt-get install -y python3 git tmux

echo "[3/5] 准备 .env"
if [ ! -f "$SKILL_DIR/.env" ]; then
  cp "$SKILL_DIR/templates/.env.example" "$SKILL_DIR/.env"
  chmod 600 "$SKILL_DIR/.env"
  echo "    已创建 $SKILL_DIR/.env（请编辑填入币安 key 和推送渠道）"
else
  echo "    .env 已存在，跳过"
fi

echo "[4/5] 写入 systemd 服务（真钱闸门默认硬关闭）"
sudo tee /etc/systemd/system/jc-daily-scan.service >/dev/null <<EOF
[Unit]
Description=jc-football-ev daily World Cup whale scan producer
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=$RUN_USER
WorkingDirectory=$SKILL_DIR/scripts
Environment=PYTHONUNBUFFERED=1
ExecStart=/usr/bin/python3 $SKILL_DIR/scripts/daily_world_cup_scan.py --days 2 --limit 20 --with-profiles --write-matches-csv --push

[Install]
WantedBy=multi-user.target
EOF

sudo tee /etc/systemd/system/jc-daily-scan.timer >/dev/null <<EOF
[Unit]
Description=Run jc-football-ev daily scan every 30 minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=30min
Persistent=true
Unit=jc-daily-scan.service

[Install]
WantedBy=timers.target
EOF

sudo tee /etc/systemd/system/jc-binance-monitor.service >/dev/null <<EOF
[Unit]
Description=jc-football-ev Binance market monitor
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$RUN_USER
WorkingDirectory=$SKILL_DIR/scripts
Environment=PYTHONUNBUFFERED=1
ExecStart=/usr/bin/python3 $SKILL_DIR/scripts/monitor_binance_market.py --from-daily-json --interval 30
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

sudo tee /etc/systemd/system/jc-inplay.service >/dev/null <<EOF
[Unit]
Description=jc-football-ev in-play intent monitor (dynamic slugs, monitor_only)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$RUN_USER
WorkingDirectory=$SKILL_DIR/scripts
Environment=PYTHONUNBUFFERED=1
ExecStart=/usr/bin/python3 $SKILL_DIR/scripts/monitor_inplay.py --from-daily-json --watch --interval 12 --mode monitor_only
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

sudo tee /etc/systemd/system/jc-auto-trade-executor.service >/dev/null <<EOF
[Unit]
Description=jc-football-ev auto trade executor (paper by default)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$RUN_USER
WorkingDirectory=$SKILL_DIR/scripts
Environment=PYTHONUNBUFFERED=1
Environment=AUTO_TRADE_ALLOW_REAL=0
Environment=AUTO_TRADE_ALLOW_INPLAY_REAL=0
Environment=AUTO_REVERSE_BUY_ALLOW_REAL=0
Environment=AUTO_SELL_ALLOW_REAL=0
ExecStart=/usr/bin/python3 $SKILL_DIR/scripts/auto_trade_executor.py --watch --interval 20 --mode paper --inplay-mode paper
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

sudo tee /etc/systemd/system/jc-auto-sell-manager.service >/dev/null <<EOF
[Unit]
Description=jc-football-ev auto sell manager (quote-only safety default)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$RUN_USER
WorkingDirectory=$SKILL_DIR/scripts
Environment=PYTHONUNBUFFERED=1
Environment=AUTO_TRADE_ALLOW_REAL=0
Environment=AUTO_TRADE_ALLOW_INPLAY_REAL=0
Environment=AUTO_REVERSE_BUY_ALLOW_REAL=0
Environment=AUTO_SELL_ALLOW_REAL=0
ExecStart=/usr/bin/python3 $SKILL_DIR/scripts/auto_sell_manager.py --watch --interval 25
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
echo "    已写入 jc-daily-scan.timer / jc-binance-monitor.service / jc-inplay.service / jc-auto-trade-executor.service / jc-auto-sell-manager.service"

echo "[5/5] 完成"
cat <<MSG

================ 环境就绪 ================
后续步骤：
1) 编辑密钥与推送：
   nano $SKILL_DIR/.env
2) 测试推送渠道：
   python3 $SKILL_DIR/scripts/notify.py --title 测试 --text hello
3) 启动 daily scan 生产者（生成 daily_*.json 给赛中/盘口监控读取）：
   sudo systemctl enable --now jc-daily-scan.timer
   sudo systemctl start jc-daily-scan.service
   journalctl -u jc-daily-scan -f
4) 配好币安 key 后，启动常驻盘口监控：
   sudo systemctl enable --now jc-binance-monitor
   sudo systemctl status jc-binance-monitor
   journalctl -u jc-binance-monitor -f      # 看实时日志
5) 赛中动态 slug 引擎：
   sudo systemctl enable --now jc-inplay
   journalctl -u jc-inplay -f
6) 自动交易执行器（默认 paper，不真钱）：
   sudo systemctl enable --now jc-auto-trade-executor
   journalctl -u jc-auto-trade-executor -f
7) 自动卖出 unit 仅安装、不启用；先确认 active sell plan 默认路径不存在：
   systemctl is-enabled jc-auto-sell-manager
   systemctl is-active jc-auto-sell-manager
   test ! -e $SKILL_DIR/data/cloud_sell_plans/active_sell_plan.json

真钱恢复不由本安装脚本提供。BUY 与 SELL 都必须经过独立审批，并同时具备：
策略许可、环境闸门、CLI 闸门和可审计的人工授权。不得直接改 unit 后重启。

提醒：保持 monitor_only / paper；未完成安全闭环与审批前不得恢复真钱。
=========================================
MSG
