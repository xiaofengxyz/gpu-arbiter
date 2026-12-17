"""独立的 ComfyUI <-> tela-serve 显存交接 Hook（适用于未部署 gpu-arbiter 的节点，如 PC2 / PC3）。

核心职责：
1. 当 ComfyUI 即将执行包含 TelaVideoRender / TelaImageRender 的工作流时，
   先卸载 ComfyUI 驻留在 GPU 上的原生模型，把完整显存预算让给 tela-serve。
2. 当 ComfyUI 即将执行原生工作流时，向 tela-serve 发送 POST /free：
   - 若连接被拒绝（tela-serve 未运行），视为纯原生模式正常放行；
   - 若共存模式下返回非 200 或超时，进行有限次重试，仍失败则阻断本次推理，防止 OOM。
3. 预交接发生异常时，按当前 ComfyUI 执行器接口记录失败结果并清空旧输出，
   避免异常冒泡终止工作线程（兼容 PromptRun 与 0.30.2 实例属性两种接口）。
4. 提供 /tela_vram_handoff/state 只读状态端点与 /tela_vram_handoff/free 同步卸载端点：
   - 通过 idle / running / unloading 三态状态机与任务执行严格互斥；
   - 仅在 ComfyUI 工作线程（prompt_queue.get_flags 钩子）或执行器事件循环中执行模型卸载，
     绝不从 HTTP 线程直接操作非线程安全的 comfy.model_management。
"""

import asyncio
import gc
import inspect
import logging
import os
import threading
import time
import urllib.error
import urllib.request

import comfy.model_management as mm  # type: ignore[import-not-found]
import execution  # type: ignore[import-not-found]

# ComfyUI 自定义节点注册占位字典（本模块仅作为执行 Hook，不暴露 UI 节点）。
NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}

log = logging.getLogger("tela_vram_handoff")
HOOK_VERSION = "3"
INSTANCE = time.monotonic_ns()
TELA_URL = os.environ.get("TELA_UPSTREAM", "http://127.0.0.1:8080").rstrip("/")
TELA_RENDER_NODES = frozenset({"TelaVideoRender", "TelaImageRender"})

_TELA_FREE_TIMEOUT_SEC = 5
_TELA_FREE_MAX_ATTEMPTS = 2
_TELA_FREE_RETRY_DELAY_SEC = 0.2
_SYNC_UNLOAD_TIMEOUT_SEC = 20.0
# Hook 私有队列唤醒键名，与 ComfyUI 原生 unload_models / free_memory 标志完全隔离（R7-01）。
_WAKE_FLAG_NAME = "_tela_vram_handoff_wake"

# 跨线程共享执行状态机（idle | running | unloading），确保推理与同步卸载严格互斥。
_state_lock = threading.Lock()
_state_cond = threading.Condition(_state_lock)
_phase = "idle"
_worker_loop = None
_queue_hook_installed = False
_hooked_prompt_queue = None
_pending_unload = None


def _uses_tela(prompt) -> bool:
    """判断当前工作流是否包含 Tela 渲染节点。"""
    if not isinstance(prompt, dict):
        return False
    return any(
        isinstance(node, dict) and node.get("class_type") in TELA_RENDER_NODES
        for node in prompt.values()
    )


def _unload_comfy() -> None:
    """卸载 ComfyUI 当前加载的 GPU 模型，回收显存并核验无 GPU 模型残留。"""
    mm.unload_all_models()
    mm.soft_empty_cache(True)
    gc.collect()
    try:
        import torch  # type: ignore[import-not-found]

        if torch.cuda.is_available():
            torch.cuda.empty_cache()
            torch.cuda.ipc_collect()
    except Exception:
        pass

    loaded_fn = getattr(mm, "loaded_models", None)
    if callable(loaded_fn):
        for model in loaded_fn():
            device_fn = getattr(model, "current_loaded_device", None)
            if callable(device_fn):
                dev = device_fn()
                if getattr(dev, "type", "cpu") != "cpu":
                    raise RuntimeError("ComfyUI GPU models remain loaded")
    log.info("Unloaded ComfyUI GPU models")


def _is_connection_refused(exc: BaseException) -> bool:
    """判断网络异常是否明确为连接被拒绝（表示 tela-serve 未启动）。"""
    if isinstance(exc, ConnectionRefusedError):
        return True
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, ConnectionRefusedError):
            return True
        if isinstance(reason, OSError) and getattr(reason, "winerror", None) == 10061:
            return True
    return False


def _free_tela() -> None:
    """向 tela-serve 发送 POST /free 释放显存（阻塞 I/O）。

    - 连接被拒绝：视为纯原生模式（tela-serve 未运行），静默放行。
    - 非 200 响应、超时或其他异常：视为共存模式释放失败，重试后仍失败则抛出 RuntimeError。
    """
    if not TELA_URL:
        return

    last_error = None
    for attempt in range(1, _TELA_FREE_MAX_ATTEMPTS + 1):
        req = urllib.request.Request(f"{TELA_URL}/free", data=b"", method="POST")
        try:
            with urllib.request.urlopen(req, timeout=_TELA_FREE_TIMEOUT_SEC) as resp:
                if resp.status == 200:
                    log.info(
                        "Parked tela-serve VRAM via %s/free before native ComfyUI run",
                        TELA_URL,
                    )
                    return
                last_error = RuntimeError(f"tela /free returned HTTP {resp.status}")
        except urllib.error.HTTPError as exc:
            last_error = RuntimeError(f"tela /free returned HTTP {exc.code}")
        except Exception as exc:
            if _is_connection_refused(exc):
                log.debug(
                    "tela-serve not reachable at %s (native-only mode)", TELA_URL
                )
                return
            last_error = exc

        log.warning(
            "tela /free attempt %d/%d failed (%s): %s",
            attempt,
            _TELA_FREE_MAX_ATTEMPTS,
            TELA_URL,
            last_error,
        )
        if attempt < _TELA_FREE_MAX_ATTEMPTS:
            time.sleep(_TELA_FREE_RETRY_DELAY_SEC)

    raise RuntimeError(
        f"tela /free failed after {_TELA_FREE_MAX_ATTEMPTS} attempts: {last_error}"
    )


def _record_handoff_failure(executor, prompt_id, extra_data, exc):
    """按当前 ComfyUI 执行器接口记录预交接失败并清空旧输出，保护工作线程不退出。"""
    extra_data = {} if not isinstance(extra_data, dict) else extra_data
    err_payload = {
        "prompt_id": prompt_id,
        "node_id": None,
        "node_type": "TelaVramHandoff",
        "exception_type": type(exc).__name__,
        "exception_message": str(exc),
        "executed": [],
        "traceback": [],
        "current_inputs": {},
        "current_outputs": [],
    }

    prompt_run_cls = getattr(execution, "PromptRun", None)
    if callable(prompt_run_cls):
        run = prompt_run_cls(prompt_id, extra_data.get("client_id"))
        run.success = False
        run.history_result = {"outputs": {}, "meta": {}}
        if callable(getattr(executor, "add_message", None)):
            executor.add_message(run, "execution_error", err_payload, broadcast=False)
        return run

    # 兼容 ComfyUI 0.30.2 等无 PromptRun 类的版本：由执行器实例直接保存结果状态。
    server_inst = getattr(executor, "server", None)
    if server_inst is not None:
        server_inst.client_id = extra_data.get("client_id")
    executor.status_messages = []
    executor.success = False
    executor.history_result = {"outputs": {}, "meta": {}}
    add_message = getattr(executor, "add_message", None)
    if callable(add_message):
        add_message("execution_error", err_payload, broadcast=False)
    else:
        executor.status_messages.append(("execution_error", err_payload))
    return None


def _enter_running_with_ticket(ticket: dict) -> bool:
    """等待状态机回到 idle 并原子切换为 running；若等待期间被取消则返回 False（R5-01）。"""
    global _phase
    with _state_cond:
        while _phase != "idle" and not ticket["cancelled"]:
            _state_cond.wait()
        if ticket["cancelled"]:
            return False
        _phase = "running"
        ticket["acquired"] = True
        return True


def _cancel_or_release_ticket(ticket: dict) -> None:
    """原子撤销未完成的准入等待，或释放已取得但协程被取消的 running 所有权。"""
    global _phase
    with _state_cond:
        ticket["cancelled"] = True
        if ticket["acquired"] and _phase == "running":
            _phase = "idle"
            ticket["acquired"] = False
        _state_cond.notify_all()


def _enter_running_sync() -> dict:
    """阻塞等待状态机回到 idle，并原子切换为 running（用于同步执行入口）。"""
    ticket = {"cancelled": False, "acquired": False}
    _enter_running_with_ticket(ticket)
    return ticket


async def _enter_running_async() -> dict:
    """可安全取消的异步准入：取消发生在取得前或取得后返回前均不会泄漏 running 状态。"""
    global _worker_loop
    ticket = {"cancelled": False, "acquired": False}
    try:
        acquired = await asyncio.to_thread(_enter_running_with_ticket, ticket)
        if not acquired:
            raise asyncio.CancelledError()
        _worker_loop = asyncio.get_running_loop()
        return ticket
    except BaseException:
        _cancel_or_release_ticket(ticket)
        raise


def _leave_running(ticket: dict | None = None) -> None:
    """退出 running 态并唤醒等待中的同步卸载或后续任务。"""
    global _phase
    with _state_cond:
        if ticket is not None:
            if ticket["acquired"] and _phase == "running":
                _phase = "idle"
                ticket["acquired"] = False
        elif _phase == "running":
            _phase = "idle"
        _state_cond.notify_all()


def _prepare_handoff_sync(prompt) -> None:
    """同步执行前置显存交接。"""
    if _uses_tela(prompt):
        _unload_comfy()
    else:
        _free_tela()


async def _prepare_handoff_async(prompt) -> None:
    """异步执行前置显存交接，将阻塞 HTTP 请求移至工作线程以避免阻塞事件循环。"""
    if _uses_tela(prompt):
        _unload_comfy()
    else:
        await asyncio.to_thread(_free_tela)


def _install_hook() -> str | None:
    """根据 PromptExecutor 实际签名安装最匹配的单层 Hook。

    Returns:
        被包装的方法名（'execute_async' 或 'execute'），若不兼容或已安装则返回 None。
    """
    executor_cls = execution.PromptExecutor
    execute_async = getattr(executor_cls, "execute_async", None)
    execute_sync = getattr(executor_cls, "execute", None)

    if getattr(execute_async, "_tela_handoff_wrapped", False) or getattr(
        execute_sync, "_tela_handoff_wrapped", False
    ):
        log.info("tela_vram_handoff hook already installed, skipping")
        return None

    # 优先包装原生异步入口 execute_async，保留同步 execute 壳函数不变。
    if callable(execute_async) and inspect.iscoroutinefunction(execute_async):
        original_async = execute_async

        async def _wrapped_execute_async(
            self, prompt, prompt_id, extra_data=None, execute_outputs=None
        ):
            ticket = await _enter_running_async()
            try:
                try:
                    await _prepare_handoff_async(prompt)
                except Exception as exc:
                    log.error(
                        "VRAM pre-handoff failed for prompt %s: %s", prompt_id, exc
                    )
                    return _record_handoff_failure(self, prompt_id, extra_data, exc)
                return await original_async(
                    self,
                    prompt,
                    prompt_id,
                    {} if extra_data is None else extra_data,
                    [] if execute_outputs is None else execute_outputs,
                )
            finally:
                _leave_running(ticket)

        _wrapped_execute_async._tela_handoff_wrapped = True
        executor_cls.execute_async = _wrapped_execute_async
        log.info(
            "tela_vram_handoff hook installed on PromptExecutor.execute_async "
            "(TELA_UPSTREAM=%s)",
            TELA_URL,
        )
        return "execute_async"

    # 兼容仅有 execute 的 ComfyUI 版本：区分协程与同步函数。
    if callable(execute_sync):
        original_execute = execute_sync

        if inspect.iscoroutinefunction(original_execute):
            async def _wrapped_async_execute(
                self, prompt, prompt_id, extra_data=None, execute_outputs=None
            ):
                ticket = await _enter_running_async()
                try:
                    try:
                        await _prepare_handoff_async(prompt)
                    except Exception as exc:
                        log.error(
                            "VRAM pre-handoff failed for prompt %s: %s", prompt_id, exc
                        )
                        return _record_handoff_failure(self, prompt_id, extra_data, exc)
                    return await original_execute(
                        self,
                        prompt,
                        prompt_id,
                        {} if extra_data is None else extra_data,
                        [] if execute_outputs is None else execute_outputs,
                    )
                finally:
                    _leave_running(ticket)

            _wrapped_async_execute._tela_handoff_wrapped = True
            executor_cls.execute = _wrapped_async_execute
            log.info(
                "tela_vram_handoff hook installed on async PromptExecutor.execute "
                "(TELA_UPSTREAM=%s)",
                TELA_URL,
            )
            return "execute"

        def _wrapped_sync_execute(
            self, prompt, prompt_id, extra_data=None, execute_outputs=None
        ):
            ticket = _enter_running_sync()
            try:
                try:
                    _prepare_handoff_sync(prompt)
                except Exception as exc:
                    log.error(
                        "VRAM pre-handoff failed for prompt %s: %s", prompt_id, exc
                    )
                    return _record_handoff_failure(self, prompt_id, extra_data, exc)
                return original_execute(
                    self,
                    prompt,
                    prompt_id,
                    {} if extra_data is None else extra_data,
                    [] if execute_outputs is None else execute_outputs,
                )
            finally:
                _leave_running(ticket)

        _wrapped_sync_execute._tela_handoff_wrapped = True
        executor_cls.execute = _wrapped_sync_execute
        log.info(
            "tela_vram_handoff hook installed on sync PromptExecutor.execute "
            "(TELA_UPSTREAM=%s)",
            TELA_URL,
        )
        return "execute"

    log.warning(
        "tela_vram_handoff hook skipped: incompatible PromptExecutor "
        "(missing callable execute_async/execute)"
    )
    return None


def _notify_queue_if_tasks_pending(prompt_queue=None) -> None:
    """在 ComfyUI 0.48+ 异步工作循环中，若卸载期间有暂缓的新任务，主动触发 on_change 唤醒循环。"""
    pq = _hooked_prompt_queue if prompt_queue is None else prompt_queue
    if pq is None:
        return
    on_change = getattr(pq, "on_change", None)
    if not callable(on_change):
        return
    get_rem = getattr(pq, "get_tasks_remaining", None)
    try:
        if callable(get_rem) and int(get_rem()) <= 0:
            return
    except Exception:
        pass
    try:
        on_change()
    except Exception:
        pass


def _cancel_pending_unload_request(req: dict) -> bool:
    """在工作线程领取前原子撤销卸载请求并归还 unloading 状态（R6-01 / R7-01）。

    Returns:
        True 表示在领取前成功撤销并已复位 _phase = 'idle'；
        False 表示已被工作线程领取或已完成，保持由执行方负责最终复位 _phase。
    """
    global _phase, _pending_unload
    cancelled = False
    with _state_cond:
        if req["state"] == "pending":
            req["state"] = "cancelled"
            if _pending_unload is req:
                _pending_unload = None
            if _phase == "unloading":
                _phase = "idle"
            _state_cond.notify_all()
            ev = req.get("event")
            if ev is not None:
                # 立即唤醒 to_thread(done.wait)，避免取消后线程池残留空等线程。
                ev.set()
            cancelled = True
    if cancelled:
        _notify_queue_if_tasks_pending()
    return cancelled


def _drain_pending_unload_on_worker() -> bool:
    """在 ComfyUI 工作线程上下文中领取并执行待处理的同步卸载（R4-01 / R6-01 / R8-01）。

    Returns:
        True 表示本次确实领取并执行了一个卸载请求；False 表示当前无待处理请求。
    """
    global _phase, _pending_unload
    req = None
    with _state_cond:
        if _pending_unload is not None and _pending_unload["state"] == "pending":
            req = _pending_unload
            req["state"] = "claimed"
            _pending_unload = None

    if req is None:
        return False

    try:
        _unload_comfy()
        req["ok"] = True
    except Exception as exc:
        log.exception("Worker-thread synchronous ComfyUI VRAM unload failed")
        req["ok"] = False
        req["error"] = str(exc)
    finally:
        with _state_cond:
            req["state"] = "done"
            if _phase == "unloading":
                _phase = "idle"
            _state_cond.notify_all()
        req["event"].set()
        _notify_queue_if_tasks_pending()
    return True


def _install_queue_unload_hook(prompt_queue) -> bool:
    """包装 prompt_queue.get 与 get_flags，确保单工作线程下卸载优先且绝不自锁（R4-01 / R6-01 / R7-01 / R8-01）。"""
    global _queue_hook_installed, _hooked_prompt_queue
    if prompt_queue is None:
        return False
    orig_get_flags = getattr(prompt_queue, "get_flags", None)
    set_flag = getattr(prompt_queue, "set_flag", None)
    if not callable(orig_get_flags) or not callable(set_flag):
        return False

    _hooked_prompt_queue = prompt_queue

    # 1. 包装 get_flags：在工作线程标志处理阶段领取卸载，并剥离 Hook 私有唤醒键。
    if not getattr(orig_get_flags, "_tela_handoff_flags_wrapped", False):
        def _wrapped_get_flags(*args, **kwargs):
            flags = orig_get_flags(*args, **kwargs)
            # 仅剥离 Hook 私有唤醒键，原样保留所有原生 unload_models / free_memory 等标志。
            if isinstance(flags, dict) and _WAKE_FLAG_NAME in flags:
                flags = dict(flags)
                flags.pop(_WAKE_FLAG_NAME, None)
            _drain_pending_unload_on_worker()
            return flags

        _wrapped_get_flags._tela_handoff_flags_wrapped = True
        prompt_queue.get_flags = _wrapped_get_flags

    # 2. 包装 get：单工作线程下防止新任务抢占唤醒导致工作线程在准入等待中自锁（R8-01）。
    orig_get = getattr(prompt_queue, "get", None)
    if callable(orig_get) and not getattr(orig_get, "_tela_handoff_get_wrapped", False):
        def _wrapped_get(*args, **kwargs):
            # 入口已有待处理同步卸载：暂不取出新任务，直接返回 None 让工作线程走 get_flags()。
            with _state_cond:
                has_pending = (
                    _pending_unload is not None
                    and _pending_unload["state"] == "pending"
                )
            if has_pending:
                return None

            item = orig_get(*args, **kwargs)
            # 若阻塞在 orig_get 期间 /free 与新任务同时到达且 orig_get 已取出新任务，
            # 直接在工作线程进入 execute() 之前原地完成卸载，保证先卸载再执行且绝不自锁。
            if item is not None:
                _drain_pending_unload_on_worker()
            return item

        _wrapped_get._tela_handoff_get_wrapped = True
        prompt_queue.get = _wrapped_get

    _queue_hook_installed = True
    return True


async def _execute_unload_on_worker(prompt_queue) -> tuple[bool, str | None, int]:
    """在工作线程或执行器事件循环上同步执行卸载，保证唯一状态复位责任（R6-01 / R7-01）。

    Returns:
        (ok, error_message, http_status)
    """
    global _phase, _pending_unload

    # 路径 A：通过 ComfyUI 工作线程的 prompt_queue.get_flags 钩子同步执行。
    if _queue_hook_installed and prompt_queue is not None:
        done = threading.Event()
        req = {
            "event": done,
            "state": "pending",
            "ok": False,
            "error": None,
        }
        with _state_cond:
            _pending_unload = req
        try:
            # 使用私有键唤醒工作线程，绝不污染原生 unload_models 标志。
            prompt_queue.set_flag(_WAKE_FLAG_NAME, True)
        except Exception as exc:
            _cancel_pending_unload_request(req)
            return False, f"Failed to wake worker thread: {exc}", 503

        try:
            completed = await asyncio.to_thread(done.wait, _SYNC_UNLOAD_TIMEOUT_SEC)
        except BaseException:
            # 处理协程被取消：未领取则原子撤销并复位；已领取则由工作线程完成后复位。
            _cancel_pending_unload_request(req)
            raise

        if not completed:
            _cancel_pending_unload_request(req)
            return False, "Timed out waiting for ComfyUI worker thread to finish unload", 504
        if req["ok"]:
            return True, None, 200
        return False, req["error"] or "ComfyUI unload failed", 500

    # 路径 B：在持久运行中的异步执行器事件循环上调度。
    loop = _worker_loop
    if loop is not None and loop.is_running():
        req = {"state": "pending", "ok": False, "error": None}

        async def _run_unload():
            global _phase
            with _state_cond:
                if req["state"] != "pending":
                    return
                req["state"] = "claimed"
            try:
                _unload_comfy()
                req["ok"] = True
            except Exception as exc:
                log.exception("Executor-loop synchronous ComfyUI VRAM unload failed")
                req["ok"] = False
                req["error"] = str(exc)
            finally:
                with _state_cond:
                    req["state"] = "done"
                    if _phase == "unloading":
                        _phase = "idle"
                    _state_cond.notify_all()

        try:
            future = asyncio.run_coroutine_threadsafe(_run_unload(), loop)
        except Exception as exc:
            _cancel_pending_unload_request(req)
            return False, f"Failed to schedule unload on executor loop: {exc}", 503

        try:
            await asyncio.wait_for(asyncio.wrap_future(future), _SYNC_UNLOAD_TIMEOUT_SEC)
        except asyncio.TimeoutError:
            if _cancel_pending_unload_request(req):
                future.cancel()
            return False, "Timed out waiting for executor loop unload", 504
        except BaseException:
            if _cancel_pending_unload_request(req):
                future.cancel()
            raise

        if req["ok"]:
            return True, None, 200
        return False, req["error"] or "ComfyUI unload failed", 500

    # 路径 C：无安全工作线程调度入口，拒绝从 HTTP 线程直接调用非线程安全的 mm，并立即归还状态。
    with _state_cond:
        if _phase == "unloading":
            _phase = "idle"
        _state_cond.notify_all()
    return (
        False,
        "No safe worker thread or executor loop available for synchronous unload",
        503,
    )


_INSTALLED_TARGET = _install_hook()


def _register_routes() -> bool:
    """在 ComfyUI PromptServer 可用时注册只读运行态与串行安全同步卸载端点（R3-05 / R3-06 / R4-01）。"""
    try:
        from aiohttp import web  # type: ignore[import-not-found]
        import server  # type: ignore[import-not-found]
    except Exception:
        return False

    prompt_server = getattr(getattr(server, "PromptServer", None), "instance", None)
    routes = getattr(prompt_server, "routes", None)
    if routes is None:
        return False

    prompt_queue = getattr(prompt_server, "prompt_queue", None)
    _install_queue_unload_hook(prompt_queue)

    if getattr(routes, "_tela_handoff_routes_registered", False):
        return True

    @routes.get("/tela_vram_handoff/state")
    async def _state(request):
        with _state_lock:
            cur_phase = _phase
        loop_ready = _worker_loop is not None and _worker_loop.is_running()
        return web.json_response(
            {
                "installed": _INSTALLED_TARGET is not None,
                "target": _INSTALLED_TARGET,
                "version": HOOK_VERSION,
                "tela_url": TELA_URL,
                "instance": INSTANCE,
                "phase": cur_phase,
                "sync_free_supported": bool(_queue_hook_installed or loop_ready),
            }
        )

    @routes.post("/tela_vram_handoff/free")
    async def _free(request):
        global _phase
        pq = getattr(prompt_server, "prompt_queue", None)

        # 原子检查状态机与队列空闲：推理中、卸载中或队列非空一律返回 409 Conflict。
        with _state_cond:
            if _phase != "idle":
                return web.json_response(
                    {
                        "ok": False,
                        "unloaded": False,
                        "error": f"ComfyUI is busy (phase={_phase})",
                        "phase": _phase,
                    },
                    status=409,
                )
            if pq is not None:
                get_rem = getattr(pq, "get_tasks_remaining", None)
                if callable(get_rem):
                    try:
                        if int(get_rem()) > 0:
                            return web.json_response(
                                {
                                    "ok": False,
                                    "unloaded": False,
                                    "error": "ComfyUI prompt queue is not empty",
                                    "phase": _phase,
                                },
                                status=409,
                            )
                    except Exception as exc:
                        return web.json_response(
                            {
                                "ok": False,
                                "unloaded": False,
                                "error": f"Unable to verify queue state: {exc}",
                                "phase": _phase,
                            },
                            status=503,
                        )
            _phase = "unloading"

        # 状态复位责任由 _execute_unload_on_worker（未领取撤销或工作线程完成）唯一持有（R6-01）。
        ok, err, status = await _execute_unload_on_worker(pq)

        if ok:
            return web.json_response(
                {"ok": True, "unloaded": True, "instance": INSTANCE}
            )
        return web.json_response(
            {"ok": False, "unloaded": False, "error": err}, status=status
        )

    routes._tela_handoff_routes_registered = True
    log.info("tela_vram_handoff routes registered (/tela_vram_handoff/state, /free)")
    return True


_ROUTES_REGISTERED = _register_routes()
