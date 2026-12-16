# MiniMax-H3 推理引擎切换与 `tela` 落地部署计划

> 创建日期：2026-12-16  
> 适用仓库：`gpu-arbiter`（内部短剧渲染集群：PC1 Ubuntu RTX 5060 / PC2 / PC3 本机 Windows RTX 4060）  
> 目标：在不牺牲短剧画质与人物一致性的前提下，引入 `tela`（C++20/CUDA 裸金属推理引擎）加速 MiniMax-H3 `Ref2VA` 渲染、将 8GB 显存利用率最大化，并与现有 ComfyUI 及 `gpu-arbiter` 互斥调度平滑融合。

---

> **2026-12-17 更新**　本文保留初始设计。PC3 已迁移至 `E:\workplcae\ComfyUI-aki-v3.2`，模型使用整合包内置目录，Spill 位于 `D:\tela-spill`，内存预算为 `22gb`。请按 [PC3 实际部署记录](TELA_PC3_DEPLOY_LOG.md) 核对路径和启动参数，执行前查看[部署审查及整改方案](TELA_DEPLOY_REVIEW.md)。

## 一、 核心选型结论与架构设计

### 1.1 引擎选型结论
- **主力引擎：`tela`（`sfumato-ai/tela`）**
  - 源码实证支持 CUDA Driver VMM 虚拟显存堆、Roofline 显存规划器、`RingMode::linear_2slot` 逐线性层双槽异步预取、`qkv_chunk` + `head_groups` 分块注意力及 `O_DIRECT` NVMe Spill。
  - 原生兼容 ComfyUI 的 `INT8-ConvRot`（`minimax_h3_*_int8_convrot.safetensors`）、`BF16` 及 Blackwell `NVFP4` 权重，零 Python 依赖，相比原生 ComfyUI 冷启动快 3–4×、推理快 1.4–2×（本机 RTX 4060 原 ComfyUI 跑单条 H3 需 527–575 秒）。
  - 支持 `tela refmod`（角色资产卡，适合短剧多镜头人物一致性）及 `--facefix` / `--canvas + --mask` 局部精修。
- **不采用 `h3-ncnn-vulkan`**：虽为 Apache-2.0 且跨平台，但源码确认其 DiT/Text Encoder 强制全量 BF16（无 INT8/INT4 量化，模型体积 128–206 GB）、纯 CLI 无常驻 HTTP 服务、磁盘分页吞吐偏低，不适合 NVIDIA 显卡主力短剧生产。

### 1.2 系统部署架构图

```mermaid
flowchart TB
    subgraph Client["短剧生产端 (AIDdramaVideo / 内部调用)"]
        APP["AIDdramaVideo Backend (cluster_pool)"]
    end

    subgraph Cloud["公网入口 (Nginx :38443 + FRP)"]
        NGX["Nginx HTTPS (comfy1/2/3.zuotech.cn:38443)"]
    end

    subgraph PC1["PC1: Ubuntu 22.04 | RTX 5060 8GB (sm_120) | 32GB RAM"]
        direction TB
        ARB1["gpu-arbiter (:8081) 互斥调度"]
        LLM1["llama-router (:18082) Qwen4-35B"]
        COMFY1["ComfyUI (:8188) + gpu_arbiter_hook + tela薄节点"]
        TELA1["tela serve (:8080, 仅 127.0.0.1)<br/>dit=int8 / text=nvfp4_awq / POST /free 毫秒级卸载"]
        ARB1 <--> LLM1
        ARB1 <--> COMFY1
        COMFY1 <-->|HTTP /v1/* & POST /free| TELA1
    end

    subgraph PC3["PC3: 本机 Windows | RTX 4060 8GB (sm_89) | 32GB RAM | E 盘 566GB"]
        direction TB
        COMFY3["ComfyUI-aki-v3.2 (:8188) + tela薄节点"]
        TELA3["tela serve (:8080, 仅 127.0.0.1)<br/>--vram-budget 6000mb --ram-budget 24gb<br/>--spill-dir E:\\tela-spill"]
        DISK3["共享模型库 E:\\models<br/>(TELA_MODELS & extra_model_paths.yaml)"]
        COMFY3 <-->|HTTP /v1/* & POST /free| TELA3
        TELA3 --- DISK3
        COMFY3 --- DISK3
    end

    APP --> NGX
    NGX -->|frp :38452| COMFY1
    NGX -->|frp :38454| COMFY3
```

---

## 二、 安全性与合规性审计

在落地前已完成源码级与协议级安全审计，必须严格遵守以下红线：

1. **开源协议合规（`BUSL-1.1`）**
   - `tela` 采用 `BUSL-1.1` 协议（2030-12-07 转为 Apache-2.0）。
   - **当前场景合规**：个人团队内部短剧生产、非对外售卖推理 API、总财务规模 `< $1M`，完全属于免费授权范围。
   - **禁止事项**：严禁将 `tela serve` 包装为面向第三方的公开/商业模型推理 API 或对外算力出租服务。
2. **网络暴露面隔离**
   - `tela serve` **强制仅监听 `127.0.0.1:8080`**，禁止直接绑定 `0.0.0.0` 或直接通过 FRP 暴露到公网。
   - 所有外部访问统一经过现有 `Nginx (38443)` + `gpu-gateway` 鉴权链路；若内网跨机调用 `tela serve`，必须启用 `--api-key-file`（源码使用常量时间比对防时序攻击，且渲染阶段强制 `ScopedOffline` 防 SSRF）。
3. **密钥与敏感文件保护**
   - `accounts`、`api-keys.env`、`frpc-*.toml` 等包含认证 Token 的文件均由 `.gitignore` 忽略，**严禁提交至 Git 仓库**，亦不得在部署脚本或文档中硬编码明文密钥。
4. **本地磁盘与显存防冲突隔离**
   - `--spill-dir` 必须指向独立本地 NVMe 固态盘目录（如 `E:\tela-spill`），预留至少 `30 GB` 可用空间，防止写满系统盘。
   - 单卡同机运行 ComfyUI 与 `tela serve` 时，必须在工作流切换节点接入 `TelaFreeVRAM`（调用 `POST /free`），避免双 CUDA 进程争抢显存导致 OOM 或启动卡死。

---

## 三、 模型存储规划与下载清单（短剧 `Ref2VA` 核心栈）

### 3.1 磁盘与硬件适配策略
- **本机 PC3（RTX 4060 8GB `sm_89` + 32GB RAM）**：
  - D 盘剩余空间不足（仅 ~24.8 GB），所有模型统一存放于 **`E:\models`**（空闲 566 GB）。
  - `sm_89` 架构不支持 `NVFP4`，统一使用 **`INT8-ConvRot`**（主模型 21 GB + 文本编码器 27 GB），画质对齐 BF16 且可完整开启 `qkv_chunk` / `head_groups` 与原生 FP8 注意力。
- **远程 PC1（RTX 5060 8GB `sm_120` + 32GB RAM）**：
  - 复用已有 `qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors`（Blackwell 原生加速）与 Video/Audio VAE，仅需补充下载 `minimax_h3_ref2va_pruned_int8_convrot.safetensors`。
- **跳过 `fl2v_turbo_8step` LoRA**：该 LoRA 仅适配 `FL2VA`，短剧主力 `Ref2VA` 无需下载。

### 3.2 核心模型直链清单（4 个必选文件）
> 国内网络可将链接中 `huggingface.co` 替换为 `hf-mirror.com` 加速直下。

| 组件 | 存放子目录 | 推荐文件 | 体积 | 直链（点击即下） |
| :--- | :--- | :--- | :---: | :--- |
| **短剧主模型 (Ref2VA INT8)** | `diffusion_models/` | `minimax_h3_ref2va_pruned_int8_convrot.safetensors` | ~21 GB | [直链下载](https://huggingface.co/Comfy-Org/MiniMax-H3/resolve/main/diffusion_models/minimax_h3_ref2va_pruned_int8_convrot.safetensors?download=true) |
| **文本编码器 (Qwen3-VL INT8)** | `text_encoders/` | `qwen3vl_32b_minimax_h3_int8_convrot.safetensors` | ~27 GB | [直链下载](https://huggingface.co/Comfy-Org/MiniMax-H3/resolve/main/text_encoders/qwen3vl_32b_minimax_h3_int8_convrot.safetensors?download=true) |
| **视频 VAE (INT8)** | `vae/` | `minimax_h3_video_vae_int8_convrot.safetensors` | ~2.5 GB | [直链下载](https://huggingface.co/Comfy-Org/MiniMax-H3/resolve/main/vae/minimax_h3_video_vae_int8_convrot.safetensors?download=true) |
| **音频 VAE (FP32)** | `vae/` | `minimax_h3_audio_vae_fp32.safetensors` | ~0.5 GB | [直链下载](https://huggingface.co/Comfy-Org/MiniMax-H3/resolve/main/vae/minimax_h3_audio_vae_fp32.safetensors?download=true) |

*(可选对照：如需对比满血 BF16，可额外下载 [`minimax_h3_ref2va_pruned_bf16.safetensors`](https://huggingface.co/Comfy-Org/MiniMax-H3/resolve/main/diffusion_models/minimax_h3_ref2va_pruned_bf16.safetensors?download=true)（~40.2 GB），注意纯 BF16 源码会禁用 `qkv_chunk`，在 32GB 内存上会频繁触发硬盘 Spill，仅建议用于同种子盲测。)*

---

## 四、 分阶段落地实施步骤

### Phase 1：本机 PC3（Windows RTX 4060）环境与模型就位
1. **初始化共享模型目录（E 盘）**
   ```powershell
   New-Item -ItemType Directory -Force -Path `
     "E:\models\diffusion_models", `
     "E:\models\text_encoders", `
     "E:\models\vae", `
     "E:\models\loras", `
     "E:\models\refmods", `
     "E:\tela-spill"
   ```
2. **下载上述 4 个核心模型至 `E:\models\` 对应目录**，并配置用户环境变量：
   ```powershell
   [Environment]::SetEnvironmentVariable("TELA_MODELS", "E:\models", "User")
   ```
3. **配置 ComfyUI 共用 `E:\models`**
   新建 `D:\workplace\ComfyUI-aki-v3.2\ComfyUI\extra_model_paths.yaml`：
   ```yaml
   shared_h3_models:
     base_path: E:/models
     diffusion_models: diffusion_models
     text_encoders: text_encoders
     vae: vae
     loras: loras
   ```
4. **安装并锁定 `tela` 稳定 Release 版本**
   - 从 `sfumato-ai/tela` GitHub Releases 下载 Windows `cu134`（或 `cu128`）预编译包，确保 `ffmpeg`/`ffprobe` 在 `PATH` 中，执行 `tela doctor` 确认检测到 `RTX 4060 (sm_89)`。
   - **禁止追 `main` 分支**：验证画质稳定后固定二进制版本号。

### Phase 2：本机画质基准验收与 `tela serve` 启动
1. **启动 `tela serve`（针对 Windows 8GB 显存 + 32GB 内存调优）**
   ```powershell
   tela serve `
     --listen 127.0.0.1:8080 `
     --models E:\models `
     --checkpoint minimax_h3_ref2va_pruned_int8_convrot.safetensors `
     --quant dit=int8 --quant text=int8 `
     --vram-budget 6000mb --ram-budget 24gb `
     --spill-dir E:\tela-spill
   ```
2. **同种子画质与耗时验收**
   - 保持 `--spark off --step-cache off`（最高画质基准），跑一条 480×864、73 帧短剧分镜，对比画质与耗时（预期显著优于原 ComfyUI 的 527–575 秒）。
   - 验证通过后再视需求测试 `--spark on` 及 `tela refmod` 角色卡烘焙。

### Phase 3：ComfyUI 薄节点桥接与短剧工作流修复
1. **接入 `tela` 官方零依赖 ComfyUI 薄节点**
   ```powershell
   # 以管理员权限或开发者模式创建目录联接（无需 pip install）
   New-Item -ItemType Junction `
     -Path "D:\workplace\ComfyUI-aki-v3.2\ComfyUI\custom_nodes\tela-comfyui" `
     -Target "D:\workplace\tela\comfyui"
   ```
2. **修复 `AIDdramaVideo` 短剧工作流模型错配**
   - 将 `AIDdramaVideo\backend\workflows\minimax_h3_r2v_drama_480p.json` 中节点 1 的 `unet_name` 从 `minimax_h3_fl2va_pruned_int8_convrot.safetensors` 修正为 **`minimax_h3_ref2va_pruned_int8_convrot.safetensors`**。
   - 后续可基于 `TelaVideoRender` + `TelaFreeVRAM` 构建 `tela` 加速版短剧工作流，保留原 ComfyUI 工作流作为兜底。

### Phase 4：远程 PC1（Ubuntu RTX 5060）集成与 `gpu-arbiter` 协同
1. 在 PC1 上复用现有 ComfyUI 模型目录（补齐 `minimax_h3_ref2va_pruned_int8_convrot.safetensors`），保留 Blackwell 独占的 `qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors`。
2. 在 `deploy/local/` 新增 `tela-serve.service`（仅监听 `127.0.0.1:8080`，`--vram-budget 6500mb --ram-budget 24gb`）。
3. 在 `arbiter.py` 切回 LLM（`Qwen4-35B`）前，向 `http://127.0.0.1:8080/free` 发送 `POST /free`，利用 `tela` 的 CUDA VMM 在 ~0.5 秒内完成显存释放，避免与 `llama-router` 冲突。

---

## 五、 验收标准与回滚预案

- **验收标准**：
  1. `tela doctor` 正常识别 GPU 与编解码器；
  2. PC3 8GB 显存 + 32GB 内存连续渲染 5 条 124 帧（5 秒）短剧分镜 `0 OOM`、`0` 残留 `.spill` 文件；
  3. 人物一致性与音画同步肉眼验收通过，且单条耗时较原 ComfyUI（~9.5 分钟）显著下降；
  4. 调用 `POST http://127.0.0.1:8080/free` 后，`nvidia-smi` 显示 `tela` 显存回落至基础上下文水位。
- **回滚预案**：
  - 因采用薄节点桥接 + 共享 `E:\models`，若 `tela` 出现画质回归或异常，只需停止 `tela serve` 并在 ComfyUI 中切回原 `UNETLoader` 工作流即可零数据丢失回滚。
