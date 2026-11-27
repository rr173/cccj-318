#!/usr/bin/env bash
# 启动退款核账后端。可用环境变量覆盖：
#   MALL_REFUND_DB    SQLite 数据库文件路径（默认 app/../mall_refund.db）
#   MALL_ADMIN_KEY    商场管理密钥（默认 mall-admin-key）
set -euo pipefail
cd "$(dirname "$0")"
exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}"
