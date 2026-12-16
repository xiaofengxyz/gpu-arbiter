# PC2（Ubuntu RTX 5060）`tela` + ComfyUI 落地部署与排坑记录

> 记录日期：2026-12-16  
> 适用节点：PC2（Ubuntu 22.04 · NVIDIA GeForce RTX 5060 8GB `sm_120` · CUDA Driver 13.0 · 15.2 GiB RAM / 0 Swap · NVMe `/media/zuo/nvme0n1p7` 99 GiB 可用）  
> 参考方案：[TELA_H3_DEPLOY_PLAN.md](TELA_H3_DEPLOY_PLAN.md)

---

## 一、 默认运行模式说明

- **开机默认**：`comfyui-local.service`（`127.0.0.1:8188`，经 `frpc-comfy.service` 映射至集群 `comfy2`）与 `tela-serve.service`（`127.0.0.1:8080`）均已设为 `enabled`（开机共启）。
- **当前运行状态（`both` 共存 + 自动显存交接）**：
  - ComfyUI 已挂载轻量跨引擎交接钩子 `tela_vram_handoff`（`comfyui_hook/tela_vram_handoff/__init__.py`）：
    - 执行原生 `UNETLoader` / `SamplerCustomAdvanced` 工作流前 → 自动向 `http://127.0.0.1:8080/free` 停放 `tela` 显存，由 **ComfyUI 原生推理**（支持 `FL2VA` ↔ `Ref2VA` 自动切换）；
    - 执行 `TelaVideoRender` / `TelaImageRender` 薄节点工作流前 → 自动卸载 ComfyUI 显存，由 **`tela serve` (`127.0.0.1:8080`)** 执行（同进程零重启热切换 `FL2VA` ↔ `Ref2VA`，工作流末尾 `TelaFreeVRAM` 即时释放显存）。
- **手动切换独占引擎**：
  ```bash
  switch-engine comfyui  # 释放并停止 tela-serve，仅运行 ComfyUI（独占显存/内存）
  switch-engine tela     # 释放并停止 ComfyUI，仅运行 tela-serve（独占显存/内存）
  switch-engine both     # 共存模式：同时启动两者，并自动 /free 停放 tela 显存
  switch-engine free     # 不停服务，仅释放显存
  switch-engine status   # 查看服务状态、HTTP 健康检查与 GPU 显存占用
  ```

---

## 二、 完整部署步骤

### 1. 安装锁定版 `tela` 与静态 `ffmpeg` / `ffprobe`（纯用户态，无需 `sudo`）
```bash
# 锁定稳定 Release v0.5.21（RTX 5060 CUDA 13.0 -> cu134）
TELA_VERSION=v0.5.21 TELA_CUDA=cu134 /media/zuo/nvme0n1p7/workplace/tela/install.sh

# 安装静态版 ffmpeg / ffprobe 到 ~/.local/bin/
tmp=$(mktemp -d)
curl -fsSL "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linux64-gpl.tar.xz" -o "$tmp/ffmpeg.tar.xz"
tar -xJf "$tmp/ffmpeg.tar.xz" -C "$tmp" --wildcards --strip-components=2 '*/bin/ffmpeg' '*/bin/ffprobe'
install -m 755 "$tmp/ffmpeg" "$HOME/.local/bin/ffmpeg"
install -m 755 "$tmp/ffprobe" "$HOME/.local/bin/ffprobe"
rm -rf "$tmp"
```

### 2. 整理共享模型目录与 NVMe Spill 目录
```bash
MODELS_DIR="/media/zuo/nvme0n1p7/workplace/ComfyUI/ComfyUi-aki/models"
mkdir -p "$MODELS_DIR/loras" "$MODELS_DIR/refmods" \
         "/media/zuo/nvme0n1p7/tela-spill" \
         "/media/zuo/nvme0n1p7/tela-work"

# 修正 Video VAE 存放位置
mv "$MODELS_DIR/diffusion_models/minimax_h3_video_vae_int8_convrot.safetensors" \
   "$MODELS_DIR/vae/minimax_h3_video_vae_int8_convrot.safetensors"
```
在 `~/.bashrc` 中持久化 `PATH="$HOME/.local/bin:$PATH"`、`TELA_MODELS` 与 `TELA_SPILL_DIR`，并在 ComfyUI `extra_model_paths.yaml` 中补充 `loras: loras`。

### 3. 配置 `tela-serve` 常驻服务与引擎切换脚本
- 启动脚本：`scripts/start_tela_serve.sh`（对齐 PC3 画质配置，严格绑定 `127.0.0.1:8080`、`TELA_OFFLINE=1`、`--quant dit=int8 --quant text=auto --quant vae-video-enc=fp16 --quant vae-video-dec=int8:bf16 --sampler res_multistep --steps 14 --vram-budget 6000mb --ram-budget 10gb --spark off --step-cache off`）
- systemd 用户服务：`deploy/local/tela-serve.service` → 复制到 `~/.config/systemd/user/tela-serve.service` 并 `systemctl --user daemon-reload && systemctl --user enable tela-serve.service`
- 引擎切换脚本：`scripts/switch_engine.sh` → 软链至 `~/.local/bin/switch-engine`

### 4. 接入 ComfyUI `tela-comfyui` 薄节点、`tela_vram_handoff` 钩子与 `arbiter.py` 协同
```bash
mkdir -p /media/zuo/nvme0n1p7/workplace/ComfyUI/ComfyUI-Ubuntu/data/custom_nodes
ln -sfn /media/zuo/nvme0n1p7/workplace/tela/comfyui \
        /media/zuo/nvme0n1p7/workplace/ComfyUI/ComfyUI-Ubuntu/data/custom_nodes/tela-comfyui
ln -sfn /media/zuo/nvme0n1p7/workplace/gpu-arbiter/comfyui_hook/tela_vram_handoff \
        /media/zuo/nvme0n1p7/workplace/ComfyUI/ComfyUI-Ubuntu/data/custom_nodes/tela_vram_handoff
```
- 在 `ComfyUI-Ubuntu/start.sh` 中增加 `--whitelist-custom-nodes tela-comfyui tela_vram_handoff` 并重启 `comfyui-local.service`，验证加载全部 8 个 `Tela*` 节点与跨引擎显存交接钩子。
- 在 `arbiter.py` 切回 LLM 前新增 `_free_tela_best_effort()`，向 `http://127.0.0.1:8080/free` 发送 `POST /free`（未运行 `tela` 时静默忽略），`tests/` 全部 31 项单元测试通过。

---

## 三、 部署中遇到的问题与解决方案

| # | 遇到的问题 | 根因分析 | 解决方案 |
| :-: | :--- | :--- | :--- |
| 1 | `minimax_h3_video_vae_int8_convrot.safetensors` 放在 `diffusion_models/` 下 | 初始下载归类错误，导致 `tela` 与 ComfyUI 无法在 `vae/` 中发现 INT8 Video VAE | 移至 `vae/` 目录，并补齐 `loras/`、`refmods/` 及 `extra_model_paths.yaml` 映射 |
| 2 | 系统无 `ffmpeg`/`ffprobe` 可执行文件且 `sudo` 需密码 | 系统仅安装了 `libav*` 共享库，未安装 CLI 二进制 | 下载 BtbN 静态 Linux x86_64 GPL 包提取 `ffmpeg`/`ffprobe` 至 `~/.local/bin/`，`tela doctor` 自动检测通过 |
| 3 | PC2 物理内存仅 `15.2 GiB` 且无 Swap | 计划文档中 PC1/PC3 为 `32 GB` RAM，直接套用 `--ram-budget 24gb` 存在 OOM 风险 | 下调为 `--vram-budget 6000mb --ram-budget 10gb`，并将 `--spill-dir` 与 `--work-dir` 指向 NVMe (`/media/zuo/nvme0n1p7`) |
| 4 | `--quant text=nvfp4_awq` 并非合法 CLI 取值 | 查阅 `tela` `docs/cli.md` 确认，Blackwell 选用 `nvfp4_awq` 应传 `text=auto`（或 `nvfp4a8`） | 改用 `--quant text=auto`，日志确认自动命中 `qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors` |
| 5 | ComfyUI 未加载 `app/custom_nodes/` 下的插件 | `ComfyUI-Ubuntu/start.sh` 指定了 `--base-directory data` 且启用了 `--disable-all-custom-nodes` | 软链至 `data/custom_nodes/tela-comfyui`，并在 `start.sh` 增加 `--whitelist-custom-nodes tela-comfyui` |
| 6 | `tela-serve` 刚启动时立即调用 `POST /free` 返回 HTTP 500 | 端口已监听但后台仍在加载权重（约 2 秒），此时 `/health` 中 `"ready":false` | 在 `switch_engine.sh` 中新增 `wait_tela_ready()` 轮询直至 `"ready":true` 后再执行 `POST /free` |
| 7 | 仓库根目录下 `account` 文件未被 `.gitignore` 忽略 | `.gitignore` 仅列出了复数 `accounts`，未列出单数 `account` | 将 `account` 加入 `.gitignore`，严防凭据误提交 |

---

## 四、 PC2 实测性能对比（ComfyUI vs `tela`）

测试条件：同模型（`minimax_h3_ref2va_pruned_int8_convrot` + `qwen3vl_32b_minimax_h3_nvfp4_awq` + INT8 Video VAE + FP32 Audio VAE）、`480×864`、`73` 帧（`3.04 s` @ `24 fps` + `32 kHz` 立体声）、`6` 步、`res_multistep`、`cfg=1.0`、`seed=42`，各自独占模式测试：

| 指标 | ComfyUI 冷跑 | ComfyUI 热跑 | `tela` 首次冷跑 | `tela` 二次热跑 | `tela` 优势 |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **总耗时（端到端）** | `68.09 s` | `67.10 s` | `52.06 s` *(含一次性 20.3 s NVFP4 缓存构建)* | **`29.03 s`** | 冷跑 **1.31×**，热跑 **2.31×**（新 prompt 常规约 `~30–31 s`，约 **2.2×**） |
| **DiT 采样耗时** | `~51 s` | `~51 s` | **`24.58 s`** | **`24.66 s`** | **~2.07×** |
| **VAE 解码耗时** | `~9 s` | `~9 s` | **`3.27 s`** | **`3.16 s`** | **~2.8×** |
| **峰值显存（整卡）** | `7593 MiB` | `7463 MiB` | **`5777 MiB`** | **`5769 MiB`** | 降低 **~1.7–1.8 GiB** |
| **峰值内存（整机）** | `13732 MiB` | `12258 MiB` | `12287 MiB` | **`11052 MiB`** | 降低 **~1.2–1.4 GiB** |
| **Spill 残留 / `/free`** | — | — | `0` 残留 | `0` 残留，`4830→756 MiB` 瞬时释放 | 显存安全边界显著更高 |

---

## 五、 四路零重启自动切换验收（`both` 模式，对齐 PC3）

在 `comfyui-local.service` 与 `tela-serve.service` 共存、**全程零重启服务**条件下，通过 ComfyUI API 连续提交 4 条工作流（`480×864` · `73` 帧 · `6` 步 · `res_multistep` · `vae-video-dec=int8:bf16` · `seed=42`）：

| 顺序 | 路径与模型 | 切换动作 | 端到端耗时 | 峰值显存 | 结束后显存 | 输出体积 | 结论 |
| :-: | :--- | :--- | :---: | :---: | :---: | :---: | :--- |
| 1 | ComfyUI 原生 `FL2VA` | `tela_vram_handoff` 停放 `tela` 后执行 | `70.14 s` | `7518 MiB` | `944 MiB` | `1369.6 KB` | 通过 |
| 2 | ComfyUI 原生 `Ref2VA` | ComfyUI 内自动切 `FL2VA → Ref2VA` | `69.14 s` | `7580 MiB` | `941 MiB` | `1883.8 KB` | 通过 |
| 3 | ComfyUI 薄节点 `tela` `FL2VA` | 自动卸载 ComfyUI + `tela` 同进程热切 `Ref2VA → FL2VA` + `TelaFreeVRAM` | **`39.05 s`** | **`5946 MiB`** | **`942 MiB`** | `650.4 KB` | 通过（快 `1.80×`） |
| 4 | ComfyUI 薄节点 `tela` `Ref2VA` | `tela` 同进程热切 `FL2VA → Ref2VA` + `TelaFreeVRAM` | **`36.04 s`** | **`5946 MiB`** | **`942 MiB`** | `1161.8 KB` | 通过（快 `1.92×`） |
