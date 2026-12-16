"""独立的 ComfyUI <-> tela-serve 显存交接 Hook（适用于未部署 gpu-arbiter 的节点，如 PC2 / PC3）。

核心职责：
1. 当 ComfyUI 即将执行包含 TelaVideoRender / TelaImageRender 的工作流时，
   先卸载 ComfyUI 驻留在 GPU 上的原生模型，把完整显存预算让给 tela-serve。
2. 当 ComfyUI 即将执行原生工作流时，向 tela-serve 发送 POST /free：
   - 若连接被拒绝（tela-serve 未运行），视为纯原生模式正常放行；
   - 若共存模式下返回非 200 或超时，进行有限次重试，仍失败则阻断本次推理，防止 OOM。
3. 预交接发生异常时，按当前 ComfyUI 执行器接口记录失败结果并清空旧输出，
   避免异常冒泡终止工作线程（兼容 PromptRun 与 0.30.2 实例属性两种接口）。
"""

import asyncio
import gc
import inspect
import logging
import os
import time
import urllib.error
import urllib.request

import comfy.model_management as mm  # type: ignore[import-not-found]
import execution  # type: ignore[import-not-found]

# ComfyUI 自定义节点注册占位字典（本模块仅作为执行 Hook，不暴露 UI 节点）。
NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}

log = logging.getLogger("tela_vram_handoff")
TELA_URL = os.environ.get("TELA_UPSTREAM", "http://127.0.0.1:8080").rstrip("/")
TELA_RENDER_NODES = frozenset({"TelaVideoRender", "TelaImageRender"})

_TELA_FREE_TIMEOUT_SEC = 5
_TELA_FREE_MAX_ATTEMPTS = 2
_TELA_FREE_RETRY_DELAY_SEC = 0.2


def _uses_tela(prompt) -> bool:
    """判断当前工作流是否包含 Tela 渲染节点。"""
    if not isinstance(prompt, dict):
        return False
    return any(
        isinstance(node, dict) and node.get("class_type") in TELA_RENDER_NODES
        for node in prompt.values()
    )


def _unload_comfy() -> None:
    """卸载 ComfyUI 当前加载的 GPU 模型并回收显存。"""
    mm.unload_all_models()
    mm.soft_empty_cache(True)
    gc.collect()
    log.info("Unloaded ComfyUI GPU models before tela-serve render")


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

    raise RuntimeError(f"tela /free failed after {_TELA_FREE_MAX_ATTEMPTS} attempts: {last_error}")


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

    # 幂等保护：避免重复导入或重载时叠加多层包装。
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
                extra_data,
                [] if execute_outputs is None else execute_outputs,
            )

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
                    extra_data,
                    [] if execute_outputs is None else execute_outputs,
                )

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
                extra_data,
                [] if execute_outputs is None else execute_outputs,
            )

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


_INSTALLED_TARGET = _install_hook()
