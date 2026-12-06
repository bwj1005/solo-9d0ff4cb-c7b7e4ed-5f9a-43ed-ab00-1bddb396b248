#!/bin/sh
# 容器入口：先幂等写入演示旧文件（让撞名样包开箱即有完整效果），再启动主进程。
set -e

echo "[entrypoint] 初始化演示目标盘旧文件 ..."
python -m app.cli seed --target "${RESTORE_ROOT:-/app/data/demo_target}" || {
  echo "[entrypoint] 种子写入失败（不阻止启动，可稍后在网页手动写入）" >&2
}

echo "[entrypoint] 启动服务: $*"
exec "$@"
