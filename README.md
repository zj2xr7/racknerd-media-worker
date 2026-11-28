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
   - 若机房 IP 遇到 Cloudflare 访问校验，页面自动提示并打开 **手动导入兜底抽屉**，支持粘贴浏览器保存的 HTML / `__NEXT_DATA__` JSON 或纯番号列表，不中断后续流程。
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

## OneDrive (`rclone`) 授权指南

由于 VPS 通常没有图形浏览器，推荐在**本地有浏览器的电脑**完成一次 `rclone` 授权生成 `rclone.conf`（或获取 OAuth token）后再放到 VPS。

### 可选：自建 Azure (Microsoft Entra ID) 应用（推荐，降低 429 限流）

> 若想最省事，可在 `rclone config` 时直接将 `client_id` 和 `client_secret` 留空回车，使用 rclone 默认公共应用。
> 若已有自建 Azure 应用（例如之前给 OpenList 注册的**个人私有应用**），可以直接复用同一套 `client_id` / `client_secret`，只需在 Azure 后台确认以下 3 项：

1. **受支持的账户类型**：选择 **任何组织目录中的账户和个人 Microsoft 账户**（多租户 + 个人账户；单租户会导致 `AADSTS50194`）。
2. **身份验证 → Web 重定向 URI**：保留原有回调地址不动，额外添加一条：
   ```text
   http://localhost:53682/
   ```
   *(注意末尾必须带 `/`；OpenList 官方公共默认 ID 因不含此回调地址，不能用于 rclone 授权。)*
3. **API 权限 → Microsoft Graph → 委托的权限 (Delegated permissions)**：
   - **切勿错选成“应用程序权限 (Application)”**，必须为 **已委托 (Delegated)** 类型，勾选：
     `Files.Read`、`Files.ReadWrite`、`Files.Read.All`、`Files.ReadWrite.All`、`Sites.Read.All`、`offline_access`、`User.Read`
   - 若为工作/学校账号，记得点击 **代表组织授予管理员同意**，确保状态均为绿色对勾。
4. **取值核对**：`client_id` 填“应用程序(客户端) ID”；`client_secret` 填“证书和密码”里的 **值 (Value)**（不是机密 ID）。

> [!NOTE]
> 同一个自建 Azure 应用的 `client_id` / `client_secret` 可以同时给 OpenList 和 rclone 使用，但请通过 `rclone config` **独立完成一次浏览器登录**生成属于 rclone 的 token，不要直接复制 OpenList 里的 `refresh_token`，以免两边刷新互相顶掉。

### 本地生成 `rclone.conf` 步骤

在本地电脑安装 [rclone](https://rclone.org/downloads/) 后运行 `rclone config`：

1. 输入 `n`（New remote），名称填 `onedrive`（需与 `.env` 中的 `RCLONE_REMOTE` 一致）
2. 存储类型选择 `onedrive`（Microsoft OneDrive）
3. `client_id>` / `client_secret>`：留空回车使用默认应用，或填入自建 Azure 应用的 ID 与 Value
4. `region>`：国际版 / 个人版选 `1`（Microsoft Cloud Global）
5. `tenant>`：**直接回车留空**（仅无用户登录的 Client Credential 模式需要）
6. `Edit advanced config?`：输入 `n`
7. `Use web browser to automatically authenticate rclone with remote?`：输入 `y`，在弹出的浏览器中登录 Microsoft 账号
8. `config_type>`：选 `1`（OneDrive Personal or Business）→ 选择对应 Drive 编号（通常为 `0`）→ 连续确认 `y` 保存 → `q` 退出

验证授权并查看配置文件位置：

```bash
# 有容量输出说明授权成功
rclone about onedrive:

# 查看本地 rclone.conf 路径（Windows 通常位于 %APPDATA%\rclone\rclone.conf）
rclone config file
```

---

## 服务器部署指南

### 方案 A：Docker Compose 部署

> [!NOTE]
> `docker-compose.yml` 采用 **目录挂载** `./rclone:/root/.config/rclone:rw` 而非单文件挂载，原因有二：
> 1. 避免宿主机尚未放文件时 Docker 自动建出同名空目录；
> 2. OneDrive 的 OAuth token 每小时会自动刷新，rclone 刷新时会先写临时文件再原子重命名，单文件挂载会触发 `device or resource busy`。

#### 1. 安装 Docker 与克隆代码

```bash
# 检查剩余磁盘空间
df -h

# 如未安装 Docker（含 docker compose v2 插件）
curl -fsSL https://get.docker.com | sh

# 克隆项目并创建挂载目录
sudo git clone https://github.com/zj2xr7/racknerd-media-worker.git /opt/racknerd-media-worker
cd /opt/racknerd-media-worker
mkdir -p data/downloads data/aria2-config rclone
```

#### 2. 配置环境变量 `.env`

```bash
cp .env.example .env
# 自动生成随机 SESSION_SECRET 与 ARIA2_RPC_SECRET
sed -i "s|^SESSION_SECRET=.*|SESSION_SECRET=$(openssl rand -hex 32)|" .env
sed -i "s|^ARIA2_RPC_SECRET=.*|ARIA2_RPC_SECRET=$(openssl rand -hex 16)|" .env

# 编辑 .env，务必修改 ADMIN_PASSWORD，并按实际剩余空间核对 MIN_FREE_DISK_GB / MAX_TORRENT_SIZE_GB
nano .env
```

#### 3. 上传本地 `rclone.conf` 到服务器 `./rclone/rclone.conf`

- **方式 1（本地使用 SSH 密钥 `scp` 上传）**：
  ```powershell
  # 如 SSH 端口不是 22，补充大写 -P <端口号>
  scp -i "C:\path\to\id_rsa" "C:\Users\<用户名>\AppData\Roaming\rclone\rclone.conf" root@<服务器IP>:/opt/racknerd-media-worker/rclone/rclone.conf
  ```
- **方式 2（直接在服务器终端粘贴内容，免折腾 `scp`）**：
  ```bash
  cat > /opt/racknerd-media-worker/rclone/rclone.conf << 'EOF'
  # 在此处粘贴本地 rclone.conf 的全部内容
  EOF
  chmod 600 /opt/racknerd-media-worker/rclone/rclone.conf
  ```

#### 4. 启动容器并自检

```bash
cd /opt/racknerd-media-worker
docker compose up -d --build

# 1. 检查 Web 服务健康状态（预期返回 {"ok":true}）
curl -fsS http://127.0.0.1:8080/api/health

# 2. 检查容器内 rclone 能否访问 OneDrive
docker exec media-worker rclone --config /root/.config/rclone/rclone.conf about onedrive:
```

#### 5. 端口与防火墙说明

- `docker-compose.yml` 默认将 Web 面板绑定在 `127.0.0.1:8080:8080`（仅本机可访问，配合下方 Nginx/Caddy HTTPS 反代使用）。
- 如需无域名临时用 `http://<服务器IP>:8080` 直接访问，将 `docker-compose.yml` 中的 `"127.0.0.1:8080:8080"` 改为 `"8080:8080"`，确保 `.env` 中 `COOKIE_SECURE=false` 后执行 `docker compose up -d worker`。
- 若服务器启用了 UFW 防火墙，建议放行 aria2 BT 端口：
  ```bash
  sudo ufw allow 51413/tcp
  sudo ufw allow 51413/udp
  ```

#### 6. Docker 日常更新与清理

```bash
# 查看实时日志
docker compose logs -f worker
docker compose logs -f aria2

# 拉取最新代码并重建
git pull
docker compose up -d --build

# 低磁盘 VPS 建议每次重建后清理悬空旧镜像
docker image prune -f
```

---

### 方案 B：Ubuntu / Debian 裸机 systemd 部署（最省磁盘）

若希望最大化保留 20.94 GB 磁盘空间（不额外占用 Docker 镜像层），可直接运行裸机安装脚本：

```bash
sudo git clone https://github.com/zj2xr7/racknerd-media-worker.git /opt/racknerd-media-worker
cd /opt/racknerd-media-worker
sudo bash deploy/install_vps.sh
```

随后：
1. 编辑 `/opt/racknerd-media-worker/.env`，修改 `ADMIN_PASSWORD`（配置 HTTPS 后将 `COOKIE_SECURE=true`）。
2. 将 `rclone.conf` 放到 `/root/.config/rclone/rclone.conf`（或在 VPS 上运行 `sudo rclone config`，在本地用 `rclone authorize "onedrive"` 获取 token 粘贴）。
3. 重启并检查服务：
   ```bash
   sudo rclone about onedrive:
   sudo systemctl restart aria2 media-worker
   sudo systemctl status aria2 media-worker --no-pager
   ```

---

## HTTPS 反向代理配置（支持 SSE 实时推送）

配置完 HTTPS 反代后，请务必在 `.env` 中开启安全 Cookie 并重启 `worker`：

```bash
sed -i 's/^COOKIE_SECURE=.*/COOKIE_SECURE=true/' .env
docker compose up -d worker   # 裸机部署则执行: sudo systemctl restart media-worker
```

### Caddy（自动申请证书）

```caddyfile
media.example.com {
    reverse_proxy 127.0.0.1:8080 {
        flush_interval -1
    }
}
```

### Nginx（常规监听 443）

```nginx
server {
    listen 443 ssl http2;
    # 注：Nginx >= 1.25.1 可改为两行: listen 443 ssl; + http2 on;
    server_name media.example.com;

    ssl_certificate     /etc/nginx/certs/media.fullchain.pem;
    ssl_certificate_key /etc/nginx/certs/media.privkey.pem;
    ssl_protocols       TLSv1.2 TLSv1.3;

    # 直接丢弃公网漏洞扫描器对隐藏文件/敏感路径的探测，减少无效日志
    location ~* /\.(env|git|vscode|docker|svn)|(\.php$|^/(graphql|actuator|telescope|ecp|wp-)) {
        return 444;
    }

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        # SSE 实时流必须关闭缓冲并保持长连接
        proxy_set_header Connection "";
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 3600s;
    }
}
```

### 进阶：443 已被前置网关占用、Nginx 监听本地回落端口（如 `127.0.0.1:8443`）

如果你的服务器 443 端口由前置分流程序监听、未认证 HTTPS 流量按原 SNI 透传给本机 Nginx（例如 `127.0.0.1:8443`），只需在 `/etc/nginx/conf.d/` 新增独立站点配置，注意以下 4 点：

1. 将上方 `listen 443 ssl http2;` 改为 `listen 127.0.0.1:8443 ssl http2;`（**不要**加 `default_server`，避免与现有回落配置冲突）。
2. 新子域名证书存到独立文件名（如 `media.fullchain.pem` / `media.privkey.pem`），不要覆盖已有站点证书。
3. 本应用已内置密码登录鉴权，无需额外叠加 `auth_basic`。
4. 不要对外放行 `8080/tcp`，仅保留 `127.0.0.1:8080` 本机回环通信。
