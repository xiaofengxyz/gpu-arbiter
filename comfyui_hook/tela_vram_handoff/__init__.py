"""独立的 ComfyUI <-> tela-serve 显存交接 Hook（适用于未部署 gpu-arbiter 的节点，如 PC2 / PC3）。

核心职责：
1. 当 ComfyUI 即将执行包含 TelaVideoRender / TelaImageRender 的工作流时，
   先卸载 ComfyUI 驻留在 GPU 上的原生模型，把完整显存预算让给 tela-serve。
2. 当 ComfyUI 即将执行原生工作流时，向 tela-serve 发送 POST /free（尽力释放），
   使 tela-serve 在约 0.5 秒内归还显存，避免与原生模型争抢显存导致 OOM。

入口兼容性说明：
- 新版 ComfyUI（如 0.30.2）中 PromptExecutor.execute 是同步包装器，内部通过
  asyncio.run() 调用 execute_async()。若存在协程方法 execute_async，本 Hook
  只包装 execute_async 并保留同步 execute 不变，避免返回未等待的协程。
- 若仅存在 execute，则按其是否为协程函数分别使用异步或同步包装器。
"""

import asyncio
import gc
import inspect
import logging
import os
import urllib.error
import urllib.request

import comfy.model_management as mm
import execution

# ComfyUI 自定义节点注册占位字典（本模块仅作为执行 Hook，不暴露 UI 节点）。
NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}

log = logging.getLogger("tela_vram_handoff")
TELA_URL = os.environ.get("TELA_UPSTREAM", "http://127.0.0.1:8080").rstrip("/")
TELA_RENDER_NODES = frozenset({"TelaVideoRender", "TelaImageRender"})

# 仅允许向本机或显式配置的 Tela 上游发送释放请求，默认 5 秒超时防止阻塞队列。
_TELA_FREE_TIMEOUT_SEC = 5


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


def _free_tela() -> None:
    """向 tela-serve 发送 POST /free 请求释放显存（阻塞 I/O）。

    注意：
    - 当 tela-serve 未启动（连接被拒绝）时属于纯原生模式正常现象，仅记录 debug 日志。
    - 当返回非 200 状态码或发生超时等异常时记录 warning，便于排查共存模式下的释放失败。
    """
    if not TELA_URL:
        return
    req = urllib.request.Request(f"{TELA_URL}/free", data=b"", method="POST")
    try:
        with urllib.request.urlopen(req, timeout=_TELA_FREE_TIMEOUT_SEC) as resp:
            if resp.status == 200:
                log.info(
                    "Parked tela-serve VRAM via %s/free before native ComfyUI run",
                    TELA_URL,
                )
            else:
                log.warning("tela /free returned HTTP %d", resp.status)
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, ConnectionRefusedError):
            # tela-serve 未运行时忽略，支持纯原生 ComfyUI 模式。
            log.debug("tela-serve not reachable at %s (native-only mode)", TELA_URL)
        else:
            log.warning("tela /free request failed (%s): %s", TELA_URL, exc)
    except Exception as exc:
        log.warning("tela /free unexpected error (%s): %s", TELA_URL, exc)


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
            await _prepare_handoff_async(prompt)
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
                await _prepare_handoff_async(prompt)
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
            _prepare_handoff_sync(prompt)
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
