# ComfyUI 与 Tela 部署审查及整改方案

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
