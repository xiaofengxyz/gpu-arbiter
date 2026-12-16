# 本机 35B 多模态大模型 + ComfyUI 互斥调度与多机公网 API 部署文档

> 记录日期：2026-12-12  
> 适用主机：Ubuntu 22.04 / Intel i7-14700F / 32GB RAM（31 GiB） / NVIDIA GeForce RTX 5060 8GB（Blackwell `sm_120`，Driver `580.196.07`，CUDA 13.0） / NVMe SSD  
> 部署根目录：`/home/zuo/workplace/gpu-arbiter`

部署或升级双引擎前，参阅 [ComfyUI 与 Tela 部署审查及整改方案](TELA_DEPLOY_REVIEW.md)。其中记录了 PC3 实测路径、两个已复现的 Hook 问题、三机验收清单和回滚步骤。

远端更新请对照[第二轮复核](TELA_DEPLOY_REVIEW.md#第二轮复核)和[按节点更新与验收](TELA_DEPLOY_REVIEW.md#按节点更新与验收)。PC1 需同步 Hook 安装副本，PC2 需核对软链接和白名单；两台机器均需重启对应服务并单独验收。

最新进度见[第三轮复核](TELA_DEPLOY_REVIEW.md#第三轮复核)和[逐机验收清单](TELA_DEPLOY_REVIEW.md#第三轮逐机验收清单)。`712a0cd` 的 46 项 Python 单测已通过；PC3 仍需修复 PowerShell 5.1 脚本编码和 PowerShell 7 进程启动时间误判，再验收自动切换。

第四轮审查的是尚未提交的工作区修复：R3 的编码、时间解析和进程归属场景已通过验证，但同步卸载与推理并发仍待修复，见 [R4-01](TELA_DEPLOY_REVIEW.md#r4-01--p1--同步卸载端点可与正在执行的推理并发)。远端部署仍以实际同步并重启后的版本为准。

最新[第五轮复核](TELA_DEPLOY_REVIEW.md#第五轮复核)确认 R4-01 的推理中直接卸载路径已修复，48 项 Python 单测通过；仍有一个任务取消后状态无法释放的问题，见 [R5-01](TELA_DEPLOY_REVIEW.md#r5-01--p1--等待执行态的任务被取消后会永久占用状态)。

[第六轮复核](TELA_DEPLOY_REVIEW.md#第六轮复核)确认 R5-01 已修复，49 项 Python 单测通过。取消同步卸载请求时仍可能留下迟到卸载，见 [R6-01](TELA_DEPLOY_REVIEW.md#r6-01--p2--取消卸载请求时提前释放状态迟到的卸载仍会执行)。

[第七轮复核](TELA_DEPLOY_REVIEW.md#第七轮复核)确认 R6-01 已修复，50 项 Python 单测通过。取消清理可能吞掉随后到达的原生卸载标志，见 [R7-01](TELA_DEPLOY_REVIEW.md#r7-01--p2--清理已取消请求会吞掉新的原生卸载请求)。

[第八轮复核](TELA_DEPLOY_REVIEW.md#第八轮复核)确认 R7-01 已修复，51 项 Python 单测通过。单工作线程下，新任务恰在 `/free` 检查后入队会抢占工作线程并使卸载超时，见 [R8-01](TELA_DEPLOY_REVIEW.md#r8-01--p2--新任务抢占单工作线程唤醒后同步卸载等待至超时)。

## 升级到仲裁协议 v2

**Hook 和仲裁器必须配套更新。** 旧 Hook 遇到申请失败仍会继续执行。升级前暂停提交，确认 ComfyUI 队列已清空、没有生成中的 LLM 请求，再停止网关和 ComfyUI。已同步 Hook 的机器可跳过 `install`。仅更新 Python 文件时无需替换 systemd 单元。

```bash
cd /home/zuo/workplace/gpu-arbiter
systemctl --user stop gpu-gateway.service comfyui.service
install -Dm644 comfyui_hook/gpu_arbiter_hook/__init__.py ../Comfyui/ComfyUI/custom_nodes/gpu_arbiter_hook/__init__.py
systemctl --user restart gpu-arbiter.service
systemctl --user start comfyui.service
```

等 ComfyUI 初始化完成后，检查 `GET http://127.0.0.1:8188/gpu_arbiter/state` 能返回 `instance`，以及 `GET http://127.0.0.1:8081/arbiter/status` 中 `awaiting_sync` 为 `false`。如果 Hook 先启动，第一次申请也会自动同步。确认后执行 `systemctl --user start gpu-gateway.service`。如需回滚，停服后同时恢复旧版仲裁器、网关和 Hook。

本地用户服务模板见 `deploy/local/`，使用 `%h/workplace` 目录结构。新机器需准备 ComfyUI 的 `start.sh`、虚拟环境、模型预设及网关环境文件。网关和仲裁器共享 `proxy_io.py`。依赖见 `requirements.txt`，测试使用 Python 3.11+，在仓库根目录运行 `../Comfyui/.venv/bin/python -B -m unittest discover -s tests -q`，不加载模型。

`LLM_MAX_REQUESTS` 默认 16，包含上传、等待和推理中的请求，超额返回 429。每个请求体最多 256 MiB，超过 1 MiB 的排队请求使用临时文件，默认上限下应预留约 4 GiB 临时空间。网关和云端池分块转发图片和遮罩上传。

---

## 一、整体架构与端口规划

### 1.1 系统拓扑

```text
【公网入口：阿里云轻量服务器 39.106.124.12（防火墙仅放行 TCP 38443，纯 Nginx 零 Python）】
  Nginx (listen 38443 ssl http2, *.zuotech.cn DNS-01 泛域名免费证书)
   ├── https://llm.zuotech.cn:38443/v1   ──▶ 127.0.0.1:38451 (FRP: ai-llm-pc1)
   │                                           ──▶ 本机 127.0.0.1:8082 (LLM 专属网关，校验 LLM_API_KEY)
   │                                           ──▶ 本机 127.0.0.1:8081 (GPU 互斥调度器 arbiter.py)
   │                                           ──▶ 本机 127.0.0.1:18082 (llama-server Router)
   │
   ├── https://comfy1.zuotech.cn:38443   ──▶ 127.0.0.1:38452 (FRP: ai-comfy-pc1)
   │                                           ──▶ 本机 127.0.0.1:8083 (ComfyUI 专属网关，校验 COMFY_API_KEY)
   │                                           ──▶ 本机 127.0.0.1:8188 (ComfyUI + gpu_arbiter_hook)
   │
   ├── https://comfy2.zuotech.cn:38443   ──▶ 127.0.0.1:38453 (FRP: ai-comfy-pc2，云端 Nginx 校验 COMFY_API_KEY)
   └── https://comfy3.zuotech.cn:38443   ──▶ 127.0.0.1:38454 (FRP: ai-comfy-pc3，云端 Nginx 校验 COMFY_API_KEY)
       （以上单机域名直接登记到 AIDramaVideo 内置 cluster_pool.py，实现真多机并行渲染 + 自动故障转移）

【本机免密交互入口】
  - 本机大模型 WebUI（看图/看视频/切换模型档位）：http://127.0.0.1:8081
  - 本机 ComfyUI 网页端：http://127.0.0.1:8188（原有 Tailscale 8443 远程访问保持不变）
```

### 1.2 端口一览表

| 位置 | 端口 | 服务 | 暴露范围 | 说明 |
| :--- | :---: | :--- | :--- | :--- |
| 本机 | `18082` | `llama-router.service` | 仅 `127.0.0.1` | `llama-server` Router 模式（内部端口，不直连） |
| 本机 | `8081` | `gpu-arbiter.service` | 仅 `127.0.0.1` | 大模型 WebUI & GPU 互斥优先排队协调器 |
| 本机 | `8188` | `comfyui.service` | 仅 `127.0.0.1` | ComfyUI H3（已挂载 `gpu_arbiter_hook` 队列钩子） |
| 本机 | `8082` | `gpu-gateway.service` | 仅 `127.0.0.1` | LLM 专属 API-Key 网关（拒绝 ComfyUI 与 `/arbiter/*`） |
| 本机 | `8083` | `gpu-gateway.service` | 仅 `127.0.0.1` | ComfyUI 专属原生根路径 API-Key 网关（含 `/arbiter_hint`） |
| 云端 | `38451` | `frps` (`ai-llm-pc1`) | **严禁公网放行** | 仅云端本机 Nginx 反代使用 |
| 云端 | `38452` | `frps` (`ai-comfy-pc1`) | **严禁公网放行** | 仅云端 `comfy_pool.py` / Nginx 使用 |
| 云端 | `38453+` | `frps` (`ai-comfy-pc2+`) | **严禁公网放行** | 预留给第 2、3、N 台 ComfyUI 主机 |
| 云端 | `38460` | `comfy-pool.service` | 仅 `127.0.0.1` | 云端 ComfyUI 多机自动调度池 |
| 云端 | `38443` | Nginx HTTPS | **公网放行 TCP 38443** | 唯一公网统一 HTTPS 入口（未备案域名非标端口） |

---

## 二、推理引擎与模型选型决策（含本机实测数据）

### 2.1 模型选型：`Qwen4-35B-A3B` vs `Qwen3.6-35B-A3B`

| 对比维度 | `Qwen4-35B-A3B-UD-IQ4_XS`（主力） | `Qwen3.6-35B-A3B-UD-Q4_K_M`（备用） |
| :--- | :--- | :--- |
| 架构特点 | 35B MoE（激活 3B）+ 20B N-gram 词表（engram）+ MTP，原生 1M 上下文 | 35B MoE（激活 3B），原生 256K 上下文 |
| 文件组成 | 拆分 2 分片：Part 1（19.11 GiB 主权重）+ Part 2（10.73 GiB engram）+ 可选 `mmproj-BF16.gguf`（0.84 GiB） | 单文件 21 GiB（纯文本） |
| 多模态能力 | **理解**文字、图片、视频（通过 `mmproj` + `ffmpeg`）；**不能生图/生视频**（生图/生视频由 ComfyUI 负责） | 已下文件为纯文本模式 |
| 内存策略 | Part 1 常驻，Part 2 靠 `--load-mode mmap --lazy-mode on -ot per_layer_token_embd=CPU` 从 NVMe 懒加载 | `mmap` 加载 |

### 2.2 引擎选型：`llama.cpp` vs `FreeToken`（同机实测）

两套引擎均在本机完成安装并进行了同题实测（短代码生成 256 tok + 1563 tok 长上下文预填充 + 64×64 红图识图）：

| 引擎与配置 | 模型 | 加载时间 | 生成速度 (tg) | 长文本预填充 (pp) | 显存总占（含系统待机 1.1G） | 内存余量 | 图 / 视频支持 |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **`llama.cpp`（`--cpu-moe`，档位 1 默认）** | `Qwen4-35B-A3B-UD-IQ4_XS` + `mmproj` | **3.22 s** (热) / 8.53 s (冷) | **38.90 tok/s** | **405.7 tok/s** | **5.18 / 8 GiB**（余 2.52G） | **~20 GiB** | 图 ✅（0.60s）/ 视频 ✅ |
| **`llama.cpp`（`-ncmoe 36`，档位 2 极速）** | `Qwen4-35B-A3B-UD-IQ4_XS` + `mmproj` | **3.39 s** (热) | **41.94 tok/s** | **420.5 tok/s** | 6.86 / 8 GiB（余 0.84G） | **~20 GiB** | 图 ✅ / 视频 ✅ |
| `llama.cpp`（`--cpu-moe`） | `Qwen3.6-35B-A3B-UD-Q4_K_M` | 19.29 s (冷) | 38.87 tok/s | — | 4.11 / 8 GiB（余 3.59G） | ~20 GiB | 纯文本 |
| `FreeToken`（`hybrid` / `cpu`） | `Qwen4-35B-A3B-UD-IQ4_XS` + `mmproj` | **加载阶段 OOM** | — | — | — | 31G+2G Swap 耗尽 | 仅图 / 无视频 |

**最终选型结论**：
- 选定 **`llama.cpp`（本地 CUDA 13.0 原生编译 `b13190`）** 作为主力推理引擎：支持 `mmap` 零内存压力、3 秒热重载、~40 tok/s 流畅生成、原生支持图片与视频、内置 WebUI 与 Router 热卸载接口（`POST /models/unload?wait=true`）。
- `FreeToken`（`0.2.5+cu130`）已保留安装在 `/home/zuo/.freetoken/venv`（`~/.local/bin/ft`），后续若升级到 64GB 内存或改用 NVFP4 权重可直接启用。

---

## 三、完整部署流程（模型下载、引擎编译与服务清单）

### 3.1 大模型下载与存放位置

本地模型目录：`/home/zuo/workplace/Qwen/`

- **仓库主页**：
  - ModelScope（国内高速直连）：https://modelscope.cn/models/unsloth/Qwen4-35B-A3B-GGUF
  - Hugging Face：https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF
- **已下载的核心文件（32GB RAM + 8GB VRAM 甜点组合）**：
  1. `Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf`（19.11 GiB）：  
     https://modelscope.cn/models/unsloth/Qwen4-35B-A3B-GGUF/resolve/master/UD-IQ4_XS/Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf
  2. `Qwen4-35B-A3B-UD-IQ4_XS-00002-of-00002.gguf`（10.73 GiB，engram 词表）：  
     https://modelscope.cn/models/unsloth/Qwen4-35B-A3B-GGUF/resolve/master/UD-IQ4_XS/Qwen4-35B-A3B-UD-IQ4_XS-00002-of-00002.gguf
  3. `mmproj-BF16.gguf`（0.84 GiB，视觉投影器，看图/看视频必需）：  
     https://modelscope.cn/models/unsloth/Qwen4-35B-A3B-GGUF/resolve/master/mmproj-BF16.gguf
  4. `Qwen3.6-35B-A3B-UD-Q4_K_M.gguf`（21 GiB，已有备用模型）

### 3.2 开源库与编译流程

1. **`llama.cpp`（`/home/zuo/workplace/llama.cpp`，commit `e43fe3ba5` / `b13190`）**：
   - 因系统未安装全局 CUDA Toolkit（`nvcc`），且官方预编译包基于 Ubuntu 24.04（要求 `GLIBC 2.38`，本机为 Ubuntu 22.04 / `GLIBC 2.35`），采用**用户态免 `sudo` 原生编译方案**：
     - 通过 `uv` 在 `/home/zuo/workplace/llama.cpp/.cuda-env` 安装精确对齐 CUDA 13.0 的 `nvidia-cuda-nvcc==13.0.88`、`nvidia-nvvm==13.0.88`、`nvidia-cuda-cccl==13.0.85`、`nvidia-cuda-crt==13.0.88`、`nvidia-cuda-runtime==13.0.96`；
     - 在 `/home/zuo/workplace/llama.cpp/.cuda-sdk` 组装软链工具链，复用 `/home/zuo/workplace/Comfyui/.venv/lib/python3.13/site-packages/nvidia/cu13/` 的 CUDA 13.0 头文件与运行库，并补充现代 `nvml.h`；
     - 使用 CMake 原生编译（针对 RTX 5060 `sm_120a` + i7-14700F `-march=native` + 内置 WebUI + `mtmd` 视觉/视频模块）：
       ```bash
       SDK=/home/zuo/workplace/llama.cpp/.cuda-sdk
       export PATH="$SDK/bin:$PATH" CUDA_HOME="$SDK" CUDAToolkit_ROOT="$SDK"
       cd /home/zuo/workplace/llama.cpp
       cmake -B build \
         -DGGML_CUDA=ON \
         -DCMAKE_CUDA_COMPILER="$SDK/bin/nvcc" \
         -DCUDAToolkit_ROOT="$SDK" \
         -DCMAKE_CUDA_ARCHITECTURES=120 \
         -DCMAKE_BUILD_TYPE=Release \
         -DLLAMA_BUILD_TESTS=OFF \
         -DCMAKE_INSTALL_RPATH="\$ORIGIN:$SDK/lib64" \
         -DCMAKE_BUILD_WITH_INSTALL_RPATH=ON
       cmake --build build --target llama-server llama-cli llama-bench -j 20
       ```
     - 生成可执行文件：`/home/zuo/workplace/llama.cpp/build/bin/{llama-server,llama-cli,llama-bench}`。
2. **`FreeToken`（`/home/zuo/workplace/FreeToken`）**：
   - 使用 8 线程并发下载 nightly 预编译 wheel（`freetoken-0.2.5+gc6c6d25ca`、`freetoken_kernel_cache-0.2.5+cu130`）及 FlashInfer 预编译内核（`flashinfer_cubin`、`flashinfer_jit_cache`），通过 `uv` 安装至 `/home/zuo/.freetoken/venv`，软链为 `~/.local/bin/ft`。

### 3.3 核心文件与 Systemd 用户服务清单

所有本机服务均设为开机自启（用户级 systemd，位于 `~/.config/systemd/user/`）：

| 文件 / 服务 | 路径 | 职责 |
| :--- | :--- | :--- |
| 模型预设 | `/home/zuo/workplace/gpu-arbiter/models.ini` | 定义 `Qwen4-35B-A3B`（64K 全能+MTP）、`Qwen4-35B-A3B-Fast`（16K 极速+MTP）、`Qwen4-35B-A3B-Code`（64K 纯文本+MTP）、`Qwen3.6-35B-A3B` |
| GPU 调度器 | `/home/zuo/workplace/gpu-arbiter/arbiter.py` | 大模型反代 + ComfyUI 互斥优先排队调度 |
| 双端口网关 | `/home/zuo/workplace/gpu-arbiter/gateway.py` | `:8082` LLM 网关 + `:8083` ComfyUI 原生根路径网关（独立 API Key + 可选 TLS） |
| 密钥文件 | `/home/zuo/workplace/gpu-arbiter/api-keys.env` | `chmod 600`，保存 `LLM_API_KEY` 与 `COMFY_API_KEY` |
| 独立 FRP 配置 | `/home/zuo/workplace/gpu-arbiter/frpc-ai.toml` | `chmod 600`，映射 `8082→38451`、`8083→38452`（不改动 `/etc/frp/frpc.toml`） |
| ComfyUI 钩子 | `/home/zuo/workplace/Comfyui/ComfyUI/custom_nodes/gpu_arbiter_hook/__init__.py` | 非侵入式包装 `PromptExecutor.execute_async`，单任务申请/释放 GPU 与自动卸载 |
| 云端部署包 | `/home/zuo/workplace/gpu-arbiter/cloud-deploy/` | `comfy_pool.py`、`nodes.json`、`nginx-zuotech.conf`、`comfy-pool.service`、`frpc-worker-template.toml`、`DEPLOY_CLOUD.md` |
| Systemd 服务 | `llama-router.service`、`gpu-arbiter.service`、`gpu-gateway.service`、`frpc-ai.service`、`comfyui.service` | 全套开机自启服务 |

常用服务管理命令：
```bash
# 查看所有服务状态
systemctl --user status llama-router.service gpu-arbiter.service gpu-gateway.service frpc-ai.service comfyui.service

# 查看调度器实时状态
curl -s http://127.0.0.1:8081/arbiter/status

# 查看 API Key（仅限本机终端）
cat /home/zuo/workplace/gpu-arbiter/api-keys.env

# 查看服务日志
journalctl --user -u gpu-arbiter.service -n 50 --no-pager
journalctl --user -u frpc-ai.service -n 30 --no-pager
```

---

## 四、本机大模型 ↔ ComfyUI 互斥优先调度（方案 B）

### 4.1 为什么不能“同时跑”或用 `SIGSTOP` 暂停？
- 8GB 显存 + 32GB 内存无法同时容纳 35B 大模型（~5.2GB VRAM + ~20GB RAM）与 ComfyUI 视频/生图模型（~6–7.4GB VRAM + ~10–16GB RAM）。
- `SIGSTOP` 暂停进程不会释放显存/内存，必须通过应用层 API 卸载模型后再切换。

### 4.2 调度规则（非抢占式高优先级队列 + 方案 B 追问保护窗）

1. **平时只用大模型（ComfyUI 无排队任务）**：
   - `llama-router` 不设 `--sleep-idle-seconds`，大模型**常驻不自动卸载**，隔多久追问均秒回。
   - `--models-max 1` 保证网页或 API 切换 `Qwen4-35B-A3B` / `Qwen4-35B-A3B-Fast` / `Qwen3.6-35B-A3B` 时自动卸载前一个模型。
2. **切去用 ComfyUI**：
   - ComfyUI 钩子在单任务执行前请求 `/arbiter/comfy/acquire`；
   - 若大模型正在生成 → 等待当前回复完成；若大模型空闲 → 协调器立刻调 `POST /models/unload?wait=true` 卸载大模型后放行 ComfyUI；
   - 若 ComfyUI 队列有多个任务且中途无大模型请求 → 连续执行不反复卸载；
   - **全部任务完成后** → 钩子自动执行 `unload_all_models()` + `gc.collect()` + `soft_empty_cache()` 清空显存与内存。
3. **ComfyUI 多任务排队时，大模型中途插队（单任务粒度）**：
   - 不打断正在执行的第 1 个任务；第 1 个任务一结束，钩子收到 `unload: true`，立即卸载 ComfyUI 模型并暂停第 2~N 个任务，把 GPU 让给大模型；
   - 大模型 3 秒热重载并回复；回复完成后因检测到 ComfyUI 仍有排队任务，进入 **30 秒追问保护窗（`LLM_GRACE_SECONDS=30`）**；
   - 30 秒内若有追问则重置倒计时继续聊；30 秒无新消息后自动卸载大模型并自动续跑 ComfyUI 剩余任务。
4. **失败处理**。仲裁器不可达或无法确认 LLM 已卸载时，Hook 将当前任务记为失败，恢复后需重新提交。仲裁器首次接收 LLM 请求时，如尚未收到 Hook 注册，会查询 Hook 状态；无法确认时返回 503（如需在手动停掉 ComfyUI 时仍仅运行大模型，可设 `ARBITER_SYNC_ON_START=0`）。ComfyUI 重启后，上一实例等待中的申请失效。每个任务领取独立 `lease_id`，15 秒内未确认领取的预约自动失效。已确认执行的任务不因超时被抢占。
5. **卸载确认**。模型保温期间的交接由 Hook 在执行线程处理。卸载失败或 60 秒未收到完成确认时，状态进入 `comfy_error`，下次申请会重新确认卸载。若释放请求本身一直未送达，先核对 ComfyUI 队列与日志，确认无正在运行的工作流后再重启 ComfyUI 重新注册。`LLM_GRACE_SECONDS=0` 可关闭追问等待。

### 4.3 历史全链路实测（协议 v2 升级前）
- 测试 1：首次聊天加载 `Qwen4-35B-A3B`（4986 MiB VRAM），回复后常驻不卸载。
- 测试 2：提交 ComfyUI 任务 → 自动卸载大模型 → 执行完成 → ComfyUI 自动卸载（显存回落 1047 MiB）。
- 测试 3：排入 ComfyUI 任务 1、2 → 任务 1 运行期间发消息给大模型 → 实际完成顺序 `['comfy_task1_done', 'llm_done', 'comfy_task2_done']`（大模型插队耗时 3.14s，经过 30s 追问窗后自动续跑任务 2，完毕后显存回落 1056 MiB）。

---

## 五、多台电脑 ComfyUI 调度与 `AIDramaVideo` 对接

- **与 `AIDramaVideo` 保持独立不合并**：`gpu-arbiter` 是本机底层 GPU 基础设施，`AIDramaVideo` 是上层业务应用，两者通过标准 HTTPS + API Key 解耦对接。
- **采用 `AIDramaVideo` 原生多机调度（推荐，云端无需部署 `comfy_pool.py`）**：
  - `AIDramaVideo` 的 `backend/app/queue/cluster_pool.py` 已内置多机节点池（支持 `Authorization: Bearer <COMFY_API_KEY>`、3 秒探活、离线 60 秒冷却、单卡串行锁、阶段切换 `POST /free` 与真多卡并行渲染）；
  - 直接在 `AIDramaVideo` 中登记 `https://comfy1.zuotech.cn:38443`、`https://comfy2.zuotech.cn:38443`、`https://comfy3.zuotech.cn:38443`（共用 `COMFY_API_KEY`），即可让多台在线电脑**并行出不同镜头**，离线自动跳过；
  - `pc2`/`pc3`（如 Windows 主机）只需运行裸 `frpc`（参考 `cloud-deploy/frpc-worker-template.toml`），API Key 校验与白名单防护由云端 Nginx 的 `zuotech-comfy-auth.conf` 统一完成。
- **备选保留（暂不启用，随时可开）**：云端服务端自动调度器全套文件（`cloud-deploy/comfy_pool.py`、`nodes.json`、`comfy-pool.service`）及对应 Nginx 注释块均已完整保留，启用步骤详见 `cloud-deploy/DEPLOY_CLOUD.md` 附录；未来若有不支持多节点的外部脚本/Agent 需要单一 `https://comfy.zuotech.cn:38443` 自动分发入口（5 秒探活离线摘除、避开跑大模型主机、`X-Comfy-Tag`/`X-Comfy-Node`/`X-Comfy-Session` 亲和路由），取消注释启动即可，与 `comfy1`/`comfy2`/`comfy3` 完全共存。

---

## 六、外网穿透、双 API-Key 鉴权与 HTTPS 反代

### 6.1 方案对比：FRP vs Tailscale Funnel
- **Tailscale Funnel**：免费、自带 HTTPS 且外部免登 Tailscale，但强制走海外中继、不可解除限速、仅限 `443/8443/10000` 端口，国内访问延迟高、传视频与长连接易断。
- **FRP（选定方案）**：复用现有阿里云国内轻量服务器（`39.106.124.12:7999`），国内直连延迟低、SSE/WebSocket 极稳；流量消耗在阿里云月流量包内（文字 API 几乎不耗流量，视频下载速度取决于服务器带宽）。

### 6.2 未备案域名 `zuotech.cn` 的 HTTPS 处理
- 国内节点未备案域名无法通过 `80 / 443` 端口访问，但可以通过 **DNS-01 模式免费签发 `*.zuotech.cn` 泛域名 Let's Encrypt 证书**（不依赖 80/443），在阿里云 Nginx 上监听非标高位端口 **`38443`**（防火墙仅放行 `38443`）。
- 完整云端部署步骤见 `/home/zuo/workplace/gpu-arbiter/cloud-deploy/DEPLOY_CLOUD.md`。
- **未来 `zuotech.cn` 完成 ICP 备案后**：仅需将云端 Nginx 配置中的 `listen 38443 ssl http2;` 全部改为 `listen 443 ssl http2;` 并重载，即可全局去掉端口号。

### 6.3 外部调用示例（免登 Tailscale）

- **大模型（OpenAI 兼容，适用于 Cherry Studio / ChatBox / Cursor / Python SDK）**：
  - Base URL：`https://llm.zuotech.cn:38443/v1`
  - API Key：`LLM_API_KEY`（见 `api-keys.env`）
  - Model：`Qwen4-35B-A3B`（默认 64K 全能+MTP）、`Qwen4-35B-A3B-Fast`（16K 极速+MTP）、`Qwen4-35B-A3B-Code`（64K 纯文本+MTP）、`Qwen3.6-35B-A3B`
  ```bash
  curl "https://llm.zuotech.cn:38443/v1/chat/completions" \
    -H "Authorization: Bearer <LLM_API_KEY>" \
    -H "Content-Type: application/json" \
    -d '{"model":"Qwen4-35B-A3B","messages":[{"role":"user","content":"你好"}]}'
  ```
- **ComfyUI 多机自动调度池**：
  - HTTP API：`https://comfy.zuotech.cn:38443`（请求头 `X-API-Key: <COMFY_API_KEY>` 或 `Authorization: Bearer <COMFY_API_KEY>`）
  - WebSocket：`wss://comfy.zuotech.cn:38443/ws?clientId=my-client&api_key=<COMFY_API_KEY>`
  - 查看所有电脑在线状态：
    ```bash
    curl "https://comfy.zuotech.cn:38443/pool/status" -H "X-API-Key: <COMFY_API_KEY>"
    ```

---

## 七、实施过程中遇到的问题与解决办法汇总

| 序号 | 遇到的问题 | 根因分析 | 解决方案 |
| :---: | :--- | :--- | :--- |
| 1 | `FreeToken` 加载 `Qwen4-35B-A3B-UD-IQ4_XS` 直接退出（`worker exited during load`） | FreeToken 加载 GGUF 时在 `expert banks: slow path` 重新拷贝并锁定 ~19.1 GiB 专家权重到匿名内存，叠加 PyTorch/FlashInfer 与桌面占用超过 31 GiB RAM + 2 GiB Swap，触发 Linux OOM Killer | 改用本地原生编译的 `llama.cpp`（文件 `mmap` + `--lazy-mode on`，可用内存始终保持 ~20 GiB，零 OOM） |
| 2 | `llama.cpp` 官方预编译包报 `GLIBC_2.38 not found`，且本机无 `nvcc` | 官方 Ubuntu 发布包在 Ubuntu 24.04 构建，本机为 Ubuntu 22.04（GLIBC 2.35） | 用 `uv` 安装用户态 CUDA 13.0 `nvcc`/`nvvm`/`cccl`，复用 ComfyUI `.venv` 里的 CUDA 13.0 运行库与头文件，原生编译出匹配 `GLIBC 2.35` + RTX 5060 `sm_120a` 的二进制 |
| 3 | 编译 CUDA 时报 `ptxas: Unsupported .version 9.5` 与 `fatal error: nvml.h not found` | `uv` 默认拉取了 CUDA 13.5 的 `nvidia-nvvm` 与 13.0 的 `nvcc` 不匹配；用户态精简包不含 `nvml.h` | 将 `nvidia-nvvm`/`nvidia-cuda-crt`/`nvidia-cuda-runtime` 精确锁定在 `>=13.0,<13.1`，并从 NVIDIA `go-nvml` 拉取新版 `nvml.h` 放入 `.cuda-sdk/include/` |
| 4 | 浏览器打不开 `http://127.0.0.1:8081` | `llama-server` 内嵌 WebUI 返回 `Content-Encoding: gzip`，`arbiter.py` 的 `aiohttp` 自动解压了响应体却原样透传了 `Content-Encoding: gzip` 头，导致浏览器二次解压失败 | 在 `arbiter.py` 和 `gateway.py` 的 `HOP_BY_HOP` 过滤集合中添加 `content-encoding` |
| 5 | GitHub Releases 大文件单线程下载极慢、中断续传后 zip/tar 校验损坏 | 单连接限速 ~500KB/s 且服务重启后产生重复 `curl` 进程同时写同一文件 | 清理残留进程，改用 Python 8 线程 HTTP Range 并发下载（提速至 5.6–6.6 MB/s）+ SHA256 / zipfile 完整校验 |
| 6 | 公网测试 `39.106.124.12:7094` 报 `Empty reply` | `frps` 已成功注册端口，但阿里云轻量防火墙未放行该端口（且规划云端 Nginx 时需避免 `frps` 与 Nginx 抢占同一端口） | 将 `frpc-ai.toml` 拆分到内部端口 `38451`/`38452`（不对外放行），公网统一只由云端 Nginx 监听 `38443` |
| 7 | ComfyUI 视频与新版客户端路径兼容 | 部分客户端使用 `/api/*` 前缀，视频节点可能调用 `/viewvideo`，大视频需流式传输防占满云端内存 | 在 `gateway.py` 和 `comfy_pool.py` 中统一剥离 `/api/` 前缀、放行 `/(vhs/)?viewvideo` 并将 `/view` 改为 `StreamResponse` 流式转发 |
| 8 | 编辑器误保存覆盖 `gateway.py` | IDE 中先前打开的旧标签页未刷新，保存时覆盖回了旧版单端口代码 | 及时发现并重新写入最新双端口代码后重启 `gpu-gateway.service` 验证恢复 |

---

## 八、后续日常使用与运维注意事项

1. **密钥与权限安全**：
   - `api-keys.env` 与 `frpc-ai.toml` 均为 `600` 权限，切勿提交到 Git 或公开分享；若需更换 API Key，直接编辑 `api-keys.env` 后执行 `systemctl --user restart gpu-gateway.service`（云端 `pool.env` 同步更新并重启 `comfy-pool.service`）。
   - 阿里云轻量防火墙**只放行 TCP `38443`**，切勿放行 `38451`、`38452`、`38453`、`38460` 明文内部端口。
2. **显存与内存使用习惯**：
   - 本机 `Qwen4-35B-A3B` 跑在 `--cpu-moe`（档位 1）时显存留有 ~2.5 GB 余量，看高清大图/视频或长上下文最稳；纯文字追求极致速度（~41.9 tok/s）可切 `Qwen4-35B-A3B-Fast`（档位 2）。
   - 切勿在 ComfyUI 跑 H3 视频或加载 35B 大模型时同时开启大量吃内存的应用（如多开大型浏览器/其他本地 AI 服务），避免挤占 32GB 物理内存。
3. **ComfyUI 外部 API 调用要点**：
   - 提交 `/prompt` 必须是 ComfyUI 导出的 **API 格式工作流 JSON**（开启开发模式后导出），不能直接提交 UI 格式工作流；
   - **图生图 / 图生视频**经由多机调度池 `comfy.zuotech.cn:38443` 时，请务必在 `POST /upload/image` 和随后的 `POST /prompt` 中带上相同的 `X-Comfy-Session: <自定义会话ID>`（或 `client_id`），确保上传与推理落在同一台电脑；
   - 远程拖节点编辑工作流请继续使用原有 Tailscale 入口（`comfy.zuotech.cn` 公网仅开放 API 白名单，保障安全）。
4. **修改本地代码/配置注意事项**：
   - 不要动原有 `/etc/frp/frpc.toml` 和系统 `frpc.service`（机器人与 ZLM 专用），AI 隧道全部独立维护在 `/home/zuo/workplace/gpu-arbiter/frpc-ai.toml` 与用户级 `frpc-ai.service`；
   - 若要调整方案 B 的 30 秒追问窗口，修改 `~/.config/systemd/user/gpu-arbiter.service` 中的 `LLM_GRACE_SECONDS` 后执行 `systemctl --user daemon-reload && systemctl --user restart gpu-arbiter.service`；
   - 不要删除 `/home/zuo/workplace/Comfyui/.venv/lib/python3.13/site-packages/nvidia/cu13/`，本地编译的 `llama-server` 运行时通过 `RPATH` 复用了其中的 CUDA 13.0 动态库。
5. **编辑文件防误覆盖**：若使用 IDE 打开了 `/home/zuo/workplace/gpu-arbiter/` 下的脚本，在脚本被更新后请先重新加载文件再编辑，避免旧缓存覆盖新版本。
