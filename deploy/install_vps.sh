#!/usr/bin/env bash
set -euo pipefail

# Ubuntu / Debian bare-metal installer for RackNerd VPS (saves disk compared to Docker)
APP_DIR="${APP_DIR:-/opt/racknerd-media-worker}"
DATA_DIR="${DATA_DIR:-/var/lib/media-worker}"

echo "==> [1/5] 安装系统依赖 (python3, venv, aria2, rclone, curl)..."
apt-get update
apt-get install -y python3 python3-venv python3-pip aria2 curl unzip git

if ! command -v rclone >/dev/null 2>&1; then
  echo "==> 安装最新版 rclone..."
  curl -fsSL https://rclone.org/install.sh | bash
fi

echo "==> [2/5] 准备工作目录..."
mkdir -p "${DATA_DIR}/downloads" "${APP_DIR}/config"
cd "${APP_DIR}"

echo "==> [3/5] 创建 Python 虚拟环境并安装依赖..."
python3 -m venv .venv
./.venv/bin/pip install --upgrade pip
./.venv/bin/pip install .

if [ ! -f "${APP_DIR}/.env" ]; then
  echo "==> [4/5] 生成默认 .env 与 aria2.conf（随机密钥）..."
  RPC_SECRET="$(openssl rand -hex 16)"
  SESSION_SECRET="$(openssl rand -hex 32)"
  cp .env.example .env
  sed -i "s|^SESSION_SECRET=.*|SESSION_SECRET=${SESSION_SECRET}|" .env
  sed -i "s|^ARIA2_RPC_SECRET=.*|ARIA2_RPC_SECRET=${RPC_SECRET}|" .env
  sed -i "s|^DATABASE_PATH=.*|DATABASE_PATH=${DATA_DIR}/worker.db|" .env
  sed -i "s|^DOWNLOAD_DIR=.*|DOWNLOAD_DIR=${DATA_DIR}/downloads|" .env
  sed -i "s|__ARIA2_RPC_SECRET__|${RPC_SECRET}|" config/aria2.conf.template > /dev/null 2>&1 || true
  sed "s|__ARIA2_RPC_SECRET__|${RPC_SECRET}|g; s|^dir=.*|dir=${DATA_DIR}/downloads|g" config/aria2.conf.template > config/aria2.conf
  echo "!!! 请务必编辑 ${APP_DIR}/.env 修改 ADMIN_PASSWORD !!!"
fi

echo "==> [5/5] 安装并启动 systemd 服务..."
cp deploy/aria2.service /etc/systemd/system/aria2.service
cp deploy/media-worker.service /etc/systemd/system/media-worker.service
systemctl daemon-reload
systemctl enable --now aria2.service
systemctl enable --now media-worker.service

echo ""
echo "✅ 安装完成！后续步骤："
echo "1. 编辑 ${APP_DIR}/.env，修改 ADMIN_PASSWORD 与 RCLONE_REMOTE（默认 onedrive）"
echo "2. 配置 OneDrive 授权：运行 'rclone config'，新建名为 onedrive 的 remote"
echo "3. 重启服务：systemctl restart media-worker"
echo "4. 配置 Nginx 或 Caddy 将 HTTPS 反向代理到 http://127.0.0.1:8080"
