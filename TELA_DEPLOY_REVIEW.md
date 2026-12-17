# ComfyUI 与 Tela 部署审查及整改方案

> **最新复核：[第八轮复核](#第八轮复核)（基于 `8ceea63` 和尚未提交的工作区改动）。** R7-01 的原生标志保留已修复，51 项 Python 单测通过。真实单工作线程模型下，新任务恰在 `/free` 检查后入队时会先占住工作线程，使卸载等待至超时，见 R8-01；修复和实机验收前不要恢复无人值守切换。

### 第七轮部署提示（历史记录）

> **最新复核：[第七轮复核](#第七轮复核)（基于 `bd90a58` 和尚未提交的工作区改动）。** R6-01 的提前复位和迟到卸载已修复，50 项 Python 单测通过。清理已取消请求时仍按共享标志名删除，会吞掉随后到达的原生卸载请求，见 R7-01；修复和实机验收前不要恢复无人值守切换。

### 第六轮部署提示（历史记录）

> **最新复核：[第六轮复核](#第六轮复核)（基于 `9c06e3e` 和尚未提交的工作区改动）。** R5-01 的任务准入取消已修复，原复现场景和新增回归通过。同步卸载端点自身被取消时仍会提前释放状态并保留待处理请求，见 R6-01；修复和实机验收前不要恢复无人值守切换。

### 第五轮部署提示（历史记录）

> **最新复核：[第五轮复核](#第五轮复核)（基于 `a8ab38d` 和尚未提交的工作区改动）。** R4-01 的“推理中直接卸载”路径已修复：端点现在拒绝忙碌请求，并尝试把卸载交给 ComfyUI 工作线程。新增状态机有取消时序缺陷，见 R5-01；修复并实机验收前不要恢复无人值守切换。

### 第四轮部署提示（历史记录）

> **最新复核：[第四轮复核](#第四轮复核)（基于 `d25771f` 和尚未提交的工作区改动）。** R3-01、02、03、04 的原复现场景已修复，R3-05 增加了当前进程的运行态接口。R3-06 在空闲时能同步确认卸载，但仍有并发卸载风险，见 R4-01；在修复和实机验收前不要恢复无人值守切换。

### 第三轮部署提示（历史记录）

> **最新进度：[第三轮复核](#第三轮复核)（`712a0cd`）。** 前两轮的结论和操作步骤按当时版本保留。远端请结合[按节点更新与验收](#按节点更新与验收)和[第三轮逐机验收清单](#第三轮逐机验收清单)执行。PC3 优先处理 R3-01、02，PC1 优先处理 R3-04；自动切换还需验证 Hook 已加载和显存确已释放。

### 第二轮部署提示（历史记录）

> **远端部署请先看[第二轮复核](#第二轮复核)和[按节点更新与验收](#按节点更新与验收)。** PC1、PC2 和云端仍待部署与验收。`36d05c9` 已提交第一轮的部分修复，运行中的服务不会随仓库更新自动加载新代码。第二轮另有阻断无人值守切换的问题，详见下文。

## 第一轮审查原始记录

以下第一至第五节保留当时的问题、复现方法、修复建议和回滚步骤，供仍运行旧版的节点对照。旧行号以 `3fde523` 为准；当前进度以文末复核表为准。

审查日期为 2026-12-17，仓库基线为 `3fde523`。PC3 是本机。PC1、PC2 和云端依据仓库代码、服务模板和历史部署记录评估，未登录远程主机。下文的整改措施和验收项均待实施，审查期间未重启服务、重新渲染或清理文件。

**PC3 可以保留现有 ComfyUI、Tela 和模型库。** 两种 H3 工作流都有实际成片。推广双引擎自动切换前，优先修复独立 Hook 的执行入口和 PC1 的租约释放逻辑。两项问题均已在隔离环境复现。

## 一、整改进度索引

| 编号 | 优先级 | 影响范围 | 证据与进度 | 完成条件 |
| --- | --- | --- | --- | --- |
| 01 | P0 | PC2 独立 Hook、PC3 拟接入 | 按 PC3 调用方式复现，PC2 版本待核对 | 同步与异步入口均只执行一次任务 |
| 02 | P0 | PC1 仲裁 Hook | 模拟卸载失败后复现租约卡住 | 异常后退出运行态，未确认卸载时禁止交给 LLM |
| 03 | P1 | PC3 双向显存交接 | 本机只安装了 Tela 薄节点，依赖 01 | 原生与 Tela 双向切换及异常恢复通过 |
| 04 | P1 | PC3 部署与启动 | 旧脚本路径失效，缺少 Windows 启停流程 | 新终端能复用现有模型并验证两端就绪 |
| 05 | P1 | PC1、PC2 引擎切换 | 静态检查发现失败被忽略 | 繁忙时保护任务，失败时返回非零退出码 |
| 06 | P1 | 云端首次部署 | 模板与证书安装步骤不一致 | 仅安装域名证书即可通过默认配置检查 |
| 07 | P2 | PC3 内存与磁盘 | 检查时有两个 Spill 残留，原因待验证 | 记录启动资源、退出清理和下次会话回收结果 |
| 08 | P2 | 三机性能与稳定性 | 已有短片，缺少同条件对比与连续长片记录 | 完成第五节验收并归档证据 |

## 二、已核实的部署基线

### 三台机器的角色

| 节点与历史记录 | 硬件 | 显存 / 内存预算 | 文本量化 | 交接方式 |
| --- | --- | --- | --- | --- |
| [PC1](TELA_PC1_DEPLOY_LOG.md) | Ubuntu，RTX 5060 8 GiB，约 32 GiB RAM | `6500mb` / `24gb` | `auto` | `gpu_arbiter_hook` 协调 ComfyUI、Tela 与 LLM |
| [PC2](TELA_PC2_DEPLOY_LOG.md) | Ubuntu，RTX 5060 8 GiB，约 16 GiB RAM | `6000mb` / `10gb` | `auto` | 部署记录使用 `tela_vram_handoff`，需核对实际版本 |
| [PC3](TELA_PC3_DEPLOY_LOG.md) | Windows 11，RTX 4060 Laptop 8 GiB，31.8 GiB RAM | `6000mb` / `22gb` | `int8` | 使用 `tela-comfyui` 和工作流末尾的 `TelaFreeVRAM` |

三机正式渲染参数建议沿用 `dit=int8`、`vae-video-enc=fp16`、`vae-video-dec=int8:bf16`、`res_multistep`、14 步，关闭 Spark 和 Step Cache。PC1、PC2 的 Blackwell 显卡可让 `text=auto` 选择 NVFP4。PC3 的 `sm_89` 使用 INT8 避免 NVFP4 软件回退。

业务端通过 ComfyUI 提交原生或 Tela 薄节点工作流。双向交接验收后，日常混合队列可用 `both`。纯原生批次可用 `comfyui`。`tela` 独占模式会停止 ComfyUI，仅适合直接调用 Tela 的客户端，切换前应暂停向该节点分发 ComfyUI 任务。

### PC3 本机快照

`tela doctor` 识别到驱动 617.71、CUDA Driver / Runtime 13.4、Tela v0.5.21 cu134（ABI v5）以及 FFmpeg / FFprobe 9.1。ComfyUI 日志记录版本为 0.30.2，内置 Python 为 3.13.11。检查时 `8188`、`8080` 均未监听，在线就绪状态待启动后验证。

| 项目 | 实际位置或状态 |
| --- | --- |
| 整合包根目录 | `E:\workplcae\ComfyUI-aki-v3.2`，`workplcae` 是真实拼写 |
| Python 与 ComfyUI | 根目录下的 `python\python.exe` 和 `ComfyUI\main.py` |
| `TELA_MODELS` | `E:\workplcae\ComfyUI-aki-v3.2\ComfyUI\models`，两套引擎共用 |
| Tela 二进制 | `%LOCALAPPDATA%\tela\bin\tela.exe` |
| 薄节点 | `ComfyUI\custom_nodes\tela-comfyui` 通过 Junction 指向 `E:\workplcae\tela\comfyui`，启动日志确认加载 |
| 源码版本 | `v0.5.21-6-g26f1351`，审查时 `comfyui/` 与 `v0.5.21` 无差异 |
| `TELA_SPILL_DIR` | `D:\tela-spill`，内置 NVMe。模型所在 E 盘为外接 USB SSD |
| 其他环境变量 | `TELA_OFFLINE=1` 由启动命令设置，`TELA_WORK_DIR` 未设置 |

7 个 H3 权重共约 87 GiB，逐个满足 `8 + header_length + max_data_offset == file_size`。该检查可以发现文件截断。需要确认内容一致性时，另与可信来源的 SHA256 对照。

| 模型子目录 | 已核实权重及大小 |
| --- | --- |
| `diffusion_models/` | FL2VA INT8 与 Ref2VA INT8 各 19.53 GiB |
| `text_encoders/` | Qwen3-VL 32B INT8 25.28 GiB、NVFP4 AWQ 14.61 GiB |
| `vae/` | Video FP16 4.85 GiB、Video INT8 2.62 GiB、Audio FP32 0.56 GiB |

### 样片与性能证据

通过 FFprobe 读取 PC3 两条 14 步 MP4 的媒体信息和内嵌工作流。两条均为 480×864、73 帧、24 fps、约 3.04 秒、H.264 + AAC，采样器为 `res_multistep`。两条的 `TelaFreeVRAM.trigger` 均接到 `TelaVideoRender` 输出 `[6, 0]`，表明释放节点依赖渲染结果。ComfyUI 日志与部署记录采用不同的计时起止点。

| PC3 样片 | ComfyUI 执行日志 | 部署记录端到端耗时 | 部署记录峰值显存 |
| --- | ---: | ---: | ---: |
| FL2VA | 577.80 s | 578.99 s | 7219 MiB |
| Ref2VA | 580.76 s | 581.13 s | 7317 MiB |

历史短片测试中，PC1 共存交替运行约为原生 81 s、Tela 31–32 s。PC1 部署记录第 4.3 节另一次 6 步四路测试为原生 102–105 s、Tela 41–51 s。PC2 的 6 步记录约为原生 70 s、Tela 36–39 s。PC3 的 6 步记录约为原生 300–319 s、Tela 243–283 s，当时文本编码器仍处于 NVFP4 回退状态。各批次的量化、冷热状态和工作流有差异，不能据此推算正式 14 步的加速比。

## 三、优先修复显存交接

### 01 · 独立 Hook 替换了同步执行入口

[独立 Hook](comfyui_hook/tela_vram_handoff/__init__.py#L59) 把 `PromptExecutor.execute` 替换成异步函数，并对原调用使用 `await`。PC3 的 ComfyUI 0.30.2 在 `main.py:372` 同步调用 `e.execute(...)`。`execution.py:727` 的 `execute()` 负责在内部用 `asyncio.run()` 运行 `execute_async()`。

隔离测试用同步执行器模拟该入口，加载 Hook 后按工作线程的方式调用。返回值为未等待的协程，原执行器没有进入，显存交接和渲染都可能跳过。PC2 有成功渲染记录，先比对其实际加载的 Hook 文件、ComfyUI 版本及工作线程调用方式。**修复前不要将当前独立 Hook 直接挂到 PC3。**

建议修复与验证步骤如下。

1. 存在异步 `execute_async` 时只包装该方法，保留同步入口。仅有同步 `execute` 时使用同步包装器。入口不兼容时明确记录原因，避免同时包装两层。
2. 保留原方法的参数、返回值和异常行为。异步路径上的 `/free` 请求使用异步客户端或在线程中执行阻塞 I/O，避免阻塞事件循环。
3. 分别为同步入口调用异步实现、纯同步实现编写测试。从工作线程实际调用的入口进入，检查原执行器和交接动作各发生一次，任务历史与输出对应本次任务，无未等待协程警告。

### 02 · PC1 预卸载异常后租约仍为忙碌

[仲裁 Hook](comfyui_hook/gpu_arbiter_hook/__init__.py#L182) 收到 ACK 后，在保护 `_finish()` 的 `try/finally` 之前执行 `_unload()`。若模型仍在 GPU，该函数抛出 `ComfyUI GPU models remain loaded`。此时释放流程被跳过，[仲裁器](arbiter.py#L272) 仍在等待任务结束，后续 LLM 和 ComfyUI 请求可能一直排队。

在 [Hook 测试夹具](tests/test_hook.py) 中，令 `mm.loaded_models()` 返回仍位于 CUDA 的模型，再提交含 `TelaVideoRender` 的任务。异常退出后观察到 `owner=comfy`、`comfy_active=True`、`hook._running=True`。已有的卸载失败测试覆盖了执行结束时的卸载，缺少这条执行前失败路径。

1. 将 ACK 成功后的预交接和原执行器调用放进同一个 `try/finally`。保留 ACK 失败时已有的清理路径，每个租约只进入一次收尾流程。
2. 预交接失败或取消时清除 `_running`，以 `has_more=False` 调用 `_finish()`，即使仍有排队任务也要求卸载。向 ComfyUI 报告本次任务失败，不继续执行渲染。
3. 卸载再次失败时按协议报告 `success=False`，保留可重试的 `comfy_error` 状态。只有确认卸载成功才能让 LLM 获得 GPU，不可直接强制把 `owner` 置空。
4. 回归测试覆盖首次失败后重试成功、持续失败、预交接期间取消和有后续排队任务四种情况。确认原渲染未执行、`comfy_active=False`、`_running=False`，并验证恢复卸载能力后下一次 LLM 请求能完成。

### 03 · PC3 缺少原生与 Tela 之间的双向交接

本机 `custom_nodes` 中已安装 `tela-comfyui`，未发现两个仓库 Hook。`TelaFreeVRAM` 在正常渲染完成后释放 Tela 显存。原生模型仍驻留时切到 Tela，或者 Tela 中途失败没有运行释放节点时，下一条任务仍有显存不足风险。

1. 完成 01 后，在 PC3 的 `ComfyUI\custom_nodes` 中为修复版 `tela_vram_handoff` 建立目录联接。PC3 无本地 LLM 仲裁需求，仅安装独立 Hook，避免重复包装。保留现有薄节点与 `TelaFreeVRAM`。
2. 等待队列清空后重启 ComfyUI。检查启动日志中薄节点和独立 Hook 均加载成功。原生切到 Tela 时先卸载原生模型，反向切换时先请求 Tela `POST /free`。
3. 区分仅原生模式下 Tela 未启动与共存模式下释放失败。后者应记录失败并核实显存，再允许下一条重型任务执行。验收包括上条生成被中断的情况。

修复前建议按引擎分批运行。切换时先暂停派单、等待队列清空，确认前一个引擎释放显存后再提交任务。

## 四、部署与运维整改

### 04 · PC3 统一路径并补齐 Windows 启动流程

[原始计划](TELA_H3_DEPLOY_PLAN.md#L105) 使用 `E:\models`、`E:\tela-spill`、`D:\workplace\tela` 和 `24gb` 内存预算。[安装脚本](scripts/setup_comfyui_aki.ps1#L7) 和 [下载脚本](scripts/download_local_image_model.ps1#L6) 仍指向 D 盘旧整合包。直接重跑可能创建第二套目录，安装脚本还会写入 `extra_model_paths.yaml`。本机使用内置模型目录，无需额外映射。

建议按以下顺序补齐安装和日常启动流程。

1. 把第二节实测路径和预算集中到 Windows 本地配置。安装与下载脚本复用同一配置。启动前检查 E 盘、内置 Python、`main.py` 和模型目录，外接盘缺失时明确报错，避免回退到旧目录。遇到已有 YAML 时先比较差异并保留备份。
2. 首次部署时同时锁定 Tela 二进制和薄节点源码。准备 `sfumato-ai/tela` 对应版本的 `comfyui/` 目录后再创建 Junction。确保 `%LOCALAPPDATA%\tela\bin` 和 FFmpeg 工具目录已加入用户 PATH。新开终端检查 `Get-Command tela,ffmpeg,ffprobe` 和 `tela doctor`。持久化用户环境变量后，原有终端可能仍使用旧值。
3. 按 [PC3 已验证命令](TELA_PC3_DEPLOY_LOG.md#L73) 启动 Tela，设置 `TELA_OFFLINE=1`。轮询 `http://127.0.0.1:8080/health`，确认 JSON 的 `ready` 为 `true`。共存模式下确认没有运行中的任务，再调用 `/free` 并核实显存回落。
4. 以整合包中的 `ComfyUI` 为工作目录，使用 `..\python\python.exe main.py --listen 127.0.0.1 --port 8188` 启动。检查 `/system_stats`、`/object_info` 中的 `TelaVideoRender` 和 `TelaFreeVRAM`，并通过启动日志核对独立 Hook。只有所选模式的依赖均已就绪才能恢复派单。
5. 建议新增 `deploy/windows/pc3.config.psd1.example`、`scripts/doctor_pc3.ps1`、`scripts/start_comfyui_pc3.ps1`、`scripts/start_tela_serve.ps1`、`scripts/switch_engine.ps1`。切换命令与 Linux 统一为 `comfyui`、`tela`、`both`、`free`、`status`。这些文件在审查基线中尚未实现。

### 05 · Linux 切换脚本可能在失败后报告成功

[切换脚本](scripts/switch_engine.sh#L97) 用 `|| true` 忽略部分停服和就绪检查失败。`both` 模式下等待超时后仍调用 `/free`。`show_status` 将 `/health` 的 HTTP 成功视为服务已上线，未区分 `ready=false`。独占切换前也未核对在途任务。

- 切换前暂停向目标节点派单，检查 ComfyUI `/queue` 的运行和等待列表，并核实 Tela 直连任务及 PC1 的仲裁状态。繁忙或无法判断时保留原服务并报告原因。
- 将“服务已停止”与“停止失败”分开处理。按 JSON 布尔值判断就绪，超时后停止后续操作。关键步骤失败时输出具体服务、阶段和错误，返回非零退出码。
- 状态建议区分 `STOPPED`、`STARTING`、`READY`、`BUSY`、`ERROR`。模拟 `ready=false`、就绪超时、`/free` 失败、停止失败和队列繁忙，验证脚本不会误报成功或中断渲染。

### 06 · 默认 Nginx 模板额外依赖 IP 证书

[云端指南](cloud-deploy/DEPLOY_CLOUD.md#L50) 只安装域名证书，[Nginx 模板第 6 段](cloud-deploy/nginx-zuotech.conf#L277) 还启用了引用独立 IP 证书的四个入口。按指南全新部署时，缺少这些证书文件会使 `nginx -t` 失败。

建议将 IP 入口拆到默认不加载的可选文件，并在云端指南中单列其证书准备和续期步骤。在只具备域名证书和指南所列配置的环境验证默认模板。可选入口单独验证，检查通过后再重载，失败则保留上一版运行配置。

### 07 · PC3 内存和 Spill 清理需分别验证

审查时空闲显存 6.9 GiB，空闲系统内存 10.5 GiB，低于历史启动预算 `22gb`。D 盘剩余 81.5 GiB，E 盘剩余 439 GiB。C 盘的 Tela 文本编码缓存约占 13.9 GiB。建议启动前显示可用内存与三盘空间，资源紧张时提示释放其他应用占用或选择经过验证的低内存配置。保留已跑通的默认预算。

`D:\tela-spill\run_65992_0_172230499299000` 下发现 `shard_0.spill` 与 `shard_1.spill`，共 4,271,898,624 字节，约 3.98 GiB。最后写入时间与 Ref2VA 样片结束时间接近。仅凭这次快照无法判定持续泄漏。

本机 Tela 源码 `native/src/core/spill_file.cpp` 的 `SpillSession` 构造函数会调用 `sweep_stale()`，按目录中的进程号检查旧会话。建议分别记录生成前、`/free` 后、正常停服后及下次创建 Spill 会话后的目录和大小。显存回落与磁盘清理分别验收。若仍有残留，保留退出日志、进程和目录信息排查，避免清理正在使用的文件。

## 五、回归验收与回滚

### 08 · 三机性能与稳定性验收清单

审查时在 PC3 内置 Python 环境中隔离了默认 Tela 上游，仓库原有 **32 项单元测试全部通过**。第三节的两项复现是额外的隔离检查，尚未加入测试套件。下列复选框记录整改后的验收进度。

- [ ] **自动化回归**　补充 01、02 的测试，在仓库根目录执行 `python -B -m unittest discover -s tests -q`。使用测试上游隔离真实服务，原有和新增用例全部通过。
- [ ] **启动与切换**　验证三种运行模式的就绪状态。在队列非空、启动超时和释放失败时，脚本应报告原因并保护正在运行的任务。
- [ ] **跨引擎切换**　同一 ComfyUI 队列依次提交原生 FL2VA、Tela Ref2VA、Tela FL2VA、原生 Ref2VA。核对每条的输出、模型、交接日志和显存变化。Tela 两个模型间切换时保持进程不变。
- [ ] **失败恢复**　分别模拟原生任务失败和 Tela 任务中断，确认下一条任务能恢复，或在显存未释放时明确报错。PC1 另测 LLM 排队、交接和恢复，检查租约无残留。
- [ ] **同条件基准**　固定输入、模型、种子、分辨率、帧数及 14 步采样参数，分开记录冷启动和热运行。比较原生与 Tela 端到端耗时，检查人物一致性和音画同步。
- [ ] **PC3 连续长片**　按[原计划验收条件](TELA_H3_DEPLOY_PLAN.md#L168)连续生成 5 条 124 帧视频，记录每条耗时、峰值显存、系统内存及结束后显存。要求全部成功、无 OOM，正常停服后无本批新增 `.spill` 残留。若仅下次会话回收，单独记录差异。
- [ ] **云端模板**　分别验证默认域名配置和可选 IP 配置，保存 `nginx -t` 结果。

每项验收记录节点、时间、仓库提交、实际加载的 Hook 和引擎版本、测试参数、日志或产物位置。复测通过后更新第一节对应条目。

### 回滚步骤

1. 变更前保留上一版 Hook、服务模板和启动参数。若出现任务不执行、租约持续占用或显存未能释放，暂停新任务，核实现有队列和运行中请求，保留失败日志。
2. PC2、PC3 恢复原有节点加载配置。确认没有在途推理后停止 Tela，重启 ComfyUI，切回原生工作流。若使用部署记录中的业务开关，将 `DRAMA_COMFYUI_USE_TELA` 恢复为 `false`，按业务端配置加载方式使其生效。保留共享模型和输出文件。
3. PC1 按 [README 的仲裁协议升级说明](README.md#升级到仲裁协议-v2) 成套恢复兼容的仲裁器、网关与 Hook。确认 `/gpu_arbiter/state` 返回实例，`/arbiter/status` 中 `awaiting_sync=false`，并核实 GPU 状态。
4. 先在单节点提交一条原生工作流，确认输出、任务历史与显存状态正常，再恢复该节点派单。

## 第二轮复核

2026-12-17，比较 `d49584b` 与 `36d05c9`。PC3 隔离测试通过 40/40 项，其中新增独立 Hook 入口测试 4 项、仲裁 Hook 异常收尾测试 4 项。PowerShell 5.1、当前 PowerShell 和 Bash 语法检查通过。后续提交 `1013a4c` 为 PowerShell 5.1 脚本补充 UTF-8 BOM。以下测试结果来自第二轮复核，未在 PC1、PC2 或云端执行。

### 第一轮问题逐项复核

| 原编号 | 仓库或 PC3 已核实的变化 | 仍需在目标机器完成 |
| --- | --- | --- |
| 01 | 独立 Hook 优先包装 `execute_async`，同步和异步入口回归通过 | PC2 核对实际导入路径和版本，重启后确认每条任务仅执行一次 |
| 02 | PC1 仲裁 Hook 已将预交接纳入 `finally`；失败、取消和队列有后续任务时均测试了租约收尾 | PC1 更新实际安装副本，核实 `PromptRun` 兼容性及 LLM 恢复，见 R2-07 |
| 03 | PC3 两个 Junction 均存在；独立 Hook 已指向本仓库 | 最近一次启动日志早于本次修改。待重启确认加载、双向切换和中断恢复 |
| 04 | 已增加 Windows 配置、自检、启动和切换脚本；安装与下载脚本已改用共享配置 | PC3 先处理 R2-01，再验收启停、就绪检查和进程归属 |
| 05 | Linux 脚本增加队列检查、就绪轮询和错误退出 | PC1、PC2 更新实际脚本，继续修复 R2-02、03、06、08 |
| 06 | 默认 Nginx 模板已拆出 IP 证书配置 | 云端核对生效配置；默认与可选模板分别执行 `nginx -t`，见 R2-09 |
| 07 | PC3 自检正确报告空闲内存 10.95 GiB，低于 14 GiB 告警线；仍有 2 个文件共 3.98 GiB | 按第一轮 07 分阶段观察，不将 `/free` 成功记作磁盘已清理 |
| 08 | 单测和隔离复现有记录；PC3 两个接口检查时均未监听 | 仍需实机执行第五节清单，含 PC3 连续 5 条 124 帧测试 |

### 第二轮新增问题与修改要求

以下各项均待修复或验证。编号使用 `R2-` 前缀，避免与第一轮 01–08 混淆。优先修复 R2-01；在 R2-02 至 R2-06 验收前，暂停无人值守切换。测试脚本时使用虚拟进程和模拟服务，避免中断真实任务。

#### R2-01 · P0 · Windows 停服可能误杀无关进程

[switch_engine.ps1](scripts/switch_engine.ps1#L112) 按进程名和命令行片段匹配，再强制停止所有匹配进程。隔离测试中，其他项目的 `python.exe D:\unrelated\main.py` 和监听 `8900` 的另一套 Tela 均被选中。修复前不要在 PC3 执行 `tela` 或 `comfyui` 独占切换。

启动时记录 PID、启动时间、可执行文件路径和配置端口。停止前重新核对端口归属与进程身份。遇到 PID 复用、身份不清或多个候选时中止，`-Force` 也不应绕过身份检查。先请求正常退出，等待超时后才考虑对已确认的实例强制停止。验收时同时放入同名程序、其他端口、过期 PID 和目标实例，只有目标实例可被选中。

#### R2-02 · P1 · 两平台漏判 Tela 在途任务

[Windows 状态解析](scripts/pc3_common.ps1#L159) 和 [Linux 状态解析](scripts/switch_engine.sh#L126) 查询 `busy`、`active_jobs`、`in_flight`、`running`。Tela v0.5.21 的 `native/apps/tela/serve/routes.cpp` 中，`handle_health` 返回 `jobs_queued` 和 `jobs_in_progress`。按实际结构模拟响应时，两端均曾将忙碌服务判为 `READY`。直连 Tela 的任务未必出现在 ComfyUI 队列中。

两端都要读取并校验这两个非负整数。任一大于零即为 `BUSY`。只在两者为零且 `ready` 为布尔值 `true` 时判定空闲就绪。加入下列回归用例：

| `/health` 模拟响应 | 期望 | 默认动作 |
| --- | --- | --- |
| `{"ready":true,"jobs_queued":0,"jobs_in_progress":1}` | `BUSY` | 拒绝释放或停服 |
| `{"ready":true,"jobs_queued":2,"jobs_in_progress":0}` | `BUSY` | 保护排队任务 |
| `{"ready":false,"jobs_queued":0,"jobs_in_progress":0}` | `STARTING` | 等待就绪，超时返回非零 |
| `{"ready":true,"jobs_queued":0,"jobs_in_progress":0}` | `READY` | 继续检查其他引擎和仲裁器 |
| 请求超时、HTTP 500、缺字段或类型错误 | `ERROR` | 保留现场并报告原因 |

#### R2-03 · P1 · 探测失败时仍可能执行切换

[PC3 探测函数](scripts/pc3_common.ps1#L121) 将两端的模拟超时都判为 `STOPPED`。[Windows 空闲检查](scripts/switch_engine.ps1#L68) 和 [Linux 停服前检查](scripts/switch_engine.sh#L215) 对 Tela 只拦截 `BUSY`，无法证明空闲时也可能继续。

仅在已确认目标进程或服务不在运行、接口也未监听时报告 `STOPPED`。启动中应等待，异常应停止操作。模拟超时、HTTP 500、空响应和服务仍在启动，确认不会重复启动、释放显存或停止现有进程。

#### R2-04 · P1 · Tela 释放失败后仍进入下一次推理

模拟 `POST /free` 返回 500，[独立 Hook](comfyui_hook/tela_vram_handoff/__init__.py#L57) 和 [仲裁 Hook](comfyui_hook/gpu_arbiter_hook/__init__.py#L50) 都继续调用了原生执行器。[仲裁器切回 LLM](arbiter.py#L200) 也采用尽力释放策略，需同步调整。

明确区分纯原生模式和共存模式。前者确认 Tela 未运行后可放行；后者遇到超时或 500 时限次重试，仍失败则报告交接失败，跳过本次渲染或 LLM 授权。结合 R2-05、07 处理任务收尾。验收首次失败后恢复、连续失败、超时和纯原生四种情形，检查失败时原执行器调用次数为零，恢复后可继续工作。

#### R2-05 · P1 · 独立 Hook 的卸载异常可能终止工作线程

模拟卸载异常时，错误从[独立 Hook 的预交接](comfyui_hook/tela_vram_handoff/__init__.py#L126) 向外抛出。PC3 ComfyUI 0.30.2 的 `main.py:372` 直接调用 `e.execute()`，之后才执行 `q.task_done()`。这条异常路径可能留下在线的 HTTP 接口和停止消费任务的工作线程。

捕获预交接异常，按当前执行器接口为本次任务清空旧输出、记录失败状态和错误消息，让工作线程完成队列收尾。对同步和异步入口都连续提交两条模拟任务：第一条卸载失败，第二条恢复正常。核对第一条历史无旧输出、第二条正常完成、队列归零。

#### R2-06 · P1 · 双引擎冷启动顺序不可靠

[Linux `both`](scripts/switch_engine.sh#L399) 在等待 ComfyUI 就绪前先读 `/queue`。模拟 systemd 已 active、HTTP 尚未就绪时，脚本提前退出。[Windows `both`](scripts/switch_engine.ps1#L132) 则可能先启动 Tela，随后才发现已有 ComfyUI 任务。

先暂停派单并检查已运行的服务和 PC1 仲裁状态。确认空闲后按需启动 Tela，等待 `ready=true`，复查队列并停放显存。再按需启动 ComfyUI，等待 `/system_stats` 和 `/queue` 可用，最后验证节点和 Hook。测试两端全停、单端已运行、已有任务和启动超时。已有任务时不得先行启动另一引擎。

#### R2-07 · PC1 部署前核对失败任务接口

[失败任务构造函数](comfyui_hook/gpu_arbiter_hook/__init__.py#L150) 使用 `execution.PromptRun` 和带 `run` 参数的 `add_message`。PC3 的 0.30.2 没有该类，模拟此接口时发生 `AttributeError`，租约已收尾。PC3 使用独立 Hook；PC1 是否受影响取决于实际版本。

PC1 先检查本机 `execution.py` 中的 `PromptRun`、`add_message` 及工作线程如何读取执行结果。若由执行器保存状态，按该版本更新 `success`、`history_result`、`status_messages` 并使用对应的消息签名。以与实机相同的接口模拟申请失败和预卸载失败，确认失败历史正确且下一条任务可运行。

#### R2-08 · 共存就绪条件与手动释放保护

[PC3 启动脚本](scripts/start_comfyui_pc3.ps1#L43) 在薄节点校验失败后仍返回成功。`both` 模式应确认 `TelaVideoRender`、`TelaFreeVRAM` 和对应 Hook 已加载，缺失时返回非零并保持暂停派单。纯原生模式可单独判断。已运行的 ComfyUI 也要复核。

[Windows `free`](scripts/switch_engine.ps1#L148) 与 [Linux `free`](scripts/switch_engine.sh#L409) 均应复用空闲检查。PC1 还要核对仲裁器是否正在交接。ComfyUI 的 `/free` 返回 200 仅表示工作线程收到了释放标志；应等到卸载完成或显存回落后再报告成功。用脚本测试覆盖繁忙时不发请求、释放超时和节点缺失。

#### R2-09 · 云端可选模板缺少上传步骤

[云端指南第 2 步](cloud-deploy/DEPLOY_CLOUD.md#L20) 没有上传[附录二](cloud-deploy/DEPLOY_CLOUD.md#L160) 所用的 `nginx-zuotech-ip.conf.example`。仅在需要 IP 入口时，将[可选模板](cloud-deploy/nginx-zuotech-ip.conf.example) 一并上传至云端 `/tmp/nginx-zuotech-ip.conf.example`，核对文件及独立证书后再启用。只用域名时保留默认模板即可。

## 按节点更新与验收

以下清单供远端维护人员执行。先核对本机实际路径、当前提交和本地改动，保留已知可用的 Hook、服务配置及启动参数。逐台暂停派单，确认运行中和等待中的任务均已清空；PC1 还需确认没有在途 LLM 请求。同步经审核的目标版本，确认包含 `36d05c9` 的修复或等效改动。**第一轮修复提交不包含第二轮待修项。**

### PC1：更新安装副本并同步仲裁服务

1. 按[PC1 记录](TELA_PC1_DEPLOY_LOG.md#L74)核对部署。此节点历史上把 Hook **复制**到 `$HOME/workplace/Comfyui/ComfyUI/custom_nodes/gpu_arbiter_hook/__init__.py`。更新仓库后，比较该文件与仓库 `comfyui_hook/gpu_arbiter_hook/__init__.py` 的内容，先保留现场差异，再同步安装副本。先通过 R2-07 兼容性检查。
2. 在仓库根目录使用节点虚拟环境运行 `python -B -m unittest discover -s tests -q`。按 [README 的协议升级顺序](README.md#升级到仲裁协议-v2) 暂停网关与 ComfyUI、更新 Hook、重启 `gpu-arbiter.service`、启动 `comfyui.service`。核对 `~/.local/bin/switch-engine` 指向更新后的 `scripts/switch_engine.sh`。
3. 核实 `/gpu_arbiter/state` 的 `instance` 与 `/arbiter/status` 的 `awaiting_sync=false`。受控验证原生、Tela、LLM 轮转和第一轮 02 的失败恢复。核对服务加载时间和日志，恢复网关后再恢复派单。

### PC2：核对软链接、白名单及重启后的导入日志

1. 按[PC2 记录](TELA_PC2_DEPLOY_LOG.md#L61)核对 `/media/zuo/nvme0n1p7/workplace/ComfyUI/ComfyUI-Ubuntu/data/custom_nodes/`。`tela_vram_handoff` 应指向更新后仓库的 `comfyui_hook/tela_vram_handoff`，`tela-comfyui` 保持指向 Tela 薄节点。若实际为复制目录，先备份并比对副本。检查 `start.sh` 的白名单包含两者。
2. 核对 `~/.local/bin/switch-engine` 的实际目标。用节点 Python 在仓库根目录执行 `python -B -m unittest discover -s tests -p 'test_tela_vram_handoff.py' -v`。软链接指向新源码后仍需重启 `comfyui-local.service`，再从本次启动日志确认只包装了一个匹配的执行入口。
3. 验证第五节的四路切换、R2-05 的失败后继续执行，以及 R2-02、03、06、08 的脚本行为。没有完整仲裁服务的节点只加载独立 Hook。

### PC3 与云端

- **PC3**：先以 `scripts/doctor_pc3.ps1` 核对路径和资源。R2-01 通过前不使用独占切换。重启后核对独立 Hook 导入日志，完成第五节双向切换、长片与 Spill 验收。历史样片不能证明新 Hook 已加载。
- **云端**：备份当前生效的站点配置，核对是否已有 IP 入口在用。按第一轮 06 和 R2-09 选择模板，保留现有业务所需入口。`nginx -t` 成功后再重载，并验证原有业务入口；失败时恢复上一版配置。

### 实机验收回填

每台机器单独更新状态。只有实际加载版本、服务日志和验收结果齐全后才标记通过。失败时按第五节回滚，并追加失败原因及复测记录，保留原问题说明。

| 节点 | 当前状态 | 目标提交 / 实际加载文件或链接 | 重启或重载时间 | 验收结果与证据 |
| --- | --- | --- | --- | --- |
| PC1 | 已部署并完成基础联调，待渲染实测 | `91b4031` + `switch_engine.sh` `activating`/孤儿端口加固；已同步 `gpu_arbiter_hook/__init__.py` 副本，`~/.local/bin/switch-engine` 软链指向仓库 | 2026-12-17 17:12–17:13 | 52/52 单测通过；R2-07 已核实本机 `execution.py` 具备 `PromptRun`；`/gpu_arbiter/state` 返回 `instance`、`/arbiter/status` `awaiting_sync=false`、`switch-engine both/free` 校验薄节点、Hook 及同步卸载确认通过；待补做四路切换及 LLM 轮转渲染实测 |
| PC2 | 已部署并完成四路切换与失败恢复实机验收 | `da9fe7e` + ComfyUI 0.48.2 异步工作循环 `on_change` 唤醒修复；`data/custom_nodes/tela_vram_handoff`、`tela-comfyui` 及 `~/.local/bin/switch-engine` 软链指向仓库，`start.sh` 白名单已含两者 | 2026-12-17 17:31 | 53/53 单测通过（新增 0.48.2 `prompt_worker_loop` 回归）；核实本机 ComfyUI 0.48.2 具备 `PromptRun` 与异步 `execute_async`，重启日志确认仅包装 `execute_async` 且注册 `/tela_vram_handoff/state`、`/free`（`sync_free_supported=true`）；`switch-engine both/free` 校验通过；零重启四路实测通过（原生 FL2VA 70.12s/7569MiB 且渲染中 `/free` 返回 409 → Tela Ref2VA 33.04s/5994MiB → Tela FL2VA 35.04s/5995MiB → 原生 Ref2VA 69.10s/7413MiB，双服务 PID 全程未变，产物位于 `data/output/verify_v3/`）；失败恢复实测通过（原生中途 `/interrupt` 后状态归位 `idle` → 无 `TelaFreeVRAM` 的 Tela 渲染后显存驻留 5917MiB → 原生任务由 Hook 自动停放 Tela 显存后 68.18s 成功完成，空闲 `/free` 返回 200 且显存回落至 923MiB） |
| PC3 | 已核对安装，待运行验收 | Junction 指向本仓库，进程加载版本待核 | 待填 | 自检已运行，渲染与清理待验收 |
| 云端 | 待远端部署 | 待填 | 待填 | 待验证实际启用的模板和业务入口 |

## 第三轮复核

2026-12-17，比较 `56f7f39` 与 `712a0cd`。PC3 使用内置 Python 隔离运行仓库单测，**46/46 通过**（上轮 40 项，本轮新增 6 项）。Bash 语法检查通过。脚本行为另用模拟响应、虚拟进程和内存中的 JSON 记录验证。未启停真实引擎、提交渲染任务或登录远端。以下结论限于该提交；PC1、PC2 和云端是否已加载新版本仍需逐机确认。

### 第二轮问题逐项复核

| 原编号 | `712a0cd` 上的复核结果 | 剩余工作 |
| --- | --- | --- |
| R2-01 | 部分修复：增加 PID、启动时间、路径、监听端口和停止前复核 | PC3 仍有时间误判和带空格路径误认，见 R3-02、03 |
| R2-02 | 已修复：Windows、Linux 均正确识别 `jobs_in_progress`、空闲和缺字段；Windows 另测排队及加载中 | 将模拟样例纳入双平台脚本回归测试 |
| R2-03 | 部分修复：引擎探测异常与启动中状态已受保护 | PC1 仲裁器异常响应仍能放行，见 R3-04 |
| R2-04 | 已修复原复现路径：`/free` 持续返回 500 时，Hook 阻断原生推理，仲裁器拒绝向 LLM 授权 | 实机验证服务恢复后可继续派单 |
| R2-05 | 已修复原复现路径：同步和异步入口均能记录预卸载失败并继续处理后续任务 | PC2、PC3 核对真实队列、错误历史及下一条输出 |
| R2-06 | 已调整 `both` 的预检查和启动顺序 | 逐机验证全停冷启动、单端运行和已有任务三种情况 |
| R2-07 | 已兼容 `PromptRun` 与 0.30.2 执行器实例属性两种失败接口 | PC1 核实实装版本及失败后的租约收尾 |
| R2-08 | 部分修复：增加薄节点检查，手动释放前检查空闲 | 仍缺 Hook 运行证据和卸载完成确认，见 R3-05、06 |
| R2-09 | [云端指南第 2 步](cloud-deploy/DEPLOY_CLOUD.md#L23)已补可选 IP 模板上传命令 | 云端按实际启用的模板执行 `nginx -t`，通过后重载并验收 |

### 第三轮新增问题与处理办法

以下 6 项均为第三轮发现的**待整改项**。Python 单测未覆盖 PowerShell 文件编码、运行记录往返、进程归属和 Bash 仲裁判断；这些场景需另做脚本测试。

#### R3-01 · P0 · Windows PowerShell 5.1 无法解析五个脚本

PC3 的 Windows PowerShell `5.1.26100.10248` 按文件默认编码解析时出现下表错误。五个文件均以 `23-20-50` 开头，缺少 `1013a4c` 曾补齐的 UTF-8 BOM。显式按 UTF-8 解码后，同一解析器对五个文件均报告 0 个错误。共享脚本解析失败也会影响引用它的其他入口。

| `scripts/` 下的文件 | `ParseFile` 错误数 |
| --- | ---: |
| `doctor_pc3.ps1` | 7 |
| `pc3_common.ps1` | 28 |
| `start_comfyui_pc3.ps1` | 5 |
| `start_tela_serve.ps1` | 10 |
| `switch_engine.ps1` | 6 |

**修复与验收：** 恢复这五个脚本的 UTF-8 BOM（`EF-BB-BF`），在 `.editorconfig` 为 `*.ps1` 指定 `charset = utf-8-bom`。分别使用 `powershell.exe` 5.1 和 `pwsh` 7 对磁盘原文件调用 `Parser.ParseFile`，要求零语法错误。测试时不要先显式转码，否则会掩盖本次回归。

#### R3-02 · P0 · PowerShell 7 将同一进程误判为 PID 复用

[保存记录](scripts/pc3_common.ps1#L162)时写入 ISO 8601 时间，[核对启动时间](scripts/pc3_common.ps1#L310)时直接将反序列化的值转成字符串。PC3 PowerShell 7.7.0 中，`2026-12-17T00:15:10.1234567Z` 经 `ConvertFrom-Json` 变为 `System.DateTime`，再转成字符串得到 `12/17/2026 00:15:10`。模拟实例的 PID、启动时间、路径和端口均正确，仍返回 `AMBIGUOUS`，可能导致后台启动轮询超时或拒绝停服。

**修复与验收：** 新记录用 `Int64` 保存 UTC Ticks，比较双方的 UTC Ticks。旧记录兼容 ISO 8601 字符串和已解析的 `DateTime`；无法可靠解析时保持拒绝操作。用两个 PowerShell 版本分别保存、重读并交叉验证：同一实例返回 `OWNED`，相同 PID 但启动时间不同返回 `AMBIGUOUS`。不得通过跳过时间检查来消除误报。

#### R3-03 · P1 · 含空格的其他项目路径可能被认作 ComfyUI

[进程匹配函数](scripts/pc3_common.ps1#L249)只在正则成功提取绝对路径时比较 `ComfyMainPy`。模拟其他项目复用整合包 Python、占用 8188 且没有有效运行记录，命令行 `python.exe "D:\Other App\main.py" --port 8188` 被判为 `OWNED`。切换时可能停止错误实例。

**修复与验收：** 启动时传递正确引用的 `ComfyMainPy` 绝对路径，按 Windows 参数规则取出脚本参数，规范化后比对完整路径。脚本路径不可确认且无可信运行记录时返回 `AMBIGUOUS`。用虚拟进程覆盖正确路径含空格、其他目录同名文件、无记录的相对路径及 PID 复用。只允许对确认归属的实例停服，`-Force` 也要保留身份校验。

#### R3-04 · P1 · PC1 Linux 仲裁异常仍被判为空闲

[check_arbiter_idle](scripts/switch_engine.sh#L194) 已检查活动请求和交接，但隔离测试中 `owner=comfy_error` 且 `comfy_has_models=true`、`awaiting_sync=true`、空对象 `{}` 均被放行。此时 GPU 可能还有驻留模型，或仲裁器尚未完成同步。

**修复与验收：** 在部署仲裁器的节点上，按 [status_dict](arbiter.py#L106) 校验必需字段、类型及合法状态。对 `comfy_error`、`awaiting_sync`、`awaiting_ack`、交接未完成和响应不完整返回非零，禁止 `--force` 绕过。模拟上述响应并确认没有启动、停止或释放调用；再验证合法空闲响应可通过。PC2 没有部署仲裁器时仍走独立模式。

#### R3-05 · P1 · 共存检查没有证明当前进程已加载 Hook

[Windows](scripts/pc3_common.ps1#L493) 检查 Hook 文件存在和两个薄节点的 `/object_info`；[Linux](scripts/switch_engine.sh#L369) 只检查薄节点。即使 Hook 导入失败、被白名单排除或更新后尚未重启，检查仍可能通过。PC3 最近的启动日志早于新版 Hook，不能作为本轮加载证据。

**修复与验收：** PC1 复用 `/gpu_arbiter/state` 并核对仲裁同步状态。PC2、PC3 建议由独立 Hook 提供只读运行状态，报告当前进程是否成功包装执行器、包装入口及版本。新启动和已运行两种情况下，`both` 均需同时确认薄节点和 Hook。模拟仅有文件、薄节点正常但 Hook 未加载、旧进程仍在运行等情形，均应拒绝报告共存就绪。

#### R3-06 · P1 · 队列空闲不能证明显存释放完成

[Windows](scripts/switch_engine.ps1#L93) 等待 500 毫秒，[Linux](scripts/switch_engine.sh#L330) 等待 1 秒，随后按接口可用和队列为空报告释放成功。PC3 的 ComfyUI `server.py:1198` 只设置释放标志，`main.py:400` 的工作线程稍后才执行卸载。队列在卸载前就可能为空。

**修复与验收：** 区分“请求已接收”和“卸载已完成”。优先等待与本次请求对应的工作线程确认；如需用显存变化辅助判断，按节点记录空闲基线并设置超时。模拟 HTTP 200、队列为空但卸载延迟，确认脚本在收到完成证据前不会报成功；持续无确认时返回非零并阻止下一次重型推理。

### 第三轮逐机验收清单

请沿用[实机验收回填](#实机验收回填)记录每台机器实际加载的提交、重启时间、测试证据及未通过项。保留前两轮步骤，优先将以下检查加入 PowerShell 和 Bash 自动化测试，再安排实机切换。

- [ ] **PC3**：先通过 R3-01、02 的双版本测试和 R3-03 的虚拟进程测试，再验证共存启动、Hook 加载、显存释放及第一轮 08 的连续长片。通过前暂停无人值守切换。
- [ ] **PC1**：同步仲裁 Hook 安装副本和切换脚本，验证 R3-04、05、06，再验证 LLM、原生 ComfyUI、Tela 轮转以及失败后的租约恢复。
- [ ] **PC2**：核对软链接、白名单和服务加载版本，验证 R3-05、06 及原生与 Tela 双向切换。
- [ ] **云端**：按 R2-09 核对实际模板与证书，记录 `nginx -t`、重载结果和业务入口验证结果。

## 第四轮复核

2026-12-17，审查基线为 `d25771f`，另检查其上尚未提交的工作区修改。**不要把这些修改视为远端已部署版本。** 本地运行仓库 Python 单测 **47/47 通过**（新增独立 Hook 路由用例）。`tests/test_pc3_scripts.ps1` 在 Windows PowerShell 5.1.26100.10248 和 PowerShell 7.7.0 下均通过；Bash 语法检查通过。此外使用内存模拟验证了 UTC Ticks 保存与重读、完整命令行归属、Linux 仲裁响应矩阵和并发卸载。没有启动真实 ComfyUI、Tela 或 GPU 渲染，PC1、PC2、云端仍待部署验收。

### 第三轮问题复核

| 原编号 | 工作区上的核实结果 | 尚需完成 |
| --- | --- | --- |
| R3-01 | 已修复：目标 PowerShell 文件恢复 UTF-8 BOM；双版本磁盘解析均零错误 | 提交改动，按新增脚本测试保留此约束 |
| R3-02 | 已修复：记录优先保存 UTC Ticks，兼容旧 ISO 字符串和 DateTime；两个版本经 JSON 往返后能识别归属正确的实例 | PC3 重启后确认启动轮询和停服使用实际记录 |
| R3-03 | 已修复原场景：后台启动使用完整脚本路径，带空格的其他路径被拒；相对路径需要匹配的可信记录 | 真实启动后检查进程记录与目标匹配，再验收停止 |
| R3-04 | 已修复：响应不完整、`comfy_error`、交接和未同步状态返回错误；`--force` 只覆盖明确的 `BUSY` | PC1 更新脚本后按响应矩阵验收 |
| R3-05 | 已实现：独立 Hook 注册 `/tela_vram_handoff/state`，启动检查还验证 `/object_info`；隔离接口测试确认返回包装入口 | PC2、PC3 更新并重启，验证实机进程已加载该端点；PC1 核对 `/gpu_arbiter/state` |
| R3-06 | 部分修复：空闲路径通过同步端点及 GPU 模型残留检查确认卸载，不再只等固定时间看队列 | 新增端点在生效前仍存在 R4-01 的并发风险，见下 |

### R4-01 · P1 · 同步卸载端点可与正在执行的推理并发

[独立 Hook 的 `/free` 路由](comfyui_hook/tela_vram_handoff/__init__.py#L331) 直接在新的工作线程调用 `_unload_comfy()`，没有检查当前执行状态，也没有与[提交任务的包装器](comfyui_hook/tela_vram_handoff/__init__.py#L208)互斥。脚本虽先查队列为空，但检查与 POST 不是原子操作，队列空闲后仍可能立即接到新任务；直接调用该端点的客户端也可在渲染中触发释放。

隔离复现保留一个已进入原执行器的异步任务，在它暂停期间调用 `/tela_vram_handoff/free`。结果为：

```text
unload during active prompt: 200 True
calls at response: ['unload']
after prompt: ['unload', 'render done']
```

端点报告卸载完成后，原推理仍继续执行。此时真实模型可从其他线程被释放，存在打断任务或显存状态不一致的风险。对比现有实现，原生 ComfyUI `/free` 让工作线程通过队列标志处理释放，[PC1 的同步释放](comfyui_hook/gpu_arbiter_hook/__init__.py#L125)也在执行器所属事件循环上调度，并拒绝忙碌或租约不匹配的请求；独立 Hook 尚未具备相同保护。

**修复要求：**

1. 与任务执行共享“空闲、运行中、卸载中”状态和串行保护。推理运行期间拒绝同步卸载并返回明确的冲突状态；两个卸载请求也不能重叠。只有确认空闲且没有新任务被放行后，才能进入卸载阶段。
2. 在 ComfyUI 执行器所属的工作线程/事件循环执行模型管理操作，避免直接从 HTTP 线程操作非线程安全的模型列表和卸载流程。若执行器没有安全的调度入口，应明确不提供同步卸载能力，让切换预检失败。
3. 保留 GPU 模型残留复核，成功响应必须对应本次已完成的卸载，而非仅表示请求已排队。启动和切换脚本仍需配合暂停派单，并在失败时保持引擎停用或维持原模式。
4. 增加并发回归：暂停一条正在执行的任务后调用 `/free`，要求拒绝且不调用卸载；等待任务结束再调用时成功；同时提交卸载与新任务时只能按确定顺序执行。实机在 PC2 或 PC3 重新加载后，验证渲染中拒绝、空闲释放和释放后下一条任务可执行。

### 本轮处理建议

先修复 R4-01，补齐上述并发回归，再把本轮工作区修改纳入同一个明确提交。保留已通过的 R3 测试。远端仍执行[按节点更新与验收](#按节点更新与验收)：PC1 同步 Hook 安装副本及服务，PC2 确认软链接和白名单并重启，PC3 更新后重启并验收，云端分别验证实际使用的模板。三台机器的实机验收表和未完成任务继续保留，待重启、测试和证据齐全后逐项更新。

## 第五轮复核

2026-12-17，审查基线为 `a8ab38d`，并检查其上尚未提交的工作区修改。**下列测试结果对应当前工作区，不是已提交或已部署版本。** 仓库 Python 单测 **48/48 通过**；Windows PowerShell 5.1 和 7.7 的脚本回归测试通过；Bash 语法检查通过。另用隔离执行器复现取消场景，未操作真实模型或服务。

### R4-01 的原场景复核

| 检查 | 当前结果 |
| --- | --- |
| 推理中调用同步卸载 | 状态为 `running` 时返回 HTTP 409，不调用 `_unload_comfy()` |
| 重叠卸载 | 状态为 `unloading` 时拒绝第二个请求 |
| 空闲卸载线程 | 在工作线程调用 `get_flags` 的路径中，模型卸载在该工作线程执行；没有安全调度入口时返回 503 |
| 与后续任务排序 | 现有回归验证卸载结束前新任务进入等待，卸载结束后才运行 |

现有 ComfyUI `PromptQueue.set_flag()` 会通知 `not_empty` 条件变量，而 `get()` 因超时参数在有通知、队列为空时返回 `None`，工作线程随后调用 `get_flags()`。因此路径 A 的唤醒机制与本机 0.30.2 的队列实现相容。上述结果解决原先“渲染中直接卸载”的复现，不代表以下取消时序也安全。

### R5-01 · P1 · 等待执行态的任务被取消后会永久占用状态

[异步准入函数](comfyui_hook/tela_vram_handoff/__init__.py#L196) 通过 `await asyncio.to_thread(_enter_running_sync)` 等待状态为 `idle`，并在后台线程中把状态改为 `running`。两个异步包装器在 `await` 之后才进入自己的 `try/finally`；`_leave_running()` 因此只保护后续渲染，没有保护获取执行权的等待过程。

当任务等待准入时被取消，协程可以立即抛出 `CancelledError`，但 `to_thread` 中的等待线程仍会继续。状态随后回到 `idle` 时，遗留线程会取得执行权并改写为 `running`，却没有任何存活的任务持有该状态，也不会调用收尾。隔离复现先保持 `unloading`，启动任务后取消它，再释放状态：

```text
outer task cancelled before state release
phase after cancelled admission: running original executor calls: []
next task completed: False original executor calls: []
```

原执行器一次都没有进入，状态却为 `running`；下一条任务不能完成。此后 `/tela_vram_handoff/free` 会把 `running` 当作忙碌拒绝，清理和后续切换也无法正常推进，直到重启服务。触发条件包括任务在等待另一执行或卸载时被取消，例如超时取消、客户端取消或服务关闭时的任务撤销。当前测试覆盖了预交接期间的取消和正常并发，但没有覆盖等待准入阶段的取消。

**修复与验收：**

1. 准入获取和取消收尾必须作为一个可撤销操作处理。若等待方已取消，未获得所有权的后台操作不得稍后继续取得执行权；若后台线程已经取得所有权，取消路径必须可靠释放它。不能只在现有 `await` 外再包一层 `finally`，因为取消时后台线程可能尚未完成准入。
2. 可以用异步侧单线程锁管理异步准入，或为每次准入设置取消令牌，并在线程取得状态锁后核对令牌。同步入口与工作线程卸载仍须使用同一互斥协议，避免只修异步路径而破坏跨线程安全。
3. 增加确定性取消测试：分别覆盖“取消发生在取得所有权前”“后台线程已取得所有权但主协程尚未返回”“取消时另一卸载仍在执行”。取消后恢复空闲状态，确认没有迟到的后台线程重新置为 `running`，`/free` 可成功，后续两条任务均能执行。原有 R4-01 推理拒绝、并发释放和排序测试必须继续通过。

### 本轮处理建议

先修复 R5-01，再补充上述取消回归，并将本轮改动与新增脚本测试一并提交。远端尚未部署这些修复，继续使用[按节点更新与验收](#按节点更新与验收)清单；PC1 更新 Hook 安装副本，PC2、PC3 更新软链接目标和运行代码后重启并验证实际加载版本。实机验收前保留暂停无人值守切换的建议，勿把本轮隔离测试通过等同于 GPU 生产验收。

## 第六轮复核

2026-12-17，基于 `9c06e3e` 及当前未提交工作区继续复查。仓库 Python 单测 **49/49 通过**，包含新增 R5-01 回归；Windows PowerShell 5.1、7.7 的脚本测试和 Bash 语法检查继续通过。以下新增结果来自隔离路由处理协程，不涉及真实推理任务或 GPU，也不代表修改已经提交或部署到远端。

### R5-01 复核

[准入实现](comfyui_hook/tela_vram_handoff/__init__.py#L187) 引入每次任务独立的票证。等待线程与取消路径在同一状态锁下分别检查取消标记、记录已取得状态和归还状态；异步包装器改为取得票证后才进入受 `finally` 保护的渲染区。取消发生在等待期间时，迟到线程会看到取消标记而不再取得状态；已在后台取得状态时，取消路径会归还该票证对应的状态。

现有 `test_r5_01_cancel_during_admission_does_not_leak_running_state` 覆盖等待卸载时取消、后台已取得状态但协程被取消，以及恢复后的卸载和连续两条任务。原复现修正为等待卸载期间取消并释放卸载后，状态为 `idle`，原执行器调用次数为零；后续任务可正常进入。因此 R5-01 的原问题已修复。

### R6-01 · P2 · 取消卸载请求时提前释放状态，迟到的卸载仍会执行

[卸载执行函数](comfyui_hook/tela_vram_handoff/__init__.py#L431) 在路径 A 登记 `_pending_unload` 并设置队列标志，然后通过 `await asyncio.to_thread(done.wait, ...)` 等待工作线程。它没有处理协程取消；[路由的 `finally`](comfyui_hook/tela_vram_handoff/__init__.py#L571) 又直接把 `unloading` 设回 `idle`。取消不会撤销已登记请求，因此状态机认为可以接纳新任务，而队列钩子随后仍会运行原本已取消的模型卸载。

隔离测试直接取消 `/tela_vram_handoff/free` 的处理协程，尚未让模拟工作线程消费标志。结果为：

```text
server handler cancelled
after handler cancel: phase= idle pending request= True
new task admitted: new-task phase= idle
late unload calls: [('render', 'new-task'), ('unload', None)]
```

即新任务在卸载状态已释放后进入原执行器，已取消请求的卸载仍留在队列钩子中，之后被调用。正常单工作线程下，残留卸载通常在工作线程下次 `get_flags()` 时执行，可能与任务完成顺序错开；若执行器由其他线程调用，或路径 B 的调度正在切换，则不再能由状态机保证推理与卸载互斥。至少会造成取消后仍发生非预期卸载，属于取消路径未收尾完整的问题。服务关闭、处理协程取消或中间件主动取消都可能触发这条路径；普通客户端断开不一定取消服务器处理协程，因此单独列为 P2，而不是已修复的 R5-01 复发。

**修复与验收要求：**

1. 取消处理协程时，不能先释放 `unloading` 再让原请求继续持有执行资格。尚未被工作线程领取的请求可在同一互斥协议下撤销；已领取或已开始卸载的请求必须由仍然存活的收尾责任方持有状态，直到确认卸载结束或失败并清除标志、唤醒等待者。可让实际卸载任务单独拥有最终复位状态的责任，HTTP 处理只等待结果。
2. 路径 A 与路径 B 都需要处理取消和超时，包括取消等待事件、取消等待跨线程 Future。清理完成前，新任务保持等待，`/free` 保持拒绝。取消响应后不应再出现该请求晚到的模型卸载，也不能遗留永远占用的 `unloading`。
3. 增加确定性测试。领取前取消：确认请求撤销、无迟到卸载且状态复位；卸载进行中取消：确认取消响应后状态仍为 `unloading`，工作线程完成后才回到 `idle`，期间新任务不能进入；竞态测试需覆盖“检查可撤销”与“工作线程开始领取”临界区。恢复后 `/free` 和连续两条任务都要成功，原有 R4-01、R5-01 测试继续通过。

### 本轮处理建议

修复 R6-01 并补齐卸载请求取消回归后，再把当前工作区修改和测试统一提交。建议将本轮作为自动切换验收前的最后一项状态机修正，并通过实机验证区分“单元测试支持”与“已部署生效”。PC1、PC2、PC3 和云端的[逐机更新步骤](#按节点更新与验收)及未完成的实机验收继续保留。

## 第七轮复核

2026-12-17，基于 `bd90a58` 及当前未提交工作区继续复查。仓库 Python 单测 **50/50 通过**，包括新增的 R6-01 用例；Windows PowerShell 5.1、7.7 和 Bash 语法检查通过。当前修改仍未提交或部署，没有启动真实推理服务。

### R6-01 复核

[卸载执行函数](comfyui_hook/tela_vram_handoff/__init__.py#L471) 现在区分请求的 `pending`、`claimed`、`cancelled`、`done` 状态。领取前取消会移除待处理请求、复位状态并让后续 `get_flags` 清掉遗留标志；工作线程领取后，取消不再提前复位，由工作线程的 `finally` 在确认结果后归还状态。路径 B 也先检查请求是否仍可撤销，再决定是否取消调度的任务。路由不再自行在 `finally` 中复位状态。

重跑上一轮复现，取消后得到：

```text
after cancel: phase= idle pending= False
new task= new-task remaining unload flag= False calls= [('render', 'new-task')]
```

已取消请求没有再次触发卸载，新任务正常执行。新增测试还覆盖了工作线程领取后取消：状态保持 `unloading`，新任务等待至工作线程完成卸载后才运行。因此 R6-01 的原问题已修复。

### R7-01 · P2 · 清理已取消请求会吞掉新的原生卸载请求

[撤销函数](comfyui_hook/tela_vram_handoff/__init__.py#L388) 在请求领取前被取消时设置全局 `_discard_stale_unload_flag`，随后 [队列钩子](comfyui_hook/tela_vram_handoff/__init__.py#L436) 删除下一次读取结果中的 `unload_models`。但这是原生 ComfyUI `/free` 与应用共用、仅按名字存放的布尔标志，无法证明读到的标志仍来自已取消的 Hook 请求。若原生客户端在取消后、工作线程下一次读取前提交 `{"unload_models": true}`，它设置的是同一个字段，清理步骤会将其一并删除。

隔离复现先取消 Hook 请求，尚未让工作线程读取，再按原生 `/free` 的接口设置 `unload_models`：

```text
stale cleanup pending: True native unload flag delivered: {}
native flag without stale cleanup: {'unload_models': True}
```

原生调用者预期工作线程收到 `unload_models=true`，实际收到空字典，调用方可能认为已经请求卸载，但模型未卸载。若同时带 `free_memory=true`，当前 ComfyUI `main.py` 的 `flags.get("unload_models", free_memory)` 回退仍可能执行卸载；仅带 `unload_models=true` 的有效请求则会丢失。在阶段切换请求紧邻已取消切换请求到达时，可能留下显存占用，进而增加后续 OOM 风险；触发窗口较短，单独列为 P2。

**修复与验收要求：**

1. 为 Hook 的卸载唤醒使用与原生公开标志分离的机制，例如独有的队列唤醒字段，并在包装器返回前只移除该私有字段；保留同一结果中所有原生 `unload_models`、`free_memory` 和其他标志。仅靠重命名全局布尔清理状态不能区分到达顺序相同的多个调用者。
2. 取消清理不得删除任何后来写入者设置的标志。路径 A 的取消、领取和原生读取仍须遵守明确顺序：取消请求只撤销自己的唤醒；原生请求无论早于还是晚于取消清理，都应按自身内容交给 `main.py` 处理。路径 B 不应受影响。
3. 增加组合回归：取消未领取的 Hook 请求后，注入仅带 `unload_models=true` 的原生请求，确认包装器返回该标志且原卸载路径被调用；再分别与 `free_memory=true`、无原生请求和新的 Hook 请求组合，检查没有旧唤醒迟到执行，也没有原生标志被吞。保留 R4-01、R5-01、R6-01 测试。

### 本轮处理建议

修复 R7-01 后把本轮源码与测试一并提交。此前的状态机和取消测试应继续通过；不要以删除或放宽断言来消除原生请求丢失。PC1、PC2、PC3 更新并重启后的实机验收仍不可省略，远端部署范围与操作见[按节点更新与验收](#按节点更新与验收)。

## 第八轮复核

2026-12-17，基于 `8ceea63` 及当前未提交工作区继续复查。仓库 Python 单测 **51/51 通过**，Windows PowerShell 5.1、7.7 的脚本测试和 Bash 语法检查通过。另用按本机 ComfyUI 队列实现建立单工作线程模型验证并发入队。所有验证均隔离运行，未启动真实推理服务。

### R7-01 复核

当前 Hook 使用独立的私有唤醒字段 `_tela_vram_handoff_wake`，不再写入原生 `unload_models`。[队列包装器](comfyui_hook/tela_vram_handoff/__init__.py#L426) 只移除这个私有字段，原样返回原生 `unload_models`、`free_memory` 等字段。取消未领取请求时也不再设置会删除共享字段的全局清理标记，只撤销自己的待处理请求并复位状态。

独立复测中，取消后队列读取得到 `{}`，不再有迟到卸载；原生单独设置 `unload_models=true` 时能完整返回该字段，与新 Hook 请求并存时两者各自生效。R7-01 原问题已修复。

### R8-01 · P2 · 新任务抢占单工作线程唤醒后，同步卸载等待至超时

真实 ComfyUI 的提示词执行与 `get_flags()` 在**同一个工作线程**中串行运行。`/free` 在[检查队列为空](comfyui_hook/tela_vram_handoff/__init__.py#L618)后只设置卸载状态和私有标志；它的检查与设置不是对 ComfyUI 新提交的原子屏障。若新任务在检查通过之后、工作线程消费私有通知之前入队，工作线程的 `queue.get()` 会优先取到该任务，然后进入包装后的执行器，在[准入等待](comfyui_hook/tela_vram_handoff/__init__.py#L190)中等待 `unloading` 结束。

另一方面，卸载请求等待的是同一个工作线程调用 `get_flags()` 才能领取并执行。工作线程已经阻塞在新任务的准入等待中，无法再调用 `get_flags()`；只有唤醒等待超时、撤销卸载并释放状态后，任务才能开始。隔离验证按 ComfyUI `PromptQueue` 的等待通知语义注入这个时序，并把超时缩短为 0.35 秒便于测试，输出为：

```text
free status=504 ok=False elapsed=0.41s events=[('render', 'new-prompt')]
phase after recovery= idle
```

生产超时为 20 秒，切换脚本请求上限为 30 秒。该竞争会导致同步卸载失败并让工作线程空等至超时，随后任务继续运行；它不会在本次复现中并发卸载或损坏模型，但会让自动切换偶发超时，给新任务带来明显延迟。现有并发测试中的“新任务”在独立线程直接调用执行器，后台线程只轮询队列标志，没有模拟真实单线程取任务与处理标志的先后竞争，因此 51 项测试通过并不能覆盖此路径。

**修复与验收要求：**

1. 在工作线程领取提示词之前建立卸载优先的调度。可由队列适配层在有待处理同步卸载时暂不取出新任务，让工作线程进入已有的标志处理路径；也可采用等效的单工作线程控制机制。要确保任务保留在队列中、不丢失，不占用执行器准入等待，不另开线程直接调用 `mm`。
2. 保持取消、超时、领取竞争和原生请求隔离。卸载完成或撤销后，之前入队的新任务才能接着运行。不能通过取消卸载直接放行来绕过等待，也不能把正常排队任务误当超时清理。
3. 增加真实单工作线程回归：工作线程阻塞于队列 `get`，在 `/free` 检查空闲后、通知被消费前加入一条任务；确认 `/free` 在正常超时内成功，顺序为先完成卸载再开始任务，队列中的任务只执行一次。再覆盖多次交替请求、领取前取消、卸载中取消、原生 `/free` 同批到达及无新任务。PC2 的 ComfyUI 版本也需核对使用了同一队列接口。

### 本轮处理建议

修复 R8-01 后补齐单工作线程模型测试，再将当前源码和脚本改动统一提交。不要以调大 20 秒超时作为修复，否则只会延长失败等待。前三台机器及云端仍待实际部署和验收，操作仍按[按节点更新与验收](#按节点更新与验收)执行。
