"""Local GPU arbiter protocol v2 for ComfyUI's async PromptExecutor."""
import asyncio
import gc
import logging
import os
import time

import aiohttp  # type: ignore[import-not-found]
from aiohttp import web  # type: ignore[import-not-found]
import comfy.model_management as mm  # type: ignore[import-not-found]
import execution  # type: ignore[import-not-found]
import server  # type: ignore[import-not-found]
import torch  # type: ignore[import-not-found]

NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}
log = logging.getLogger("gpu_arbiter_hook")
ARBITER_URL = os.environ.get("GPU_ARBITER_URL", "http://127.0.0.1:8081").rstrip("/")
TELA_URL = os.environ.get("TELA_UPSTREAM", "http://127.0.0.1:8080").rstrip("/")
TELA_RENDER_NODES = frozenset({"TelaVideoRender", "TelaImageRender"})
INSTANCE = time.monotonic_ns()
_worker = None
_warm = None
_running = False
_last_freed = None
_serial = asyncio.Lock()
_original = execution.PromptExecutor.execute_async


def _unload():
    mm.unload_all_models()
    gc.collect()
    mm.soft_empty_cache()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()
        torch.cuda.ipc_collect()
    if any(model.current_loaded_device().type != 'cpu' for model in mm.loaded_models()):
        raise RuntimeError("ComfyUI GPU models remain loaded")


def _uses_tela(prompt):
    if not isinstance(prompt, dict):
        return False
    return any(
        isinstance(node, dict) and node.get("class_type") in TELA_RENDER_NODES
        for node in prompt.values()
    )


def _is_connection_refused(exc: BaseException) -> bool:
    """判断 aiohttp 异常是否明确为连接被拒绝（表示 tela-serve 未运行）。"""
    if isinstance(exc, ConnectionRefusedError):
        return True
    if isinstance(exc, aiohttp.ClientConnectorError):
        os_err = getattr(exc, "os_error", None)
        if isinstance(os_err, ConnectionRefusedError):
            return True
        if isinstance(os_err, OSError) and getattr(os_err, "winerror", None) == 10061:
            return True
    return False


async def _free_tela(session):
    """向 tela-serve 发送 POST /free 释放显存。

    - 连接被拒绝：纯原生模式（tela-serve 未运行），静默放行。
    - 非 200 / 超时 / 其他异常：共存模式下释放失败，有限次重试后抛出 RuntimeError。
    """
    if not TELA_URL:
        return
    max_attempts = 2
    last_error = None
    for attempt in range(1, max_attempts + 1):
        try:
            async with session.post(
                f"{TELA_URL}/free",
                timeout=aiohttp.ClientTimeout(total=5, connect=3),
            ) as resp:
                if resp.status == 200:
                    log.info(
                        "Released tela VRAM via %s/free before native ComfyUI run",
                        TELA_URL,
                    )
                    return
                last_error = RuntimeError(f"tela /free returned HTTP {resp.status}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if _is_connection_refused(exc):
                log.debug("tela-serve not reachable at %s (native-only mode)", TELA_URL)
                return
            last_error = exc

        log.warning(
            "tela /free attempt %d/%d failed (%s): %s",
            attempt,
            max_attempts,
            TELA_URL,
            last_error,
        )
        if attempt < max_attempts:
            await asyncio.sleep(0.2)

    raise RuntimeError(
        f"tela /free failed after {max_attempts} attempts: {last_error}"
    )


async def _free_warm(lease):
    global _warm, _last_freed
    if lease and lease == _last_freed and not _running and not _warm:
        return
    if _running or not lease or lease != _warm:
        raise web.HTTPConflict(text="No matching idle lease")
    _unload()
    _warm = None
    _last_freed = lease


@server.PromptServer.instance.routes.get("/gpu_arbiter/state")
async def state(request):
    return web.json_response({"instance": INSTANCE, "running": _running, "warm": _warm})


@server.PromptServer.instance.routes.post("/gpu_arbiter/free")
async def free(request):
    lease = (await request.json()).get("lease_id")
    if _worker is None or not _worker.is_running():
        raise web.HTTPServiceUnavailable(text="Executor unavailable")
    future = asyncio.run_coroutine_threadsafe(_free_warm(lease), _worker)
    await asyncio.wrap_future(future)
    return web.json_response({"unloaded": lease})


async def _post(session, action, payload):
    timeout = aiohttp.ClientTimeout(total=None if action == "acquire" else 5, connect=2)
    # Acquiring twice could enqueue the same task twice. Other calls are idempotent.
    attempts = 1 if action == "acquire" else 3
    for attempt in range(attempts):
        try:
            async with session.post(f"{ARBITER_URL}/arbiter/comfy/{action}",
                                    json=payload, timeout=timeout) as response:
                response.raise_for_status()
                data = await response.json()
                if not isinstance(data, dict) or data.get("ok") is not True:
                    raise ValueError(f"Invalid {action} response")
                return data
        except (aiohttp.ClientConnectionError, asyncio.TimeoutError):
            if attempt + 1 == attempts:
                raise
            await asyncio.sleep(0.2)


async def _register(session):
    result = await _post(session, "reset", {"instance": INSTANCE, "warm": _warm})
    if result.get("protocol") != 2:
        raise RuntimeError("GPU arbiter protocol v2 required")


async def _startup(app):
    try:
        async with aiohttp.ClientSession() as session:
            await _register(session)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, RuntimeError) as exc:
        log.warning("GPU arbiter registration deferred until first prompt: %s", exc)


async def _finish(session, payload, has_more):
    global _warm, _last_freed
    try:
        response = await _post(session, "release", dict(payload, has_more_tasks=has_more))
        if response.get("unload") is False:
            return
    except Exception:
        log.exception("GPU release failed, unloading locally")
    try:
        _unload()
    except Exception:
        log.exception("ComfyUI unload failed")
        success = False
    else:
        _last_freed = payload['lease_id']
        _warm = None
        success = True
    try:
        await _post(session, "unloaded", dict(payload, success=success))
    except Exception:
        # A false acknowledgement would let the other model load over this one.
        log.exception("GPU release incomplete; check arbiter state before resuming")


def _build_failed_run(executor, prompt_id, extra_data, exc):
    """构造失败任务并记录执行错误，同时兼容 PromptRun 与 0.30.2 实例属性两种接口。"""
    extra_data = {} if not isinstance(extra_data, dict) else extra_data
    err_payload = {
        "prompt_id": prompt_id,
        "node_id": None,
        "node_type": "GPUArbiter",
        "exception_type": "GPUUnavailable",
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

    # 兼容 ComfyUI 0.30.2 等无 PromptRun 类的版本：直接在执行器实例上写入失败状态。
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


async def execute(self, prompt, prompt_id, extra_data=None, execute_outputs=None):
    global _worker, _warm, _running
    extra_data = {} if extra_data is None else extra_data
    async with _serial, aiohttp.ClientSession() as session:
        _worker = asyncio.get_running_loop()
        payload = {"prompt_id": str(prompt_id), "instance": INSTANCE}
        try:
            await _register(session)
            offer = await _post(session, "acquire", payload)
            payload["lease_id"] = offer["lease_id"]
            # 即使新仲裁器在 ACK 期间启动，也必须看到本端已处于忙碌态。
            _running = True
            try:
                await _post(session, "ack", payload)
            except BaseException:
                _warm = payload["lease_id"]
                _running = False
                await _finish(session, payload, False)
                raise
        except Exception as exc:
            # 工作线程需要一个失败的 PromptRun 来完成当前队列条目。
            log.error("GPU unavailable for %s: %s", prompt_id, exc)
            return _build_failed_run(self, prompt_id, extra_data, exc)

        # ACK 成功后的预交接与原执行器处于同一 try/finally 保护下，
        # 确保任何异常或取消都会退出运行态并执行一次租约收尾。
        _warm = None
        force_unload = False
        try:
            try:
                if _uses_tela(prompt):
                    # 交接给 tela-serve 前卸载所有 ComfyUI 驻留模型。
                    _unload()
                else:
                    # 运行原生 ComfyUI 前先请求 tela-serve 归还显存。
                    await _free_tela(session)
            except Exception as exc:
                # 预交接失败时强制要求卸载，并向 ComfyUI 报告失败、跳过渲染。
                force_unload = True
                log.error("GPU pre-handoff failed for %s: %s", prompt_id, exc)
                return _build_failed_run(self, prompt_id, extra_data, exc)
            except BaseException:
                # 预交接期间被取消（如 CancelledError），强制卸载后再向上抛出。
                force_unload = True
                raise

            return await _original(
                self,
                prompt,
                prompt_id,
                extra_data,
                [] if execute_outputs is None else execute_outputs,
            )
        finally:
            _warm = payload["lease_id"]
            _running = False
            if force_unload:
                # 预交接失败或取消时，即使队列中仍有后续任务也必须要求卸载。
                more = False
            else:
                try:
                    more = (
                        server.PromptServer.instance.prompt_queue.get_tasks_remaining()
                        > 1
                    )
                except Exception:
                    log.exception("Queue state unknown, requesting unload")
                    more = False
            await _finish(session, payload, more)


server.PromptServer.instance.app.on_startup.append(_startup)
execution.PromptExecutor.execute_async = execute
