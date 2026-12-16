"""独立显存交接 Hook（tela_vram_handoff）的单元测试。

覆盖 ComfyUI 不同执行器入口（同步 execute -> 异步 execute_async、纯同步 execute、
纯异步 execute、不兼容签名与重复安装幂等性），验证不会产生未等待协程且交接动作
与原执行器均仅触发一次。
"""

import asyncio
import importlib.util
import sys
import threading
import unittest
import warnings
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


class _FakeTelaServer:
    """用于隔离真实 tela-serve 的轻量本地 HTTP 测试桩。"""

    def __init__(self, status: int = 200):
        self.status = status
        self.free_calls = 0
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                if self.path == "/free":
                    outer.free_calls += 1
                    self.send_response(outer.status)
                    self.end_headers()
                    self.wfile.write(b'{"ok": true}')
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, format, *args):  # noqa: A002
                # 静默测试桩日志，保持 unittest 输出整洁。
                pass

        self._server = HTTPServer(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True
        )
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)


def _load_handoff_module(executor_cls, mm_mock, tela_url: str):
    """在隔离的 sys.modules 环境下加载 tela_vram_handoff 模块。"""
    modules = {
        "execution": SimpleNamespace(PromptExecutor=executor_cls),
        "comfy": SimpleNamespace(model_management=mm_mock),
        "comfy.model_management": mm_mock,
    }
    spec = importlib.util.spec_from_file_location(
        "tela_vram_handoff_test_mod",
        "comfyui_hook/tela_vram_handoff/__init__.py",
    )
    mod = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, modules), patch.dict(
        "os.environ", {"TELA_UPSTREAM": tela_url}
    ):
        spec.loader.exec_module(mod)
    return mod


class TelaVramHandoffTests(unittest.TestCase):
    """覆盖各类 PromptExecutor 入口的回归测试。"""

    def setUp(self):
        self.tela = _FakeTelaServer()
        self.addCleanup(self.tela.close)
        self.mm = MagicMock()

    def test_sync_execute_calling_execute_async_runs_once_without_warning(self):
        """模拟 ComfyUI 0.30.2：工作线程同步调用 execute()，内部 asyncio.run(execute_async())。"""
        calls = []

        class Comfy30Executor:
            def execute(self, prompt, prompt_id, extra_data=None, execute_outputs=None):
                return asyncio.run(
                    self.execute_async(prompt, prompt_id, extra_data, execute_outputs)
                )

            async def execute_async(
                self, prompt, prompt_id, extra_data=None, execute_outputs=None
            ):
                calls.append((prompt_id, execute_outputs))
                return {"prompt_id": prompt_id, "ok": True}

        mod = _load_handoff_module(Comfy30Executor, self.mm, self.tela.url)
        self.assertEqual(mod._INSTALLED_TARGET, "execute_async")

        executor = Comfy30Executor()
        tela_prompt = {"1": {"class_type": "TelaVideoRender", "inputs": {}}}
        native_prompt = {"1": {"class_type": "UNETLoader", "inputs": {}}}

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", RuntimeWarning)

            res_tela = executor.execute(tela_prompt, "p-tela", {"client_id": "c1"})
            res_native = executor.execute(native_prompt, "p-native", {"client_id": "c1"})

        # 不应出现未等待协程警告。
        coro_warnings = [
            w for w in caught if "was never awaited" in str(w.message)
        ]
        self.assertEqual(coro_warnings, [])

        # 原执行器与对应交接动作各执行一次，返回值与输出一一对应。
        self.assertEqual(res_tela, {"prompt_id": "p-tela", "ok": True})
        self.assertEqual(res_native, {"prompt_id": "p-native", "ok": True})
        self.assertEqual(calls, [("p-tela", []), ("p-native", [])])
        self.mm.unload_all_models.assert_called_once()
        self.assertEqual(self.tela.free_calls, 1)

    def test_pure_sync_execute_wrapper(self):
        """仅存在同步 execute 方法时，使用同步包装器并保留异常行为。"""
        calls = []

        class SyncOnlyExecutor:
            def execute(self, prompt, prompt_id, extra_data=None, execute_outputs=None):
                if prompt_id == "boom":
                    raise ValueError("render failed")
                calls.append((prompt_id, execute_outputs))
                return f"sync:{prompt_id}"

        mod = _load_handoff_module(SyncOnlyExecutor, self.mm, self.tela.url)
        self.assertEqual(mod._INSTALLED_TARGET, "execute")

        executor = SyncOnlyExecutor()
        tela_prompt = {"1": {"class_type": "TelaImageRender", "inputs": {}}}
        native_prompt = {"1": {"class_type": "KSampler", "inputs": {}}}

        self.assertEqual(executor.execute(tela_prompt, "s1"), "sync:s1")
        self.assertEqual(executor.execute(native_prompt, "s2", None, ["9"]), "sync:s2")
        self.assertEqual(calls, [("s1", []), ("s2", ["9"])])
        self.mm.unload_all_models.assert_called_once()
        self.assertEqual(self.tela.free_calls, 1)

        with self.assertRaisesRegex(ValueError, "render failed"):
            executor.execute(native_prompt, "boom")

    def test_pure_async_execute_wrapper(self):
        """仅存在异步 execute 方法时，使用异步包装器。"""
        calls = []

        class AsyncOnlyExecutor:
            async def execute(
                self, prompt, prompt_id, extra_data=None, execute_outputs=None
            ):
                calls.append(prompt_id)
                return f"async:{prompt_id}"

        mod = _load_handoff_module(AsyncOnlyExecutor, self.mm, self.tela.url)
        self.assertEqual(mod._INSTALLED_TARGET, "execute")

        executor = AsyncOnlyExecutor()
        native_prompt = {"1": {"class_type": "KSampler", "inputs": {}}}
        result = asyncio.run(executor.execute(native_prompt, "a1"))

        self.assertEqual(result, "async:a1")
        self.assertEqual(calls, ["a1"])
        self.assertEqual(self.tela.free_calls, 1)

    def test_idempotent_install_and_incompatible_executor(self):
        """重复安装不叠加包装；不兼容的执行器记录警告且不抛错。"""

        class IncompatibleExecutor:
            pass

        with self.assertLogs("tela_vram_handoff", level="WARNING"):
            mod = _load_handoff_module(IncompatibleExecutor, self.mm, self.tela.url)
        self.assertIsNone(mod._INSTALLED_TARGET)

        class NormalExecutor:
            async def execute_async(
                self, prompt, prompt_id, extra_data=None, execute_outputs=None
            ):
                return prompt_id

        mod2 = _load_handoff_module(NormalExecutor, self.mm, self.tela.url)
        self.assertEqual(mod2._INSTALLED_TARGET, "execute_async")
        # 再次调用 _install_hook 应返回 None，不重复包装。
        self.assertIsNone(mod2._install_hook())

    def test_r2_04_tela_free_failure_blocks_and_recovers(self):
        """R2-04: 共存模式下 tela /free 500 应重试并阻断原生推理，恢复后继续。"""
        calls = []

        class Comfy30Executor:
            def __init__(self):
                self.success = True
                self.history_result = {"outputs": {"old": 1}, "meta": {}}
                self.status_messages = []

            def add_message(self, event, data, broadcast=False):
                self.status_messages.append((event, data))

            def execute(self, prompt, prompt_id, extra_data=None, execute_outputs=None):
                return asyncio.run(
                    self.execute_async(prompt, prompt_id, extra_data, execute_outputs)
                )

            async def execute_async(
                self, prompt, prompt_id, extra_data=None, execute_outputs=None
            ):
                calls.append(prompt_id)
                self.success = True
                self.history_result = {"outputs": {prompt_id: True}, "meta": {}}
                return None

        # 1. 持续返回 500：原执行器调用次数必须为 0，旧输出被清空，不抛异常杀线程。
        self.tela.status = 500
        _load_handoff_module(Comfy30Executor, self.mm, self.tela.url)
        executor = Comfy30Executor()
        native_prompt = {"1": {"class_type": "UNETLoader", "inputs": {}}}

        with self.assertLogs("tela_vram_handoff", level="ERROR"):
            executor.execute(native_prompt, "fail-500")

        self.assertEqual(calls, [])
        self.assertFalse(executor.success)
        self.assertEqual(executor.history_result, {"outputs": {}, "meta": {}})
        self.assertEqual(executor.status_messages[0][0], "execution_error")

        # 2. 恢复 200 后，下一条任务正常完成。
        self.tela.status = 200
        executor.execute(native_prompt, "ok-after-500")
        self.assertEqual(calls, ["ok-after-500"])
        self.assertTrue(executor.success)
        self.assertEqual(
            executor.history_result, {"outputs": {"ok-after-500": True}, "meta": {}}
        )

    def test_r2_05_unload_exception_does_not_kill_worker_sync_and_async(self):
        """R2-05: 预卸载抛异常时记录失败、清空旧输出并允许下一条任务继续执行。"""
        # 1. 异步入口（ComfyUI 0.30.2）
        async_calls = []

        class AsyncComfyExecutor:
            def __init__(self):
                self.success = True
                self.history_result = {"outputs": {"stale": "yes"}, "meta": {}}
                self.status_messages = []

            def add_message(self, event, data, broadcast=False):
                self.status_messages.append((event, data))

            def execute(self, prompt, prompt_id, extra_data=None, execute_outputs=None):
                return asyncio.run(
                    self.execute_async(prompt, prompt_id, extra_data, execute_outputs)
                )

            async def execute_async(
                self, prompt, prompt_id, extra_data=None, execute_outputs=None
            ):
                async_calls.append(prompt_id)
                self.success = True
                self.history_result = {"outputs": {prompt_id: "ok"}, "meta": {}}

        self.mm.unload_all_models.side_effect = [RuntimeError("cuda busy"), None]
        _load_handoff_module(AsyncComfyExecutor, self.mm, self.tela.url)
        exec_async = AsyncComfyExecutor()
        tela_prompt = {"1": {"class_type": "TelaVideoRender", "inputs": {}}}

        with self.assertLogs("tela_vram_handoff", level="ERROR"):
            exec_async.execute(tela_prompt, "t-fail")
        self.assertEqual(async_calls, [])
        self.assertFalse(exec_async.success)
        self.assertEqual(exec_async.history_result, {"outputs": {}, "meta": {}})

        exec_async.execute(tela_prompt, "t-ok")
        self.assertEqual(async_calls, ["t-ok"])
        self.assertTrue(exec_async.success)

        # 2. 纯同步入口
        sync_calls = []

        class SyncComfyExecutor:
            def __init__(self):
                self.success = True
                self.history_result = {"outputs": {"stale": "yes"}, "meta": {}}
                self.status_messages = []

            def add_message(self, event, data, broadcast=False):
                self.status_messages.append((event, data))

            def execute(self, prompt, prompt_id, extra_data=None, execute_outputs=None):
                sync_calls.append(prompt_id)
                self.success = True
                self.history_result = {"outputs": {prompt_id: "ok"}, "meta": {}}

        self.mm.unload_all_models.side_effect = [RuntimeError("cuda busy"), None]
        _load_handoff_module(SyncComfyExecutor, self.mm, self.tela.url)
        exec_sync = SyncComfyExecutor()

        with self.assertLogs("tela_vram_handoff", level="ERROR"):
            exec_sync.execute(tela_prompt, "s-fail")
        self.assertEqual(sync_calls, [])
        self.assertFalse(exec_sync.success)
        self.assertEqual(exec_sync.history_result, {"outputs": {}, "meta": {}})

        exec_sync.execute(tela_prompt, "s-ok")
        self.assertEqual(sync_calls, ["s-ok"])
        self.assertTrue(exec_sync.success)


if __name__ == "__main__":
    unittest.main()
