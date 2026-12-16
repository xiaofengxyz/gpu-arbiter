# 阿里云轻量服务器（39.106.124.12）纯 Nginx 极简部署指南

> **零 Python、零额外后台服务**：云端只跑 Nginx + `acme.sh` 自动续期泛域名证书。  
> 公网防火墙**只需放行 TCP `38443`**，内网 FRP 端口（`38451`/`38452`/`38453`/`38454`）全部保持禁止公网访问。

最终生效入口：
- **大模型（OpenAI 协议）**：`https://llm.zuotech.cn:38443/v1`（使用 `LLM_API_KEY`）
- **本机 RTX 5060 ComfyUI**：`https://comfy1.zuotech.cn:38443`（与 `comfy2`/`comfy3` 统一由云端 Nginx 校验 `COMFY_API_KEY`，自动避让 35B 大模型）
- **其他电脑 ComfyUI**：`https://comfy2.zuotech.cn:38443`、`https://comfy3.zuotech.cn:38443`（同一把 `COMFY_API_KEY`，由云端 Nginx 直接鉴权，电脑端只需跑裸 `frpc`）

---

## 第 1 步：域名解析 & 阿里云防火墙（网页控制台）
1. 在 `zuotech.cn` DNS 控制台添加泛解析 **A 记录**：主机记录 `*` → 记录值 `39.106.124.12`；
2. 在 **阿里云轻量应用服务器控制台 → 防火墙** 中仅放行入方向 **TCP `38443`**。

## 第 2 步：把配置文件拷贝到阿里云服务器
在你的 Ubuntu 本机执行：
```bash
scp /home/zuo/workplace/gpu-arbiter/cloud-deploy/nginx-zuotech.conf \
    /home/zuo/workplace/gpu-arbiter/cloud-deploy/zuotech-comfy-auth.conf.example \
    root@39.106.124.12:/tmp/
# 如需启用附录二的可选 IP 直连入口，请一并上传：
# scp /home/zuo/workplace/gpu-arbiter/cloud-deploy/nginx-zuotech-ip.conf.example root@39.106.124.12:/tmp/
```

## 第 3 步：登录阿里云服务器，安装 Nginx 并签发 `*.zuotech.cn` 免费泛域名证书
```bash
ssh root@39.106.124.12

# 1) 检查并安装 Nginx（若已安装会自动跳过）
which nginx || (apt update && apt install -y nginx curl socat) || dnf install -y nginx curl socat
systemctl enable --now nginx

# 2) 验证本机 pc1 的两条 FRP 隧道已连通
curl -s http://127.0.0.1:38451/health && echo ""
curl -s http://127.0.0.1:38452/system_stats | head -c 200 && echo ""

# 3) 安装 acme.sh 并用 DNS-01 签发 *.zuotech.cn 免费泛域名证书（不用 80/443）
curl https://get.acme.sh | sh -s email=your@zuotech.cn
~/.acme.sh/acme.sh --set-default-ca --server letsencrypt

# 按你的 DNS 解析商二选一执行：
# [阿里云 DNS]
export Ali_Key="你的阿里云DNS_AccessKey_ID"
export Ali_Secret="你的阿里云DNS_AccessKey_Secret"
~/.acme.sh/acme.sh --issue --dns dns_ali -d zuotech.cn -d '*.zuotech.cn'
# [Cloudflare DNS 则用]
# export CF_Token="你的Cloudflare_API_Token"
# ~/.acme.sh/acme.sh --issue --dns dns_cf -d zuotech.cn -d '*.zuotech.cn'

# 4) 安装证书并配置自动续期重载 Nginx
mkdir -p /etc/nginx/ssl/zuotech.cn
~/.acme.sh/acme.sh --install-cert -d zuotech.cn \
  --fullchain-file /etc/nginx/ssl/zuotech.cn/fullchain.pem \
  --key-file       /etc/nginx/ssl/zuotech.cn/privkey.pem \
  --reloadcmd      "systemctl reload nginx"
```

## 第 4 步：写入 `COMFY_API_KEY` 并启用 Nginx 配置
```bash
# 1) 生成权限 600 的 ComfyUI 鉴权映射文件（把下面替换成你本机 api-keys.env 里的 COMFY_API_KEY）
cp /tmp/zuotech-comfy-auth.conf.example /etc/nginx/zuotech-comfy-auth.conf
chmod 600 /etc/nginx/zuotech-comfy-auth.conf
sed -i 's/REPLACE_WITH_COMFY_API_KEY/粘贴你的COMFY_API_KEY/g' /etc/nginx/zuotech-comfy-auth.conf

# 2) 启用 Nginx 站点配置
# Ubuntu / Debian:
cp /tmp/nginx-zuotech.conf /etc/nginx/sites-available/zuotech-ai.conf
ln -sf /etc/nginx/sites-available/zuotech-ai.conf /etc/nginx/sites-enabled/zuotech-ai.conf
# CentOS / Alibaba Cloud Linux（请用这一行代替上面两行）:
# cp /tmp/nginx-zuotech.conf /etc/nginx/conf.d/zuotech-ai.conf

# 3) 校验语法并生效
nginx -t && systemctl reload nginx

# 若云服务器内部开了 ufw / firewalld，顺手放行 38443：
# ufw allow 38443/tcp
# firewall-cmd --permanent --add-port=38443/tcp && firewall-cmd --reload
```

## 第 5 步：验证公网接口 & 接入 `AIDramaVideo`
```bash
# 验证大模型（LLM_API_KEY）
curl https://llm.zuotech.cn:38443/v1/models -H "Authorization: Bearer <你的LLM_API_KEY>"

# 验证本机 ComfyUI pc1（COMFY_API_KEY）
curl https://comfy1.zuotech.cn:38443/system_stats -H "Authorization: Bearer <你的COMFY_API_KEY>"
```
在 `AIDramaVideo` 中配置：
- **远程 GPU 节点池**：添加 `https://comfy1.zuotech.cn:38443`、`https://comfy2.zuotech.cn:38443`、`https://comfy3.zuotech.cn:38443`，Token 均填 `COMFY_API_KEY`（`AIDramaVideo` 自动并行派发、自动剔除离线电脑并级联回退）。
- **其他电脑（pc2 / pc3）接入**：参考同目录 `frpc-worker-template.toml`，只需运行裸 `frpc` 把本地 `8188` 映射到 `38453` / `38454`，无需安装任何鉴权脚本。
- **大模型配置**：Base URL `https://llm.zuotech.cn:38443/v1`，API Key `LLM_API_KEY`，Model `Qwen4-35B-A3B`。

## 以后 `zuotech.cn` 完成 ICP 备案如何去掉 `:38443`？
将 Nginx 配置中的 `listen 38443 ssl http2;` 全部改为 `listen 443 ssl http2;`，执行 `nginx -t && systemctl reload nginx` 即可无缝切换。

---

## 附录（可选，暂不启用）：开启云端多机自动调度池 `https://comfy.zuotech.cn:38443`

本目录已完整保留服务端多机自动调度器（`comfy_pool.py`、`nodes.json`、`comfy-pool.service`）。  
当前 `AIDramaVideo` 使用各单机域名（`comfy1`/`comfy2`/`comfy3`）并行渲染最合适；**如果以后有外部脚本、第三方 Agent 或不支持多节点调度的客户端需要一个统一的 `comfy.zuotech.cn` 自动分发入口**，按下面 4 步随时启用（与现有 `comfy1`/`comfy2`/`comfy3` 完全共存、互不冲突）：

1. **把整个部署目录拷到阿里云服务器**（本机执行）：
   ```bash
   scp -r /home/zuo/workplace/gpu-arbiter/cloud-deploy root@39.106.124.12:/opt/comfy-pool
   ```
2. **在云端安装 `aiohttp` 并写入 `COMFY_API_KEY`**：
   ```bash
   ssh root@39.106.124.12
   apt install -y python3-venv || true
   cd /opt/comfy-pool
   python3 -m venv .venv
   .venv/bin/pip install aiohttp

   cat > /opt/comfy-pool/pool.env <<'EOF'
   COMFY_API_KEY=粘贴你本机api-keys.env里的COMFY_API_KEY
   EOF
   chmod 600 /opt/comfy-pool/pool.env
   ```
3. **按需编辑节点清单并启动 `comfy-pool.service`**：
   ```bash
   # 检查 /opt/comfy-pool/nodes.json（pc1:38452、pc2:38453、pc3:38454 与 tags 标签）
   cp /opt/comfy-pool/comfy-pool.service /etc/systemd/system/
   systemctl daemon-reload
   systemctl enable --now comfy-pool.service
   curl -s http://127.0.0.1:38460/pool/status -H "X-API-Key: $(cut -d= -f2 /opt/comfy-pool/pool.env)"
   ```
4. **放开 Nginx 中的 `comfy.zuotech.cn` 块**：
   - 取消 `/etc/nginx/sites-available/zuotech-ai.conf`（或 `/etc/nginx/conf.d/zuotech-ai.conf`）底部第 5 段 `server_name comfy.zuotech.cn;` 的注释；
   - 执行 `nginx -t && systemctl reload nginx` 即可生效：
     - 自动挑最闲在线电脑：`https://comfy.zuotech.cn:38443/prompt`（带 `X-API-Key: <COMFY_API_KEY>`）
     - 按模型标签分组派发：加请求头 `X-Comfy-Tag: h3`
     - 指定具体机器：加请求头 `X-Comfy-Node: pc1`
     - 图生图/图生视频会话绑定：上传与提交带上相同 `X-Comfy-Session: <会话ID>`
     - 实时查看各电脑状态：`GET https://comfy.zuotech.cn:38443/pool/status`

调度池重启后，会从队列探测和 `GET /history/{prompt_id}` 重建任务归属。请求 `/interrupt` 时提交 `prompt_id`，归属不明时可显式指定 `X-Comfy-Node`。读取图片或视频时建议带 `?prompt_id=...` 或原会话头。文件按类型、子目录和文件名匹配，无法确定归属或同名冲突时返回 409。指定节点离线时返回 503，文件不存在时保留该节点的 404，不切换到其他电脑读取同名文件。

---

## 附录二（可选，默认不加载）：启用 IP + 端口直连 HTTPS 入口（`38431`–`38434`）

默认模板 `nginx-zuotech.conf` 仅依赖泛域名证书 `/etc/nginx/ssl/zuotech.cn/`，保证全新部署按第 1–4 步操作即可通过 `nginx -t`。  
若在域名 ICP 备案过渡期需要通过 IP + 端口直连（`https://39.106.124.12:38431`–`38434`），再按以下步骤单独启用 `nginx-zuotech-ip.conf.example`：

1. **放行防火墙端口**：在阿里云控制台放行入方向 **TCP `38431`–`38434`**（以及短期签发 IP 证书所需的 HTTP-01 TCP `80`，仍禁止公网访问 `38451`–`38454`）。
2. **准备并安装 IP 证书与自动续期**：
   ```bash
   mkdir -p /etc/nginx/ssl/ip-39.106.124.12
   # 使用 acme.sh（支持短期 IP 证书的 CA）签发并安装到独立目录：
   ~/.acme.sh/acme.sh --issue --standalone -d 39.106.124.12 --certificate-profile shortlived
   ~/.acme.sh/acme.sh --install-cert -d 39.106.124.12 \
     --fullchain-file /etc/nginx/ssl/ip-39.106.124.12/fullchain.pem \
     --key-file       /etc/nginx/ssl/ip-39.106.124.12/privkey.pem \
     --reloadcmd      "nginx -t && systemctl reload nginx"
   ```
3. **拷贝并启用可选配置（先校验再重载，失败即撤回）**：
   ```bash
   # 先确认默认配置已正常加载（提供 $connection_upgrade 与 $comfy_auth_ok）
   cp /tmp/nginx-zuotech-ip.conf.example /etc/nginx/sites-available/zuotech-ai-ip.conf
   ln -sf /etc/nginx/sites-available/zuotech-ai-ip.conf /etc/nginx/sites-enabled/zuotech-ai-ip.conf
   # CentOS / Alibaba Cloud Linux 请改为：
   # cp /tmp/nginx-zuotech-ip.conf.example /etc/nginx/conf.d/zuotech-ai-ip.conf

   # 必须先通过 nginx -t 才重载；若失败则移除软链保留上一版运行配置
   nginx -t && systemctl reload nginx
   ```
