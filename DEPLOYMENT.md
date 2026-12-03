# AI问数 Linux 正式部署

两种方案均用 Nginx 提供 React 生产构建，并将 `/api/` 转发给由 Uvicorn 运行的 FastAPI。首次启动自动初始化 SQLite 和 2025、2026 年演示数据，默认使用离线问数引擎。远程浏览器可通过 HTTPS 直接访问，也可通过 SSH 隧道访问服务器的本机 HTTP 端口。

在 Linux 主机上克隆仓库并选定提交。已有交付目录时，直接进入该目录并确认版本。

```sh
git clone --branch master https://github.com/wan300/hkzy.git
cd hkzy
git rev-parse HEAD
```

首次安装需要访问镜像仓库或依赖源。以下两套方案任选一套，同一主机同时部署时须使用不同的监听端口。

## 方案一 Docker Compose

Linux 主机需要 Docker Engine 和支持 `up --wait` 的 Compose v2。部署者需要有权限运行 Docker 命令。

```sh
docker compose version
docker compose config -q
docker compose up --build --wait -d
docker compose ps
curl -fsS http://127.0.0.1:8080/api/health
```

镜像构建阶段使用 `npm ci` 和 `npm run build` 生成静态文件。API 使用单进程运行，8000 端口在 Compose 内部网络，Nginx 的 HTTP 端口默认绑定主机的 `127.0.0.1:8080`。如需改变本机端口，在 Compose 的 `.env` 中设定 `QA_PORT`，并相应修改下文的地址和隧道端口。

### 本机验收或 SSH 隧道

在服务器终端签发链接，交给验收人员打开。浏览器位于其他设备时，先在浏览器所在设备运行 `ssh -N -L 8080:127.0.0.1:8080 user@server` 并保持连接。

```sh
docker compose exec -T api python -m backend.access --origin http://127.0.0.1:8080
```

### 域名 HTTPS

将实际域名解析到服务器并放通 TCP 443。准备与域名匹配的证书链 `fullchain.pem` 和私钥 `privkey.pem`。以下命令用上一步已启动的 Web 容器确定 Nginx 组，安装文件后将证书目录只读挂载给容器。命令中的 `/path/to/` 和 `qa.example.com` 需替换。

```sh
nginx_gid=$(docker compose exec -T web id -g)
sudo install -d -m 0750 -o root -g "$nginx_gid" /etc/hkzy-docker/tls
sudo install -m 0640 -o root -g "$nginx_gid" /path/to/fullchain.pem /etc/hkzy-docker/tls/fullchain.pem
sudo install -m 0640 -o root -g "$nginx_gid" /path/to/privkey.pem /etc/hkzy-docker/tls/privkey.pem
export QA_TLS_DIR=/etc/hkzy-docker/tls
docker compose -f docker-compose.yml -f compose.https.yml config -q
docker compose -f docker-compose.yml -f compose.https.yml up --build --wait -d
docker compose -f docker-compose.yml -f compose.https.yml exec -T web nginx -t
curl -fsS https://qa.example.com/api/health
docker compose -f docker-compose.yml -f compose.https.yml exec -T api \
  python -m backend.access --origin https://qa.example.com
```

后续管理 HTTPS 部署时继续带上这两个 Compose 文件和 `QA_TLS_DIR`。如需指定 TLS 绑定地址或外部端口，设置 `QA_TLS_BIND` 或 `QA_TLS_PORT`，签发链接时使用浏览器实际访问的域名和端口。证书更新后用同样的权限重新安装文件，对 Web 容器执行 `nginx -t` 和 `nginx -s reload`。

### 日志、备份与更新

HTTP 方案可直接执行以下命令。HTTPS 方案在每个 `docker compose` 后加上前文的 `-f` 参数。

```sh
docker compose logs --tail=100 api web
backup="$HOME/hkzy-data-$(date +%Y%m%d-%H%M%S).tar.gz"
docker compose stop api
(umask 077; docker compose run --rm --no-deps -T api tar -C /app/data -czf - . > "$backup")
docker compose up --wait -d
tar -tzf "$backup"
```

`qa-data` 命名卷保存数据库和已生成的模型凭据加密密钥。备份后，切换到新提交，使用同一个部署目录和 Compose 项目名重新执行 `up --build --wait -d`。普通 `down` 保留数据卷，保留数据时请省略 `--volumes`。

## 方案二 Nginx 与 systemd

以下命令以 Ubuntu 24.04 LTS 为例。需要 sudo 权限、Python 3.12 和 Node.js 22。Node.js 只用于构建前端。若主机已经有 Node.js 22 和 npm，可跳过下面的 Node.js 安装步骤。

```sh
sudo apt-get update
sudo apt-get install -y git curl ca-certificates xz-utils iproute2 nginx python3.12 python3.12-venv
sudo ss -ltnp '( sport = :8000 or sport = :8080 or sport = :443 )'
```

首次部署前确认 API 的 8000、本机 HTTP 的 8080，以及启用 HTTPS 时的 443 可用。若更换 API 端口，需同步修改 systemd 的 `--port`、API 健康探针和 Nginx 的 `proxy_pass` 地址。更换外部监听端口后按实际地址签发访问链接。

以下在 x86-64 或 ARM64 主机上安装 Node.js 22 的官方 Linux 构建，并校验 SHA-256。

```sh
node_arch=$(dpkg --print-architecture)
case "$node_arch" in
  amd64) node_arch=x64 ;;
  arm64) node_arch=arm64 ;;
  *) echo "请为本机架构安装 Node.js 22"; exit 1 ;;
esac
node_tmp=$(mktemp -d)
node_url=https://nodejs.org/dist/latest-v22.x
curl -fsS "$node_url/SHASUMS256.txt" -o "$node_tmp/SHASUMS256.txt"
node_archive=$(awk -v suffix="-linux-$node_arch.tar.xz" '$2 ~ (suffix "$") {print $2}' "$node_tmp/SHASUMS256.txt")
test -n "$node_archive"
curl -fsS "$node_url/$node_archive" -o "$node_tmp/$node_archive"
(cd "$node_tmp" && awk -v file="$node_archive" '$2 == file' SHASUMS256.txt | sha256sum -c -) &&
  sudo tar -xJf "$node_tmp/$node_archive" -C /usr/local --strip-components=1
node --version
npm --version
```

### 构建与安装发布文件

在仓库根目录操作。每次发布使用所选提交的短哈希作为目录名，构建成功后再切换 `current` 链接。命令中的 `&&` 让构建、复制和切换按顺序执行，前一步失败时停止。

```sh
id hkzy >/dev/null 2>&1 || sudo useradd --system --user-group --shell /usr/sbin/nologin hkzy
release_dir="/opt/hkzy/releases/$(git rev-parse --short=12 HEAD)"
umask 022
npm --prefix frontend ci &&
  npm --prefix frontend run build &&
  sudo install -d -m 0755 "$release_dir/www" &&
  sudo cp -R backend "$release_dir/" &&
  sudo cp -R frontend/dist/. "$release_dir/www/" &&
  sudo python3.12 -m venv "$release_dir/.venv" &&
  sudo "$release_dir/.venv/bin/python" -m pip install -r "$release_dir/backend/requirements.txt" &&
  sudo ln -sfnT "$release_dir" /opt/hkzy/current
```

### 安装 API 服务

服务由专用帐号运行，systemd 自动创建并管理可写数据目录 `/var/lib/hkzy`。单个 Uvicorn 工作进程负责 SQLite、问答流和进程内限流。

```sh
sudo tee /etc/systemd/system/hkzy-api.service >/dev/null <<'EOF'
[Unit]
Description=HKZY AI Query API
After=network.target

[Service]
Type=simple
User=hkzy
Group=hkzy
WorkingDirectory=/opt/hkzy/current
Environment=QA_DATA_DIR=/var/lib/hkzy
Environment=PYTHONUNBUFFERED=1
Environment=PYTHONDONTWRITEBYTECODE=1
EnvironmentFile=-/etc/hkzy/api.env
StateDirectory=hkzy
StateDirectoryMode=0700
UMask=0077
ExecStart=/opt/hkzy/current/.venv/bin/python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000 --workers 1 --proxy-headers --forwarded-allow-ips=127.0.0.1
Restart=on-failure
RestartSec=3
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true

[Install]
WantedBy=multi-user.target
EOF
sudo systemd-analyze verify /etc/systemd/system/hkzy-api.service
sudo systemctl daemon-reload
sudo systemctl enable --now hkzy-api
curl --retry 10 --retry-connrefused --retry-delay 1 -fsS http://127.0.0.1:8000/api/health
```

若需接入自定义模型，可新建 `/etc/hkzy/api.env`，按 `KEY=value` 格式设置允许访问的完整 HTTPS Base URL 列表 `QA_MODEL_BASE_URLS`，然后重启 API。模型密钥在网页的模型配置中填写。Docker 方案可在 Compose 的 `.env` 设置同一变量，再重新执行 `up --wait -d`。

### 安装 Nginx 站点

从仓库的 Nginx 配置生成裸机站点，保留深层路由、SSE 转发和限流。需确保 Nginx 的 `http` 段加载 `/etc/nginx/conf.d/*.conf`，Ubuntu 软件包默认已加载。

```sh
sudo install -d -m 0755 /etc/nginx/hkzy-listeners
sed -e 's@listen 8080;@listen 127.0.0.1:8080;@' \
    -e 's@/etc/nginx/qa-listeners/@/etc/nginx/hkzy-listeners/@' \
    -e 's@/usr/share/nginx/html@/opt/hkzy/current/www@' \
    -e 's@http://api:8000@http://127.0.0.1:8000@' deploy/nginx.conf |
  sudo tee /etc/nginx/conf.d/hkzy.conf >/dev/null
sudo nginx -t
sudo systemctl enable --now nginx
sudo systemctl reload nginx
curl -fsS http://127.0.0.1:8080/api/health
```

本机或 SSH 隧道访问时，使用下方的 HTTP 地址签发链接。浏览器位于其他设备时，可在该设备运行 `ssh -N -L 8080:127.0.0.1:8080 user@server`。远程直接访问时，准备域名和证书，放通 TCP 443，将以下配置中的域名和证书路径替换为实际值。然后使用 HTTPS 地址签发链接。

```sh
sudo tee /etc/nginx/hkzy-listeners/https.conf >/dev/null <<'EOF'
listen 443 ssl;
server_name qa.example.com;
ssl_certificate /etc/letsencrypt/live/qa.example.com/fullchain.pem;
ssl_certificate_key /etc/letsencrypt/live/qa.example.com/privkey.pem;
ssl_protocols TLSv1.2 TLSv1.3;
EOF
sudo nginx -t && sudo systemctl reload nginx
curl -fsS https://qa.example.com/api/health
```

```sh
origin=http://127.0.0.1:8080
# 通过域名验收时设为 origin=https://qa.example.com
(
  cd /opt/hkzy/current &&
    sudo -u hkzy env QA_DATA_DIR=/var/lib/hkzy PYTHONDONTWRITEBYTECODE=1 \
      .venv/bin/python -m backend.access --origin "$origin"
)
```

### 日志、备份与更新

```sh
sudo journalctl -u hkzy-api -n 100 --no-pager
sudo tail -n 100 /var/log/nginx/error.log
backup="$HOME/hkzy-data-$(date +%Y%m%d-%H%M%S).tar.gz"
sudo systemctl stop hkzy-api
(umask 077; sudo tar -C /var/lib/hkzy -czf - . > "$backup")
sudo systemctl start hkzy-api
tar -tzf "$backup"
```

更新前备份数据，切到新提交并重复构建安装，再执行 `sudo systemctl restart hkzy-api`。若更新了 Nginx 配置，执行 `sudo nginx -t && sudo systemctl reload nginx`。保留上一版发布目录和对应数据备份，以便在需要时还原。

## 部署验收

1. 利用实际访问地址请求 `/api/health`，预期返回 `{"status":"ok"}`。首次启动若 API 仍在初始化，可查看日志，待启动完成后重试。
2. 五分钟内在验收浏览器打开签发的一次性管理员链接。兑换成功后，同一浏览器可继续访问 `/ai-qa` 八小时。只需重发时，再执行对应的签发命令。
3. 发送「各产品线收入占比」，确认分析过程逐步更新，回复显示表格和图表，且可导出 CSV。刷新页面或重新打开历史会话，确认能读取已保存结果。
4. 在同一浏览器打开 `/feedback/review`，确认前端深层路由可刷新。完整演示顺序与逐项对照见下方。

- [演示路径与模型配置](docs/运行与部署.md)
- [作业需求验收对照](docs/需求验收对照.md)
