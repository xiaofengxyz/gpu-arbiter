# PC1（Ubuntu RTX 5060）`tela` + ComfyUI 落地部署与排坑记录

> 记录日期：2026-12-16  
> 适用节点：PC1（Ubuntu 22.04.5 LTS · `zuo-OMEN-16L-Gaming-Desktop-TG03-0xxx` · NVIDIA GeForce RTX 5060 8GB `sm_120` · Driver 580.196.07 / CUDA 13.0 · 31 GiB RAM + 2 GiB Swap · NVMe `/` 382 GiB 可用）  
> 参考方案：[TELA_H3_DEPLOY_PLAN.md](TELA_H3_DEPLOY_PLAN.md) · [TELA_PC2_DEPLOY_LOG.md](TELA_PC2_DEPLOY_LOG.md)

---

## 一、 默认运行模式说明

- **开机默认**：`comfyui.service`（`127.0.0.1:8188`）、`gpu-arbiter.service`（`127.0.0.1:8081`）、`llama-router.service`（`127.0.0.1:18082`）与 `frpc-ai.service` 为 `enabled`；`tela-serve.service`（`127.0.0.1:8080`，严格仅监听回环地址）默认 `disabled`（按需或通过 `switch-engine` 启动；如需开机共启可执行 `systemctl --user enable tela-serve.service`）。
- **当前运行状态（`both` 共存模式）**：
  - `comfyui.service`、`tela-serve.service` 与 `gpu-arbiter.service` 同时在线，`tela-serve` 就绪后通过 `POST /free` 将显存停放回基线（整卡空闲约 `~1.1 GiB`）。
  - 外部请求统一进入 ComfyUI（`:8188`），由工作流节点类型自动路由：
    - `TelaVideoRender` / `TelaImageRender` 薄节点工作流 → 转发给本机 **`tela serve` (`127.0.0.1:8080`)** 执行；
    - 原生 `UNETLoader` / `SamplerCustomAdvanced` 工作流 → 走 **ComfyUI 原生推理**。
  - `gpu_arbiter_hook` 已实现 **ComfyUI ↔ `tela` 自动跨引擎显存互让**，`arbiter.py` 在切回 LLM 前也会自动调用 `tela POST /free`。
- **手动切换独占/共存模式**：
  ```bash
  switch-engine comfyui  # 释放并停止 tela-serve，仅运行 ComfyUI（独占显存/内存）
  switch-engine tela     # 释放并停止 ComfyUI，仅运行 tela-serve（独占显存/内存）
  switch-engine both     # 共存模式：同时启动两者，并自动 /free 停放 tela 显存
  switch-engine free     # 不停服务，仅释放显存
  switch-engine status   # 查看服务状态、HTTP 健康检查与 GPU 显存占用
  ```

---

## 二、 完整部署步骤

### 1. 整理共享模型目录与 NVMe Spill 目录
```bash
MODELS_DIR="$HOME/workplace/Comfyui/ComfyUI/models"

# 修正错放在 diffusion_models/ 下的 INT8 Video VAE
mv "$MODELS_DIR/diffusion_models/minimax_h3_video_vae_int8_convrot.safetensors" \
   "$MODELS_DIR/vae/minimax_h3_video_vae_int8_convrot.safetensors"

mkdir -p "$MODELS_DIR/loras" "$MODELS_DIR/refmods" \
         "$HOME/workplace/tela-spill" \
         "$HOME/workplace/tela-work"
```

### 2. 安装锁定稳定版 `tela v0.5.21`（`cu134`）
PC1 系统已自带 `/usr/bin/ffmpeg` 与 `/usr/bin/ffprobe`（4.4.2），无需额外下载静态 FFmpeg。
```bash
TELA_VERSION=v0.5.21 TELA_CUDA=cu134 "$HOME/workplace/tela/install.sh"
```
在 `~/.bashrc` 中持久化环境变量：
```bash
export PATH="$HOME/.local/bin:$PATH"
export TELA_MODELS="$HOME/workplace/Comfyui/ComfyUI/models"
export TELA_SPILL_DIR="$HOME/workplace/tela-spill"
```
执行 `tela doctor` 确认：`RTX 5060 (sm_120)`、`CUDA 13.4`、`2 checkpoints (fl2va/ref2va)`、`te=1`、`vae=3`、`ffmpeg=ok` 全部通过。

### 3. 适配脚本、安装 `tela-serve` 用户服务与 `switch-engine`
- 改造 `scripts/start_tela_serve.sh` 与 `scripts/switch_engine.sh`，使其在未显式传入环境变量时自动识别 PC1（`$HOME/workplace/Comfyui/ComfyUI/models`、`comfyui.service`、`--vram-budget 6500mb --ram-budget 24gb`）与 PC2（`/media/zuo/nvme0n1p7/...`、`comfyui-local.service`、`--vram-budget 6000mb --ram-budget 10gb`），兼容两台节点。
- 新增 PC1 专用 systemd 模板 `deploy/local/tela-serve-pc1.service` 并部署至用户目录：
  ```bash
  cp /home/zuo/workplace/gpu-arbiter/deploy/local/tela-serve-pc1.service \
     "$HOME/.config/systemd/user/tela-serve.service"
  ln -sfn /home/zuo/workplace/gpu-arbiter/scripts/switch_engine.sh \
          "$HOME/.local/bin/switch-engine"
  systemctl --user daemon-reload
  ```

### 4. 接入 `tela-comfyui` 薄节点与 `gpu_arbiter_hook` 跨引擎互让
```bash
# 软链官方零依赖薄节点
ln -sfn "$HOME/workplace/tela/comfyui" \
        "$HOME/workplace/Comfyui/ComfyUI/custom_nodes/tela-comfyui"

# 同步更新后的 gpu_arbiter_hook（支持 ComfyUI <-> tela 自动显存互让）
cp /home/zuo/workplace/gpu-arbiter/comfyui_hook/gpu_arbiter_hook/__init__.py \
   "$HOME/workplace/Comfyui/ComfyUI/custom_nodes/gpu_arbiter_hook/__init__.py"

# 重启 gpu-arbiter 与 comfyui 生效
systemctl --user restart gpu-arbiter.service comfyui.service
```
验证 `/object_info` 成功加载全部 8 个 `Tela*` 节点：`TelaAdvancedOptions`、`TelaFreeVRAM`、`TelaImageRender`、`TelaInpaint`、`TelaRefModList`、`TelaRefs`、`TelaServerConfig`、`TelaVideoRender`。

---

## 三、 部署与测试中遇到的问题与解决方案

| # | 遇到的问题 | 根因分析 | 解决方案 |
| :-: | :--- | :--- | :--- |
| 1 | `minimax_h3_video_vae_int8_convrot.safetensors` 放在 `diffusion_models/` 下 | 与 PC2 相同的初始归类问题，导致 `tela` 和 ComfyUI 无法在 `vae/` 中发现 INT8 Video VAE | 移至 `models/vae/` 目录；启动日志确认 `video_vae_decode` 自动命中该 INT8 文件 |
| 2 | `scripts/start_tela_serve.sh` 与 `scripts/switch_engine.sh` 默认指向 PC2 路径和服务名 | 原脚本默认硬编码 `/media/zuo/nvme0n1p7/...` 和 `comfyui-local.service`，PC1 路径为 `~/workplace/Comfyui/ComfyUI/models`、服务名为 `comfyui.service` | 改为自动检测节点环境（仍优先尊重环境变量覆盖），并新增 `deploy/local/tela-serve-pc1.service`，不破坏 PC2 现有配置 |
| 3 | `gpu-arbiter.service` 运行的是拉取最新代码前的旧进程 | 旧进程未加载 `arbiter.py` 中新增的 `_free_tela_best_effort()`，切回 LLM 时不会通知 `tela /free` | 重启 `gpu-arbiter.service` 并复跑全部 32 项单元测试通过 |
| 4 | `POST /v1/videos` 传入 `"audio": true` 返回 HTTP 400 | `tela` OpenAI 兼容视频接口要求 `audio` 为枚举字符串 `forced` / `generate` / `none` | 改为 `"audio": "generate"`，正常输出 `480×864 @ 24fps H.264 + 32kHz 立体声 AAC` |
| 5 | `both` 共存模式下连续交替运行原生 ComfyUI 与 `TelaVideoRender` 存在显存争抢风险 | 若上一条原生 ComfyUI 保留了热模型（`_warm`），紧接着跑 `TelaVideoRender` 会与 `tela-serve` 争抢 8 GB 显存；反之亦然 | 在 `comfyui_hook/gpu_arbiter_hook/__init__.py` 执行前识别工作流节点类型：跑 `Tela*` 渲染前先 `_unload()` ComfyUI，跑原生 ComfyUI 前先 `POST /free` 停放 `tela` 显存 |

---

## 四、 PC1 实测性能对比（ComfyUI vs `tela`）

测试条件：同模型（`minimax_h3_ref2va_pruned_int8_convrot` + `qwen3vl_32b_minimax_h3_nvfp4_awq` + INT8 Video VAE + FP32 Audio VAE）、`480×864`、`73` 帧（`3.042 s` @ `24 fps` + `32 kHz` 立体声）、`6` 步、`res_multistep`、`cfg=1.0`、`seed=42/43`。

### 4.1 独占模式对比（`switch-engine comfyui` vs `switch-engine tela`）

| 指标 | ComfyUI 冷跑 | ComfyUI 热跑（新 Prompt） | `tela` 首次冷跑 | `tela` 热跑（同 Prompt） | `tela` 热跑（新 Prompt） | `tela` 优势 |
| :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| **总耗时（端到端）** | `67.47 s` | `66.45 s` | `50.16 s` *(含一次性 NVFP4 缓存构建)* | **`29.59 s`** | **`32.10 s`** | 冷跑 **1.35×**，生产热跑 **2.07×**（同 Prompt **2.25×**） |
| **文本编码耗时** | `~11 s` | `~10 s` | `18.77 s` *(首次建缓存)* | `0.00 s` *(命中缓存)* | **`2.41 s`** | **~4.1×** |
| **DiT 采样耗时** | `~44 s` | `~45 s` | **`25.39 s`** | **`25.25 s`** | **`25.32 s`** | **~1.78×** |
| **VAE 解码耗时** | `~10 s` | `~10 s` | **`3.44 s`** | **`3.31 s`** | **`3.31 s`** | **~3.0×** |
| **峰值显存（整卡）** | `7442 MiB` | `7506 MiB` | **`6488 MiB`** | **`6498 MiB`** | **`6476 MiB`** | 降低 **~1.0 GiB** |
| **峰值内存（整机）** | `29388 MiB` | `30278 MiB` | **`27020 MiB`** | **`27105 MiB`** | **`27098 MiB`** | 降低 **~3.2 GiB** |
| **`/free` 显存释放** | — | — | — | — | **`6472 → 821 MiB`（`0.02 s`）** | 瞬时释放，无 `.spill` 残留 |

### 4.2 共存模式交替切换实测（`switch-engine both`）

在同一 ComfyUI 入口（`127.0.0.1:8188`）连续交替提交 3 个工作流（`TelaVideoRender` → 原生 `UNETLoader` → `TelaVideoRender`）：

| 顺序 | 工作流类型 | 端到端耗时 | 峰值显存（整卡） | 峰值内存（整机） | 结果 |
| :-: | :--- | :---: | :---: | :---: | :---: |
| 1 | `TelaVideoRender` + `TelaFreeVRAM` | **`31.72 s`** | `6769 MiB` | `28508 MiB` | 成功，0 OOM |
| 2 | 原生 ComfyUI (`UNETLoader`) | `81.42 s` | `7433 MiB` | `30250 MiB` | 成功，0 OOM（`gpu_arbiter_hook` 自动先 `/free` `tela`） |
| 3 | `TelaVideoRender` + `TelaFreeVRAM` | **`31.14 s`** | `6765 MiB` | `28627 MiB` | 成功，0 OOM（`gpu_arbiter_hook` 自动先卸载 ComfyUI 模型） |

测试结束后整卡空闲显存回落至 `1113 MiB / 8151 MiB`。

### 4.3 对齐 PC3 参数后的四路 FL2VA ↔ Ref2VA 自动切换实测（2026-12-16 晚）

参考 [TELA_PC3_DEPLOY_LOG.md](TELA_PC3_DEPLOY_LOG.md) 将 `scripts/start_tela_serve.sh` 默认参数升级对齐为 `--quant vae-video-enc=fp16 --quant vae-video-dec=int8:bf16 --sampler res_multistep --steps 14`（Blackwell `sm_120` 保持 `--quant text=auto` 自动命中 `nvfp4_awq`）。

在 `both` 共存模式下，通过同一 ComfyUI 入口（`127.0.0.1:8188`）连续提交 4 条任务（`480×864` · `73` 帧 · `6` 步 · `res_multistep` · `example.png` 参考图/首帧输入）：

| 顺序 | 引擎与模型 | 切换机制 | 端到端耗时 | 峰值显存 | 结束后显存 | 输出体积 |
| :-: | :--- | :--- | :---: | :---: | :---: | :---: |
| 1 | `tela` 薄节点 → `ref2va` | `TelaVideoRender.model=ref2va` + `int8:bf16` + `TelaFreeVRAM` | **`41.19 s`** *(DiT 29.1s / VAE 3.7s)* | `6508 MiB` | `1064 MiB` | `1.2 MB` |
| 2 | `tela` 薄节点 → `fl2va` | 同进程零重启热切换（`PID` 不变）+ `int8:bf16` + `TelaFreeVRAM` | **`51.06 s`** *(DiT 29.2s / VAE 5.5s)* | `6457 MiB` | `1045 MiB` | `1.3 MB` |
| 3 | ComfyUI 原生 → `ref2va` | `gpu_arbiter_hook` 自动 `/free` `tela` + `UNETLoader(ref2va)` | `105.11 s` | `7445 MiB` | `1045 MiB` | `1.7 MB` |
| 4 | ComfyUI 原生 → `fl2va` | 原生 ComfyUI 自动切换 `UNETLoader(fl2va)` | `102.12 s` | `7503 MiB` | `1039 MiB` | `1.6 MB` |

四路连续切换全部 `0 OOM`，日志确认 `tela` 解码精度已升级为 `ViT3DDecoder prec=int8:bf16`，且 `tela` 端到端耗时约为原生 ComfyUI 的 **2.0–2.5×** 加速。

---

## 五、 实际使用中动态选择 ComfyUI / `tela` 的可行性与建议

**结论：完全可行，且已支持「按请求透明选择」与「整机独占切换」两层机制，无需改动现有公网 Nginx/FRP/鉴权链路。**

1. **方式一：按请求/按工作流动态选择（推荐，日常生产首选）**
   - 节点保持 `switch-engine both` 共存模式，所有客户端（如 `AIDdramaVideo` 或 ComfyUI 网页端）继续统一访问 `comfy1/2/3.zuotech.cn:38443`（即 ComfyUI `:8188`）。
   - 业务侧只需维护两套工作流模板并在调用时传入开关（例如 `engine: "tela" | "comfyui"`）：
     - `engine="tela"` → 提交包含 `TelaVideoRender` + `TelaFreeVRAM` 的薄节点工作流（热跑 `~31–32 s`，与独占模式几乎无性能损耗）；
     - `engine="comfyui"` → 提交原生 `UNETLoader` 工作流（适合需要 ComfyUI 专属插件/特殊 ControlNet/自定义后处理，或作为 `tela` 异常时的自动降级兜底）。
   - **安全保障**：PC1 已在 `gpu_arbiter_hook` 中落地自动跨引擎显存互让，并继续受 `gpu-arbiter` 与 LLM（`Qwen4-35B`）互斥调度保护，实测交替切换 0 OOM。
   - **权衡点**：`both` 模式下 `tela-serve` 会在主机内存中保留部分映射权重，因此 31 GiB 内存的 PC1 上原生 ComfyUI 单条耗时约为 `81 s`（较独占模式 `66.5 s` 多约 15 s 内存页置换）；`tela` 本身则完全无损（`31.1–31.7 s`）。
2. **方式二：整机独占模式切换（适合大批量单一引擎任务或 16 GB 小内存节点）**
   - 若某批次任务确定连续跑数十条原生 ComfyUI（或在 PC2 这类 15 GiB RAM 节点上跑重型原生工作流），可执行 `switch-engine comfyui` 彻底释放 `tela` 占用的主机内存；大批量纯 `tela` 渲染可执行 `switch-engine tela`。
