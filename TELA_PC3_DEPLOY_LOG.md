# PC3（本机 Windows RTX 4060）ComfyUI + `tela` + MiniMax-H3 落地部署与排坑记录

> 记录日期：2026-12-16  
> 适用节点：PC3（Windows 11 · NVIDIA GeForce RTX 4060 Laptop GPU 8GB `sm_89` · Driver 617.71 / CUDA UMD 13.4 · 31.8 GiB RAM · 内置 NVMe C/D 盘 + 外接 USB 移动 SSD E 盘 `WD My Passport 264F` 931.5 GB，实测顺序读 ~398 MB/s、顺序写 ~314 MB/s）  
> 参考方案：[TELA_H3_DEPLOY_PLAN.md](TELA_H3_DEPLOY_PLAN.md) · [TELA_PC1_DEPLOY_LOG.md](TELA_PC1_DEPLOY_LOG.md) · [TELA_PC2_DEPLOY_LOG.md](TELA_PC2_DEPLOY_LOG.md)

---

## 一、 架构设计与安全审计

### 1.1 本机双引擎共存架构图

```mermaid
flowchart LR
    AID["AIDdramaVideo Backend<br/>(DRAMA_COMFYUI_USE_TELA 开关)<br/>按输入自动路由 FL2VA / Ref2VA"] --> COMFY["ComfyUI v0.30.2 (127.0.0.1:8188)<br/>E:/workplcae/ComfyUI-aki-v3.2<br/>+ tela-comfyui 薄节点"]
    COMFY <-->|"HTTP /v1/videos & POST /free"| TELA["tela serve v0.5.21 (cu134)<br/>127.0.0.1:8080 | TELA_OFFLINE=1<br/>text=int8 | vae-video-dec=int8:bf16 | res_multistep"]
    COMFY --- MODELS["E 盘共享模型库 (USB SSD ~398 MB/s)<br/>fl2va + ref2va + qwen3vl int8/nvfp4 + VAE"]
    TELA --- MODELS
    TELA --- SPILL["内置 NVMe 溢出缓冲<br/>D:/tela-spill (88 GB 可用)"]
```

### 1.2 安全与隔离审计结论
1. **网络暴露面隔离**：ComfyUI（`127.0.0.1:8188`）与 `tela serve`（`127.0.0.1:8080`）均强制仅绑定环回地址，且 `tela` 启动时启用 `TELA_OFFLINE=1` 防运行时外联。
2. **SSRF 环回校验**：在 `AIDdramaVideo` 的 `ComfyUIVideoAdapter._resolve_safe_tela_url()` 中强制校验 `DRAMA_TELA_SERVER_URL` 仅允许 `127.0.0.1` 或 `localhost`，拒绝任意外部或内网非环回地址注入。
3. **显存防冲突保护**：两套 `tela` 薄节点工作流末尾均接入 `TelaFreeVRAM`（自动调用 `POST /free`，1 秒内释放显存至 ~7.1 GiB 空闲），防止与后续 1080P 超分阶段或 ComfyUI 原生节点争抢 8 GB 显存导致 OOM。
4. **凭据隔离**：`accounts`、`api-keys.env`、`frpc-*.toml` 均受 `.gitignore` 保护，严禁纳入提交或写入部署脚本。

---

## 二、 完整部署步骤

### 1. 恢复误删的 MiniMax-H3 模型并校验完整性
- 从 `C:\Users\bibao\Downloads\ComfyUI-aki\models\` 核对已有基础模型（`anything-v5-PrtRE.safetensors`、14 个 SD1.5 `ControlNet`、`flux-ae.safetensors`）未损坏，仅将缺失的 4 个 H3 权重移动至 ComfyUI `models/` 对应子目录，并执行 `.safetensors` header 精确字节校验（`8 + header_len + max_data_offset == file_size`）。

### 2. 将 ComfyUI 全面迁移至 E 盘并归位双模型栈
1. 实测外接 USB 移动 SSD（`WD My Passport 264F`）顺序读取达 **398.4 MB/s**，不影响推理阶段（模型常驻内存/显存计算），确认可安全承接完整部署与模型库。
2. 停止运行中的 ComfyUI 进程后，使用 Windows 多线程 `robocopy` 完整迁移 `D:\workplace\ComfyUI-aki-v3.2` → `E:\workplcae\ComfyUI-aki-v3.2`（11,703 目录 / 79,320 文件 / 57.611 GB，`FAILED = 0`，平均写入 **314 MB/s**），校验全部模型无损后清理原 D 盘目录（D 盘释放至 **87.97 GB** 空闲）。
3. 归位全部 MiniMax-H3 共享模型至 `E:\workplcae\ComfyUI-aki-v3.2\ComfyUI\models\`（全部通过 safetensors 字节校验）：
   - `diffusion_models/minimax_h3_fl2va_pruned_int8_convrot.safetensors`（19.53 GB，首尾帧/关键帧主模型）
   - `diffusion_models/minimax_h3_ref2va_pruned_int8_convrot.safetensors`（19.53 GB，多角色参考图 R2V 主模型）
   - `text_encoders/qwen3vl_32b_minimax_h3_int8_convrot.safetensors`（25.28 GB，`sm_89` 最佳文本编码器）
   - `text_encoders/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors`（14.61 GB，保留供 ComfyUI 与集群通用工作流）
   - `vae/minimax_h3_video_vae_fp16.safetensors`（4.85 GB，FP16 视频编码/ComfyUI 解码）
   - `vae/minimax_h3_video_vae_int8_convrot.safetensors`（2.62 GB，`tela` 高精度 `int8:bf16` 解码）
   - `vae/minimax_h3_audio_vae_fp32.safetensors`（0.56 GB，原生立体声 VAE）

### 3. 安装锁定版 `tela v0.5.21 (cu134)` 与环境变量配置
```powershell
# 1. 创建 refmods 与内置 NVMe 溢出缓冲目录，持久化环境变量
$modelsDir = "E:\workplcae\ComfyUI-aki-v3.2\ComfyUI\models"
$spillDir  = "D:\tela-spill"
New-Item -ItemType Directory -Force -Path "$modelsDir\refmods", $spillDir | Out-Null
[Environment]::SetEnvironmentVariable("TELA_MODELS", $modelsDir, "User")
[Environment]::SetEnvironmentVariable("TELA_SPILL_DIR", $spillDir, "User")

# 2. 经本机代理 (127.0.0.1:7897) 下载锁定版 v0.5.21 cu134 并解压至 %LOCALAPPDATA%\tela
curl.exe -fL --ssl-no-revoke --retry 3 -x http://127.0.0.1:7897 `
  -o "$env:TEMP\tela-windows-x86_64-cu134-v0.5.21.zip" `
  "https://github.com/sfumato-ai/tela/releases/download/v0.5.21/tela-windows-x86_64-cu134.zip"
Expand-Archive -Path "$env:TEMP\tela-windows-x86_64-cu134-v0.5.21.zip" -DestinationPath "$env:LOCALAPPDATA\tela" -Force

# 3. 加入用户 PATH 并执行自检
tela doctor
```

### 4. 挂载 ComfyUI `tela-comfyui` 薄节点与启动 `tela serve`
```powershell
# 无需管理员权限创建目录联接
New-Item -ItemType Junction `
  -Path "E:\workplcae\ComfyUI-aki-v3.2\ComfyUI\custom_nodes\tela-comfyui" `
  -Target "E:\workplcae\tela\comfyui"
```
本机 RTX 4060 (`sm_89`) 经实测验证的标准 `tela serve` 启动命令：
```powershell
$env:TELA_OFFLINE = "1"
tela serve --listen 127.0.0.1:8080 `
  --models "E:\workplcae\ComfyUI-aki-v3.2\ComfyUI\models" `
  --checkpoint minimax_h3_ref2va_pruned_int8_convrot.safetensors `
  --quant dit=int8 --quant text=int8 `
  --quant vae-video-enc=fp16 --quant vae-video-dec=int8:bf16 `
  --sampler res_multistep --steps 14 `
  --vram-budget 6000mb --ram-budget 22gb `
  --spill-dir "D:\tela-spill" --spark off --step-cache off
```

### 5. `AIDdramaVideo` 接入 `ref2va` 修正与 `tela` 自动切换路由
- 修正 `backend/workflows/minimax_h3_r2v_drama_480p.json` 节点 1 `unet_name` 为 `minimax_h3_ref2va_pruned_int8_convrot.safetensors`（与 `fl2va` 工作流按输入自动路由并存）。
- 新增两套 `tela` 薄节点工作流：`minimax_h3_fl2va_tela_480p.json` 与 `minimax_h3_r2v_drama_tela_480p.json`（均内置 `TelaAdvancedOptions(res_multistep)` + `TelaVideoRender(steps=14, decode_tensors=true)` + `CreateVideo/SaveVideo` + `TelaFreeVRAM`）。
- 在 `backend/app/config.py` 新增 `comfyui_use_tela`（默认 `False`）与 `tela_server_url`（默认 `http://127.0.0.1:8080`），通过 `DRAMA_COMFYUI_USE_TELA=true` 一键启用/回滚；全量单测 `29 passed`。

---

## 三、 部署与测试中遇到的问题与解决方法

| # | 遇到的问题 | 根因分析 | 解决方案 |
| :-: | :--- | :--- | :--- |
| 1 | R2V 短剧工作流误用 `fl2va` 主模型 | `minimax_h3_r2v_drama_480p.json` 节点 1 沿用了首尾帧模型的 `minimax_h3_fl2va_pruned_int8_convrot.safetensors`，与 `MiniMaxH3ReferenceToVideo` 节点错配 | 下载 `minimax_h3_ref2va_pruned_int8_convrot.safetensors` 与 `fl2va` 并存，修正 R2V 工作流节点 1 为 `ref2va`；首尾帧/链式衔接保持 `fl2va`，由后端按输入自动路由 |
| 2 | `minimax_h3_video_vae_int8_convrot.safetensors` 易被误放至 `diffusion_models/` | 该文件实为 Video VAE，放错目录会导致 ComfyUI `VAELoader` 与 `tela` 均无法识别 | 明确归位至 `models/vae/` 目录，仅 DiT 主模型（`fl2va`/`ref2va`）存放于 `models/diffusion_models/` |
| 3 | `install.ps1` 自动探测 CUDA 失败并卡在下载 | ① 新驱动 617.71 的 `nvidia-smi` 输出字段为 `CUDA UMD Version: 13.4`，脚本正则仅匹配 `CUDA Version:` 导致误退回 `cu128`；② 直连 GitHub Release 速度掉零 | 显式下载 `v0.5.21` `cu134` 预编译包，并检测系统代理 `127.0.0.1:7897` 配合 `curl.exe -x http://127.0.0.1:7897` 完成高速下载 |
| 4 | Windows `curl.exe` 报 `CRYPT_E_REVOCATION_OFFLINE (0x80092013)` | Windows Schannel 默认强制联网校验 OCSP/CRL 吊销列表，离线/代理环境下触发 SSL 握手失败 | 为 `curl.exe` 添加 `--ssl-no-revoke` 参数（保留完整 TLS 证书链校验，仅跳过离线 CRL 阻断） |
| 5 | `tela serve` 使用 `nvfp4_awq` 文本编码器在 RTX 4060 触发回退告警 | 日志出现 `text_nvfp4_bf16_fallback reason=non_blackwell_sm_89`：RTX 4060 (`sm_89`) 无 Blackwell 原生 NVFP4 单元，运行时需软件反量化到 BF16 | 下载 `qwen3vl_32b_minimax_h3_int8_convrot.safetensors`（25.28 GB）至 `text_encoders/` 并在 `tela serve` 启用 `--quant text=int8`，消除回退告警 |
| 6 | 传入 `--quant vae-video-dec=fp16` 导致 `tela serve` 启动报错 | `v0.5.21` 二进制实测仅接受 `vae-video-dec` 取值为 `int8` / `int8:bf16` / `int4` | 调整为 `--quant vae-video-enc=fp16 --quant vae-video-dec=int8:bf16`（实测最高精度解码档位，解码耗时仅 7.13 s） |
| 7 | 6 步冒烟测试中背景音发虚且 `tela_fl2va` 出现“人物发光”过曝 | ① 未挂蒸馏 LoRA 仅跑 6 步严重欠采样，Audio VAE 声学去噪未收敛；② `tela` 默认高 `shift=12/3` 在低步数下易拉爆高光；③ Prompt 简略且未禁止生成杂乱 BGM | 恢复正式步数 `steps=14` + 对齐 `--sampler res_multistep` + 高精度解码 `int8:bf16`；Prompt 明确写 `no background music` 并按前景/中景/远景分层描述场景，过曝与音频杂音均明显改善 |
| 8 | `fl2va` 样片场景背景单薄 | `fl2va` 强锁定首帧构图与背景，无法脱离原首帧重建电影实景 | 首帧驱动仅用于“已有高清实景关键帧”或“同景别尾帧接力”；跨场/正反打镜头走 `ref2va`（锁脸不锁背景）配合分层摄影 Prompt，实测背景景深与光影显著提升 |

---

## 四、 PC3 实测性能与验收汇总（RTX 4060 Laptop 8GB）

测试规格：`480×864` · 73 帧（3.04 s @ 24fps + AAC 立体声）· `seed=42` · `0 OOM`

### 4.1 6 步同条件四路冒烟对比（`text=nvfp4_awq` 回退态）
| 引擎 | 模型 | 端到端耗时 | 峰值显存 | 输出体积 | 备注 |
| :--- | :--- | :---: | :---: | :---: | :--- |
| **`tela` v0.5.21** | `ref2va` | **283.04 s** | **7410 MiB** | 1015.9 KB | 首次冷跑含 13.88 GB 缓存构建 |
| **`tela` v0.5.21** | `fl2va` | **242.92 s** | **7379 MiB** | 599.0 KB | 同进程零重启热切换 |
| ComfyUI v0.30.2 | `ref2va` | 318.55 s | 7651 MiB | 384.0 KB | 原生节点 |
| ComfyUI v0.30.2 | `fl2va` | 300.48 s | 7711 MiB | 240.8 KB | 原生节点 |

### 4.2 14 步满配全链路验收（ComfyUI 薄节点 → `tela serve`：`text=int8` + `vae-video-dec=int8:bf16` + `res_multistep` + `TelaFreeVRAM`）
| 验收场景 | 模型 | 端到端耗时 | 峰值显存 | 结束后空闲显存 | 结论 |
| :--- | :--- | :---: | :---: | :---: | :--- |
| `fl2va` 14 步样片 | `fl2va` | `578.99 s` *(enc 59.3s / DiT 492.6s / VAE 7.1s)* | **7219 MiB** | **7094 MiB** | 光影与音频明显改善，自动释放显存 |
| `ref2va` 14 步电影实景样片 | `ref2va` | `581.13 s` | **7317 MiB** | **7094 MiB** | 同进程热切换正常，分层场景与锁脸达标 |
