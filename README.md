# RackNerd Media Worker

一款面向低磁盘空间 VPS（如仅剩 **20.94 GB** 可用空间的 RackNerd VPS）设计的轻量级 Web 控制与自动化下载/转存系统。

- **网页端**：仅负责发送任务（指定女优 → 预览确认作品与 `offkab` 种子 → 勾选入队）与通过 SSE 实时查看进度、磁盘余量和月度带宽消耗。
- **服务端**：通过 `aria2` 拉取视频并保存 `netflav.com` 封面与预览图，下载完成后立即使用 `rclone move` 校验上传至 **OneDrive**，上传确认成功后自动删除 VPS 本地文件，循环释放空间充分利用闲置带宽。

---

## 核心特性

1. **20.94 GB 磁盘预算守卫 (`DiskGuard`)**
   - 默认保留 `3.5 GB` 系统安全余量（可网页实时调整），单任务最大体积受 `min(剩余空间 - 安全余量, MAX_TORRENT_SIZE_GB)` 保护。
   - 超大种子（如 18GB+）在预览页标红警示并自动跳过（`SKIPPED_TOO_LARGE`），避免爆盘。
   - 空间感知流水线：仅当剩余磁盘足够放下新种子且保留安全余量时才会启动下一个下载；否则自动进入 `WAITING_DISK`，等前一个任务通过 `rclone move` 释放本地空间后无缝衔接。
2. **Netflav 作品预览 + 双模式兼容**
   - 优先直连抓取 `netflav.com` 页面并提取作品番号、标题、封面及多张预览图。
   - 若 RackNerd 机房 IP 遇到 Cloudflare 访问校验，页面自动提示并打开 **手动导入兜底抽屉**，支持粘贴浏览器保存的 HTML / `__NEXT_DATA__` JSON 或纯番号列表，不中断后续流程。
3. **Sukebei `offkab` 精准匹配**
   - 调用 `sukebei.nyaa.si` 官方 RSS（`?page=rss&u=offkab&q=<番号>`），边界正则防止 `SSIS-001` 误匹配 `SSIS-0010`。
   - 支持预览页自由切换同番号不同版本种子，或点击“搜全站”临时放开上传者限制。
4. **零做种 + 安全校验清理 + 断点续传**
   - `aria2` 配置 `seed-time=0`、`seed-ratio=0.0`，下完立刻释放句柄。
   - `rclone move` 只有在 OneDrive 哈希校验通过且返回退出码 `0` 后才删除本地文件；若上传失败（如令牌过期），本地文件会保留，网页可直接点击 **续传 OneDrive** 无需重新下载。
   - 死种停滞自动超时中止并清理临时文件，防止整夜卡死。

---

## OneDrive 目录结构

每个作品完成后会在 OneDrive 中整理为：

```text
<RCLONE_REMOTE>:<RCLONE_BASE_PATH>/<女优名>/<番号>/
├── cover.jpg
├── previews/
│   ├── 01.jpg
│   ├── 02.jpg
│   └── ...
├── metadata.json
└── <视频文件>.mp4
```

---

## 快速本地开发与测试

```bash
python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
# Linux / macOS:
source .venv/bin/activate

pip install -e ".[dev]"
cp .env.example .env

# 运行全部自动化测试
pytest -v

# 启动本地开发服务
uvicorn app.main:app --reload --port 8080
```

---

## RackNerd VPS 部署指南

> [!TIP]
> 鉴于服务器剩余空间仅 20.94 GB，**优先推荐方案 A（裸机 systemd 部署）**，无需 Docker 镜像层占用空间，整套服务内存占用仅约 60–100 MB。

### 方案 A：Ubuntu / Debian 裸机一键部署（推荐）

```bash
git clone <你的仓库地址> /opt/racknerd-media-worker
cd /opt/racknerd-media-worker
sudo bash deploy/install_vps.sh
```

随后按提示完成以下两步：

1. **修改管理员密码**：
   ```bash
   sudo nano /opt/racknerd-media-worker/.env
   # 修改 ADMIN_PASSWORD=... 和 COOKIE_SECURE=true（配置 HTTPS 后）
   ```
2. **配置 OneDrive (`rclone`) 授权**：
   - 在**有浏览器的本地电脑**安装 rclone 并执行：
     ```bash
     rclone authorize "onedrive"
     ```
     浏览器完成 Microsoft 登录后，终端会输出一段 JSON token（`{"access_token":...}`）。
   - 在 **RackNerd VPS** 上执行：
     ```bash
     sudo rclone config
     ```
     依次选择：`n` (New remote) → 名称填 `onedrive` → 类型选择 `Microsoft OneDrive` → `client_id` / `client_secret` 留空回车 → `Use web browser to automatically authenticate?` 选 **`n`** → 粘贴本地电脑获取的 JSON token → 选择个人版/企业版 Drive → 确认保存。
   - 验证连通性：
     ```bash
     sudo rclone about onedrive:
     ```
3. **重启服务**：
   ```bash
   sudo systemctl restart aria2 media-worker
   ```

### 方案 B：Docker Compose 部署

```bash
cp .env.example .env
# 编辑 .env 设置 ADMIN_PASSWORD、SESSION_SECRET、ARIA2_RPC_SECRET
# 将已授权好的 rclone.conf 复制到项目根目录 ./rclone.conf
docker compose up -d --build
```

---

## HTTPS 反向代理示例（支持 SSE 实时推送）

### Caddy（最省心，自动申请 TLS 证书）

```caddyfile
your-domain.example.com {
    reverse_proxy 127.0.0.1:8080 {
        flush_interval -1
    }
}
```

### Nginx

```nginx
server {
    listen 443 ssl http2;
    server_name your-domain.example.com;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        # SSE 实时流必须关闭缓冲
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 3600s;
    }
}
```
