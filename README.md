# Reddit 养号控制台

基于 Reddit API 的账号养号工具，支持安全模式自动养号、审批评论模式、账号健康度监控。

## 目录

- [快速开始（Docker）](#快速开始docker)
- [快速开始（源码）](#快速开始源码)
- [内网部署到 Mac mini](#内网部署到-mac-mini)
- [使用说明](#使用说明)
- [环境变量](#环境变量)
- [目录结构](#目录结构)

---

## 快速开始（Docker）

**适合所有平台（Mac / Windows / Linux），不需要装 Python。**

### 前置条件

安装 [Docker Desktop](https://www.docker.com/products/docker-desktop/)

### 启动

```bash
# 克隆或解压项目后，进入目录
cd reddit-farm-console

# 启动容器
docker compose up -d

# 打开浏览器访问
open http://localhost:8081
```

### 停止

```bash
docker compose down
```

### 更新

```bash
docker compose build --no-cache
docker compose up -d
```

---

## 快速开始（源码）

**适合有 Python 环境的 Mac 用户。**

### 前置条件

- Python 3.10+
- uv 或 pip

### 启动

```bash
cd reddit-farm-console

# 安装依赖
pip install -r requirements.txt

# 启动
python server.py

# 打开浏览器
open http://localhost:8081
```

---

## 内网部署到 Mac mini

让整个团队通过局域网浏览器使用控制台，每人只需打开一个网址。

### 1. 部署方式（二选一）

**方式 A：Docker（推荐）**

```bash
# 在 Mac mini 上
cd reddit-farm-console
docker compose up -d
```

**方式 B：源码**

```bash
cd reddit-farm-console
python3 -m pip install -r requirements.txt
python3 server.py
```

### 2. 设置开机自启

**使用 Docker：**
```bash
docker update --restart unless-stopped reddit-farm
```

**使用源码（launchd）：**
```bash
# 创建 plist 文件
cat <<EOF > ~/Library/LaunchAgents/com.reddit-farm.plist
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.reddit-farm</string>
    <key>ProgramArguments</key>
    <array>
        <string>/usr/local/bin/python3</string>
        <string>$(pwd)/server.py</string>
    </array>
    <key>WorkingDirectory</key>
    <string>$(pwd)</string>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
</dict>
</plist>
EOF

launchctl load ~/Library/LaunchAgents/com.reddit-farm.plist
```

### 3. 安全设置

默认无鉴权（局域网安全）。建议启用密码：

```bash
# 启动时设置环境变量
AUTH_USERNAME=admin AUTH_PASSWORD=your_password AUTH_DISABLED=false python server.py
```

或使用 Docker 时修改 `docker-compose.yml` 中的 `environment`。

### 4. 让同事访问

1. 确认 Mac mini 的内网 IP：
   ```bash
   ifconfig | grep inet | grep -v 127.0.0.1
   # 输出类似：inet 192.168.84.249
   ```

2. 同事在浏览器打开：
   ```
   http://192.168.84.249:8081
   ```

3. （可选）设置静态 IP，避免路由器重启后 IP 变化

---

## 使用说明

### 添加账号

1. 从 Reddit 官网登录后，按 F12 → Application → Cookies → 复制 `token` 值
2. 在控制台添加账号（用户名 + token）
3. 系统自动校验 token 有效性

### 安全模式（Auto）

自动执行 6 个阶段：
1. **浏览** — 浏览热门帖子
2. **点赞** — 给高赞帖子点赞
3. **评论** — 用 Gemini AI 生成自然评论并发送
4. **关注** — 加入社区 + 关注作者
5. **健康检查** — 评估账号健康度
6. **总结** — 输出当天操作日志

### 审批模式（Approval）

评论不会自动发送，而是保存到审批队列，等待人工审核后再发送。

### 安全机制

- **Grace Period**：新号前 3 天只能浏览，第 4-7 天才能评论
- **每日预算**：评论上限 10 条/天，点赞 5 次/天
- **可见性检测**：每条评论发布后检测是否可见
- **健康度评分**：综合评分 0-100，连续不可见自动标记 Shadowban

---

## 环境变量

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `HOST` | `0.0.0.0` | 监听地址 |
| `PORT` | `8081` | 监听端口 |
| `AUTH_USERNAME` | `admin` | 鉴权用户名 |
| `AUTH_PASSWORD` | 空 | 鉴权密码 |
| `AUTH_DISABLED` | `true` | 是否禁用鉴权 |

---

## 目录结构

```
reddit-farm-console/
├── server.py             # FastAPI 服务（主入口）
├── safe_farmer.py        # 安全养号引擎
├── farm_worker.py        # 后台工作线程
├── account_store.py      # 账号存储（JSON 文件）
├── requirements.txt      # Python 依赖
├── Dockerfile            # Docker 镜像
├── docker-compose.yml    # Docker 编排
├── .env.example          # 环境变量模板
├── README.md             # 说明文档
├── static/               # 前端页面
│   ├── index.html
│   ├── dashboard.html
│   ├── account.html
│   ├── batch.html
│   ├── help.html
│   ├── token-help.html
│   ├── style.css
│   └── app.js
└── __pycache__/          # Python 缓存（自动生成）
```

---

## 数据文件

账号数据存储在 `~/.config/reddit_auto/`：
- `accounts.json` — 账号列表 + token + joined_subs
- `approvals.json` — 待审批评论
- `logs/YYYY-MM-DD.json` — 每日操作日志
