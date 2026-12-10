# Epic Kiosk

基于 Docker 的 Epic Games 每周免费游戏自动领取服务，支持多账号托管、验证码自动处理和周期调度。本仓库是 [10000ge10000/epic-kiosk](https://github.com/10000ge10000/epic-kiosk) 的 fork，做了自部署修复：默认直连出口、去掉前端 CDN 脚本、收紧公开接口、补齐测试与 CI。

当前版本：v0.5.0

## 特性

- **多账号托管**：在 Web 控制台提交 Epic 邮箱和密码，Worker 自动登录并按周免周期领取。密码用 Fernet 加密存 SQLite，账号令牌 30 天过期。
- **验证码处理**：通过 OpenAI 兼容接口调用视觉模型，默认 SiliconFlow（GLM-4.5V 主力、Kimi 降级），也可换 Google Gemini、NVIDIA 或自建网关。
- **出口模式**：默认 `PROXY_MODE=direct`，走服务器直连出口，不依赖任何外部代理容器；有自己的代理池时改 `PROXY_MODE=pool` 并填 `PROXY_POOLS_JSON`（见 [代理池配置](docs/PROXY_POOL.md)）。
- **Docker 部署**：`web`、`worker`、`redis` 三个服务，Compose 自包含，不依赖外部 Docker 网络。

## 快速开始

```bash
git clone https://github.com/N80w1/epic-kiosk.git
cd epic-kiosk
cp .env.example .env
```

创建仓库外 Secret 目录和文件（只需要填 SiliconFlow Key，其余可留空占位）：

```bash
sudo install -d -m 0700 -o 1002 -g 1002 /etc/epic-kiosk/secrets
for f in captcha_siliconflow_api_key captcha_gemini_api_key captcha_nvidia_api_key; do
  sudo install -m 0600 -o 1002 -g 1002 /dev/null /etc/epic-kiosk/secrets/$f
done
sudo nano /etc/epic-kiosk/secrets/captcha_siliconflow_api_key   # 填入你的 SiliconFlow API Key
openssl rand -hex 32 | sudo tee /etc/epic-kiosk/secrets/internal_api_token >/dev/null
openssl rand -base64 32 | tr '+/' '-_' | tr -d '\n' | sudo tee /etc/epic-kiosk/secrets/epic_credential_keys >/dev/null
sudo chown 1002:1002 /etc/epic-kiosk/secrets/*
sudo chmod 0600 /etc/epic-kiosk/secrets/*
```

启动：

```bash
docker compose up -d --build
```

控制台只监听回环地址 `http://127.0.0.1:18000`，公网访问请走 HTTPS 反向代理。也可以用交互式安装脚本 `./install.sh`（只要求填 SiliconFlow Key）。

## 配置说明

- 出口：`.env` 里 `PROXY_MODE=direct`（默认）或 `pool`。pool 模式需自备代理容器并填 `PROXY_POOLS_JSON`，格式见 [docs/PROXY_POOL.md](docs/PROXY_POOL.md)。
- 验证码模型：默认 SiliconFlow 三级降级链；换 Gemini 等提供商改 `.env` 里 `API_PROVIDER`、`API_BASE_URL`、`CAPTCHA_PRIMARY_*` 并把对应 Key 写进 secret 文件，示例见 `.env.example` 注释。
- Secret 只放仓库外文件（0600），不要把真实 Key 写进 `.env` 或提交到 Git。`INTERNAL_API_TOKEN` 是 web/worker 内部接口令牌，必须独立随机。

## 使用方法

1. 打开 Web 控制台，输入 Epic 邮箱和密码，点击「启动引擎」。
2. 系统只验证登录并保存账号，领取由后续周免周期任务执行；自己的任务进度用任务令牌查询，公开页面不展示后台日志。
3. 删除托管账号需重新输入密码确认，删除后清除数据库记录和浏览器 profile。

## 安全说明

- Epic 凭据 Fernet 加密存储；数据库、密钥文件、浏览器 profile 都按敏感数据管理，备份时一起保护。
- 密码页不加载任何第三方 CDN 脚本；公开统计接口只返回聚合数字；后台任务日志接口需内部令牌。
- 对外开放前务必加 HTTPS 反向代理和访问控制，不要把 18000 端口直接暴露公网。
- 建议使用专门领取周免的 Epic 账号；关闭两步验证会降低账号安全性。

## 升级与故障排查

```bash
git pull
docker compose up -d --build
docker compose ps
docker compose logs --tail=200 worker
```

- `未配置 API Key`：检查 secret 文件存在、权限 0600 且 SiliconFlow Key 文件非空。
- API 返回 401/403：Key 无效或额度不可用；404：模型 ID 不存在或无权调用。
- 验证码一直失败：看 Worker 日志里的模型名和 API 错误码；直连出口被 Epic 风控时考虑改 `PROXY_MODE=pool` 自备代理池。

## 许可证

GPL-3.0-or-later（见 `pyproject.toml` 声明）。原项目：[QIN2DIM/epic-awesome-gamer](https://github.com/QIN2DIM/epic-awesome-gamer)、[10000ge10000/epic-kiosk](https://github.com/10000ge10000/epic-kiosk)。

本项目仅供学习和技术研究使用，请遵守 Epic Games 服务条款。
