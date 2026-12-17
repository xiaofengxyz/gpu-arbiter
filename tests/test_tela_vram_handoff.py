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

    def test_r3_05_06_state_and_sync_free_routes(self):
        """R3-05 & R3-06: 验证只读运行态 /state、工作线程同步卸载 /free 及无调度入口返回 503。"""
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer

        class AsyncComfyExecutor:
            async def execute_async(
                self, prompt, prompt_id, extra_data=None, execute_outputs=None
            ):
                return prompt_id

        # 1. 无 prompt_queue / 无运行中事件循环时，/free 必须返回 503 拒绝从 HTTP 线程直接卸载。
        ps_no_worker = SimpleNamespace(app=web.Application(), routes=web.RouteTableDef())
        modules_no_worker = {
            "execution": SimpleNamespace(PromptExecutor=AsyncComfyExecutor),
            "comfy": SimpleNamespace(model_management=self.mm),
            "comfy.model_management": self.mm,
            "server": SimpleNamespace(
                PromptServer=SimpleNamespace(instance=ps_no_worker)
            ),
        }
        spec0 = importlib.util.spec_from_file_location(
            "tela_vram_handoff_no_worker_test",
            "comfyui_hook/tela_vram_handoff/__init__.py",
        )
        mod0 = importlib.util.module_from_spec(spec0)
        with patch.dict(sys.modules, modules_no_worker), patch.dict(
            "os.environ", {"TELA_UPSTREAM": self.tela.url}
        ):
            spec0.loader.exec_module(mod0)
        ps_no_worker.app.add_routes(ps_no_worker.routes)

        async def _verify_no_worker():
            async with TestClient(TestServer(ps_no_worker.app)) as client:
                st = await (await client.get("/tela_vram_handoff/state")).json()
                self.assertFalse(st["sync_free_supported"])
                resp = await client.post("/tela_vram_handoff/free")
                self.assertEqual(resp.status, 503)
                self.mm.unload_all_models.assert_not_called()

        asyncio.run(_verify_no_worker())

        # 2. 带真实 ComfyUI 风格工作线程的 prompt_queue（模拟 main.py:400 get_flags 轮询）。
        class FakePromptQueue:
            def __init__(self):
                self._cond = threading.Condition()
                self._flags = {}
                self.remaining = 0

            def set_flag(self, name, value):
                with self._cond:
                    self._flags[name] = value
                    self._cond.notify_all()

            def get_flags(self):
                with self._cond:
                    f = dict(self._flags)
                    self._flags.clear()
                    return f

            def get_tasks_remaining(self):
                return self.remaining

            def wait_for_flag(self, timeout=0.05):
                with self._cond:
                    if not self._flags:
                        self._cond.wait(timeout=timeout)

        class AsyncComfyExecutor2:
            async def execute_async(
                self, prompt, prompt_id, extra_data=None, execute_outputs=None
            ):
                return prompt_id

        pq = FakePromptQueue()
        ps = SimpleNamespace(
            app=web.Application(), routes=web.RouteTableDef(), prompt_queue=pq
        )
        modules = {
            "execution": SimpleNamespace(PromptExecutor=AsyncComfyExecutor2),
            "comfy": SimpleNamespace(model_management=self.mm),
            "comfy.model_management": self.mm,
            "server": SimpleNamespace(PromptServer=SimpleNamespace(instance=ps)),
        }
        spec = importlib.util.spec_from_file_location(
            "tela_vram_handoff_routes_test",
            "comfyui_hook/tela_vram_handoff/__init__.py",
        )
        mod = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, modules), patch.dict(
            "os.environ", {"TELA_UPSTREAM": self.tela.url}
        ):
            spec.loader.exec_module(mod)

        self.assertTrue(mod._ROUTES_REGISTERED)
        ps.app.add_routes(ps.routes)

        stop_worker = threading.Event()
        worker_tid = []

        def _worker_loop():
            worker_tid.append(threading.get_ident())
            while not stop_worker.is_set():
                pq.wait_for_flag(timeout=0.02)
                pq.get_flags()

        t = threading.Thread(target=_worker_loop, daemon=True)
        t.start()
        self.addCleanup(lambda: (stop_worker.set(), t.join(timeout=2)))

        unload_tids = []
        self.mm.unload_all_models.side_effect = lambda: unload_tids.append(
            threading.get_ident()
        )

        async def _verify():
            async with TestClient(TestServer(ps.app)) as client:
                resp = await client.get("/tela_vram_handoff/state")
                self.assertEqual(resp.status, 200)
                data = await resp.json()
                self.assertTrue(data["installed"])
                self.assertEqual(data["target"], "execute_async")
                self.assertEqual(data["version"], "3")
                self.assertTrue(data["sync_free_supported"])

                # 卸载干净时 /free 返回 200 且确认在工作线程执行。
                self.mm.loaded_models.return_value = []
                resp_ok = await client.post("/tela_vram_handoff/free")
                self.assertEqual(resp_ok.status, 200)
                self.assertTrue((await resp_ok.json())["unloaded"])
                self.assertEqual(unload_tids, [worker_tid[0]])

                # GPU 上仍有模型残留时返回 500，不假报成功。
                gpu_model = MagicMock()
                gpu_model.current_loaded_device.return_value.type = "cuda"
                self.mm.loaded_models.return_value = [gpu_model]
                with self.assertLogs("tela_vram_handoff", level="ERROR"):
                    resp_fail = await client.post("/tela_vram_handoff/free")
                self.assertEqual(resp_fail.status, 500)
                self.assertFalse((await resp_fail.json())["unloaded"])

        asyncio.run(_verify())

    def test_r4_01_sync_free_mutual_exclusion_and_ordering(self):
        """R4-01: 推理中拒绝同步卸载(409)；重叠卸载拒绝(409)；卸载与新任务严格串行。"""
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer

        events = []
        prompt_entered = threading.Event()
        prompt_release = threading.Event()

        class PausableExecutor:
            def execute(self, prompt, prompt_id, extra_data=None, execute_outputs=None):
                return asyncio.run(
                    self.execute_async(prompt, prompt_id, extra_data, execute_outputs)
                )

            async def execute_async(
                self, prompt, prompt_id, extra_data=None, execute_outputs=None
            ):
                events.append(f"start:{prompt_id}")
                if prompt_id == "p1":
                    prompt_entered.set()
                    await asyncio.to_thread(prompt_release.wait, 5)
                events.append(f"end:{prompt_id}")
                return prompt_id

        class FakePromptQueue:
            def __init__(self):
                self._cond = threading.Condition()
                self._flags = {}

            def set_flag(self, name, value):
                with self._cond:
                    self._flags[name] = value
                    self._cond.notify_all()

            def get_flags(self):
                with self._cond:
                    f = dict(self._flags)
                    self._flags.clear()
                    return f

            def get_tasks_remaining(self):
                return 0

            def wait_for_flag(self, timeout=0.05):
                with self._cond:
                    if not self._flags:
                        self._cond.wait(timeout=timeout)

        pq = FakePromptQueue()
        ps = SimpleNamespace(
            app=web.Application(), routes=web.RouteTableDef(), prompt_queue=pq
        )
        modules = {
            "execution": SimpleNamespace(PromptExecutor=PausableExecutor),
            "comfy": SimpleNamespace(model_management=self.mm),
            "comfy.model_management": self.mm,
            "server": SimpleNamespace(PromptServer=SimpleNamespace(instance=ps)),
        }
        spec = importlib.util.spec_from_file_location(
            "tela_vram_handoff_r4_01_test",
            "comfyui_hook/tela_vram_handoff/__init__.py",
        )
        mod = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, modules), patch.dict(
            "os.environ", {"TELA_UPSTREAM": self.tela.url}
        ):
            spec.loader.exec_module(mod)
        ps.app.add_routes(ps.routes)

        stop_worker = threading.Event()

        def _worker_loop():
            while not stop_worker.is_set():
                pq.wait_for_flag(timeout=0.02)
                pq.get_flags()

        worker_thread = threading.Thread(target=_worker_loop, daemon=True)
        worker_thread.start()
        self.addCleanup(lambda: (stop_worker.set(), worker_thread.join(timeout=2)))

        executor = PausableExecutor()
        native_prompt = {"1": {"class_type": "UNETLoader", "inputs": {}}}

        async def _verify():
            async with TestClient(TestServer(ps.app)) as client:
                # 1. 启动一条推理任务并在内部暂停；期间调用 /free 必须返回 409 且不调用卸载。
                p1_thread = threading.Thread(
                    target=lambda: executor.execute(native_prompt, "p1"), daemon=True
                )
                p1_thread.start()
                self.assertTrue(await asyncio.to_thread(prompt_entered.wait, 2))

                resp_busy = await client.post("/tela_vram_handoff/free")
                self.assertEqual(resp_busy.status, 409)
                self.mm.unload_all_models.assert_not_called()

                # 2. 放行 p1 结束，再调用 /free 应返回 200。
                prompt_release.set()
                await asyncio.to_thread(p1_thread.join, 2)
                self.mm.loaded_models.return_value = []
                resp_idle = await client.post("/tela_vram_handoff/free")
                self.assertEqual(resp_idle.status, 200)
                self.assertTrue((await resp_idle.json())["unloaded"])

                # 3. 模拟耗时卸载：卸载期间并发第二个 /free 被拒(409)，新任务 p2 必须等待卸载结束。
                events.clear()
                unload_started = threading.Event()
                unload_release = threading.Event()

                def _slow_unload():
                    events.append("unload_start")
                    unload_started.set()
                    unload_release.wait(5)
                    events.append("unload_end")

                self.mm.unload_all_models.side_effect = _slow_unload

                free_task = asyncio.create_task(client.post("/tela_vram_handoff/free"))
                self.assertTrue(await asyncio.to_thread(unload_started.wait, 2))

                # 并发第二个 /free -> 409 Conflict
                resp_overlap = await client.post("/tela_vram_handoff/free")
                self.assertEqual(resp_overlap.status, 409)

                # 同时在另一个线程提交新任务 p2 -> 必须阻塞直到卸载完成
                p2_thread = threading.Thread(
                    target=lambda: executor.execute(native_prompt, "p2"), daemon=True
                )
                p2_thread.start()
                await asyncio.sleep(0.05)
                self.assertEqual(events, ["unload_start"])

                # 放行卸载 -> 必须先完成 unload_end，再执行 p2
                unload_release.set()
                resp_free1 = await free_task
                self.assertEqual(resp_free1.status, 200)
                await asyncio.to_thread(p2_thread.join, 2)

                self.assertEqual(
                    events, ["unload_start", "unload_end", "start:p2", "end:p2"]
                )

        asyncio.run(_verify())

    def test_r5_01_cancel_during_admission_does_not_leak_running_state(self):
        """R5-01: 覆盖取消发生在取得所有权前、卸载进行中、以及已取得所有权但协程尚未返回三种情形。"""
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer

        calls = []

        class SimpleAsyncExecutor:
            async def execute_async(
                self, prompt, prompt_id, extra_data=None, execute_outputs=None
            ):
                calls.append(prompt_id)
                return prompt_id

        class FakePromptQueue:
            def __init__(self):
                self._cond = threading.Condition()
                self._flags = {}

            def set_flag(self, name, value):
                with self._cond:
                    self._flags[name] = value
                    self._cond.notify_all()

            def get_flags(self):
                with self._cond:
                    f = dict(self._flags)
                    self._flags.clear()
                    return f

            def get_tasks_remaining(self):
                return 0

            def wait_for_flag(self, timeout=0.05):
                with self._cond:
                    if not self._flags:
                        self._cond.wait(timeout=timeout)

        pq = FakePromptQueue()
        ps = SimpleNamespace(
            app=web.Application(), routes=web.RouteTableDef(), prompt_queue=pq
        )
        modules = {
            "execution": SimpleNamespace(PromptExecutor=SimpleAsyncExecutor),
            "comfy": SimpleNamespace(model_management=self.mm),
            "comfy.model_management": self.mm,
            "server": SimpleNamespace(PromptServer=SimpleNamespace(instance=ps)),
        }
        spec = importlib.util.spec_from_file_location(
            "tela_vram_handoff_r5_01_test",
            "comfyui_hook/tela_vram_handoff/__init__.py",
        )
        mod = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, modules), patch.dict(
            "os.environ", {"TELA_UPSTREAM": self.tela.url}
        ):
            spec.loader.exec_module(mod)
        ps.app.add_routes(ps.routes)

        stop_worker = threading.Event()

        def _worker_loop():
            while not stop_worker.is_set():
                pq.wait_for_flag(timeout=0.02)
                pq.get_flags()

        worker_thread = threading.Thread(target=_worker_loop, daemon=True)
        worker_thread.start()
        self.addCleanup(lambda: (stop_worker.set(), worker_thread.join(timeout=2)))

        executor = SimpleAsyncExecutor()
        native_prompt = {"1": {"class_type": "UNETLoader", "inputs": {}}}

        async def _verify():
            async with TestClient(TestServer(ps.app)) as client:
                # 场景 A & C：卸载正在进行中，任务等待准入时被取消。
                unload_started = threading.Event()
                unload_release = threading.Event()

                def _blocking_unload():
                    unload_started.set()
                    unload_release.wait(5)

                self.mm.unload_all_models.side_effect = _blocking_unload
                self.mm.loaded_models.return_value = []

                free_task = asyncio.create_task(client.post("/tela_vram_handoff/free"))
                self.assertTrue(await asyncio.to_thread(unload_started.wait, 2))

                waiting_prompt = asyncio.create_task(
                    executor.execute_async(native_prompt, "cancelled-before-acquire")
                )
                await asyncio.sleep(0.05)

                # 在卸载完成前取消等待准入的任务
                waiting_prompt.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await waiting_prompt

                # 卸载状态不应被取消路径破坏，仍为 unloading
                self.assertEqual(mod._phase, "unloading")

                # 放行卸载完成后，状态必须稳定回到 idle，绝无迟到线程抢占 running
                unload_release.set()
                resp_free = await free_task
                self.assertEqual(resp_free.status, 200)
                await asyncio.sleep(0.05)
                self.assertEqual(mod._phase, "idle")
                self.assertEqual(calls, [])

                # 场景 B：后台线程已经取得 running 所有权，但主协程在 to_thread 返回时被取消。
                self.mm.unload_all_models.side_effect = None
                orig_to_thread = mod.asyncio.to_thread

                async def _acquired_then_cancelled(fn, *args, **kwargs):
                    if fn is mod._enter_running_with_ticket:
                        # 真实在线程中取得 running 所有权，随后模拟主协程收到 CancelledError。
                        acquired = await orig_to_thread(fn, *args, **kwargs)
                        self.assertTrue(acquired)
                        self.assertEqual(mod._phase, "running")
                        raise asyncio.CancelledError()
                    return await orig_to_thread(fn, *args, **kwargs)

                with patch.object(mod.asyncio, "to_thread", _acquired_then_cancelled):
                    with self.assertRaises(asyncio.CancelledError):
                        await executor.execute_async(
                            native_prompt, "cancelled-after-acquire"
                        )

                # 取消路径必须已释放所有权
                self.assertEqual(mod._phase, "idle")
                self.assertEqual(calls, [])

                # 验证恢复后 /free 可成功，且后续两条任务均能正常执行。
                resp_free2 = await client.post("/tela_vram_handoff/free")
                self.assertEqual(resp_free2.status, 200)
                self.assertEqual(
                    await executor.execute_async(native_prompt, "after-1"), "after-1"
                )
                self.assertEqual(
                    await executor.execute_async(native_prompt, "after-2"), "after-2"
                )
                self.assertEqual(calls, ["after-1", "after-2"])
                self.assertEqual(mod._phase, "idle")

        asyncio.run(_verify())

    def test_r6_01_cancel_unload_handler_before_and_during_claim(self):
        """R6-01: 覆盖领取前取消（撤销且无迟到卸载）、卸载中取消（保持 unloading）与临界区竞态。"""
        from aiohttp import web

        calls = []

        class SimpleAsyncExecutor:
            async def execute_async(
                self, prompt, prompt_id, extra_data=None, execute_outputs=None
            ):
                calls.append(("render", prompt_id))
                return prompt_id

        class ManualPromptQueue:
            def __init__(self):
                self.flags = {}

            def set_flag(self, name, value):
                self.flags[name] = value

            def get_flags(self):
                f = dict(self.flags)
                self.flags.clear()
                return f

            def get_tasks_remaining(self):
                return 0

        pq = ManualPromptQueue()
        ps = SimpleNamespace(
            app=web.Application(), routes=web.RouteTableDef(), prompt_queue=pq
        )
        modules = {
            "execution": SimpleNamespace(PromptExecutor=SimpleAsyncExecutor),
            "comfy": SimpleNamespace(model_management=self.mm),
            "comfy.model_management": self.mm,
            "server": SimpleNamespace(PromptServer=SimpleNamespace(instance=ps)),
        }
        spec = importlib.util.spec_from_file_location(
            "tela_vram_handoff_r6_01_test",
            "comfyui_hook/tela_vram_handoff/__init__.py",
        )
        mod = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, modules), patch.dict(
            "os.environ", {"TELA_UPSTREAM": self.tela.url}
        ):
            spec.loader.exec_module(mod)

        # 直接取出注册的 POST /tela_vram_handoff/free 路由处理协程以便确定性取消。
        free_handler = None
        for route in ps.routes:
            if getattr(route, "path", None) == "/tela_vram_handoff/free":
                free_handler = route.handler
                break
        self.assertIsNotNone(free_handler)

        executor = SimpleAsyncExecutor()
        native_prompt = {"1": {"class_type": "UNETLoader", "inputs": {}}}

        async def _verify():
            # 场景 1：工作线程尚未领取，直接取消 /free 处理协程。
            self.mm.unload_all_models.side_effect = lambda: calls.append(("unload", None))
            self.mm.loaded_models.return_value = []

            handler_task = asyncio.create_task(free_handler(None))
            await asyncio.sleep(0.05)
            self.assertEqual(mod._phase, "unloading")
            self.assertIsNotNone(mod._pending_unload)

            handler_task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await handler_task

            # 请求已撤销，状态复位为 idle，且工作线程后续调用 get_flags 不再触发卸载也不留 unload_models 标志。
            self.assertEqual(mod._phase, "idle")
            self.assertIsNone(mod._pending_unload)
            leftover_flags = pq.get_flags()
            self.assertNotIn("unload_models", leftover_flags)
            self.assertEqual(calls, [])

            # 场景 2：工作线程已领取并进入卸载中，再取消 /free 处理协程。
            unload_entered = threading.Event()
            unload_release = threading.Event()

            def _blocking_unload():
                calls.append(("unload_start", None))
                unload_entered.set()
                unload_release.wait(5)
                calls.append(("unload_end", None))

            self.mm.unload_all_models.side_effect = _blocking_unload

            handler_task2 = asyncio.create_task(free_handler(None))
            await asyncio.sleep(0.05)
            # 由模拟工作线程领取并开始执行卸载
            worker_t = threading.Thread(target=pq.get_flags, daemon=True)
            worker_t.start()
            self.assertTrue(await asyncio.to_thread(unload_entered.wait, 2))

            # 此时取消 HTTP 处理协程 -> 状态必须仍保持 unloading！
            handler_task2.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await handler_task2
            self.assertEqual(mod._phase, "unloading")

            # 卸载未完成前，新任务必须等待，第二个 /free 返回 409。
            resp_409 = await free_handler(None)
            self.assertEqual(resp_409.status, 409)

            next_task = asyncio.create_task(
                executor.execute_async(native_prompt, "wait-after-cancelled-free")
            )
            await asyncio.sleep(0.05)
            self.assertEqual(calls, [("unload_start", None)])

            # 放行工作线程完成卸载 -> 状态回到 idle，新任务随后完成。
            unload_release.set()
            await asyncio.to_thread(worker_t.join, 2)
            self.assertEqual(await next_task, "wait-after-cancelled-free")
            self.assertEqual(
                calls,
                [
                    ("unload_start", None),
                    ("unload_end", None),
                    ("render", "wait-after-cancelled-free"),
                ],
            )
            self.assertEqual(mod._phase, "idle")

            # 场景 3：恢复后 /free 与连续两条任务均正常执行。
            calls.clear()
            self.mm.unload_all_models.side_effect = lambda: calls.append(("unload", None))
            handler_task3 = asyncio.create_task(free_handler(None))
            await asyncio.sleep(0.05)
            pq.get_flags()
            resp_ok = await handler_task3
            self.assertEqual(resp_ok.status, 200)
            self.assertEqual(await executor.execute_async(native_prompt, "ok-1"), "ok-1")
            self.assertEqual(await executor.execute_async(native_prompt, "ok-2"), "ok-2")
            self.assertEqual(
                calls, [("unload", None), ("render", "ok-1"), ("render", "ok-2")]
            )
            self.assertEqual(mod._phase, "idle")

        asyncio.run(_verify())

    def test_r7_01_cancelled_hook_does_not_swallow_native_unload_flag(self):
        """R7-01: 取消未领取的 Hook 卸载请求不得吞掉原生 unload_models / free_memory 标志。"""
        from aiohttp import web

        class SimpleAsyncExecutor:
            async def execute_async(
                self, prompt, prompt_id, extra_data=None, execute_outputs=None
            ):
                return prompt_id

        class ManualPromptQueue:
            def __init__(self):
                self.flags = {}

            def set_flag(self, name, value):
                self.flags[name] = value

            def get_flags(self):
                f = dict(self.flags)
                self.flags.clear()
                return f

            def get_tasks_remaining(self):
                return 0

        pq = ManualPromptQueue()
        ps = SimpleNamespace(
            app=web.Application(), routes=web.RouteTableDef(), prompt_queue=pq
        )
        modules = {
            "execution": SimpleNamespace(PromptExecutor=SimpleAsyncExecutor),
            "comfy": SimpleNamespace(model_management=self.mm),
            "comfy.model_management": self.mm,
            "server": SimpleNamespace(PromptServer=SimpleNamespace(instance=ps)),
        }
        spec = importlib.util.spec_from_file_location(
            "tela_vram_handoff_r7_01_test",
            "comfyui_hook/tela_vram_handoff/__init__.py",
        )
        mod = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, modules), patch.dict(
            "os.environ", {"TELA_UPSTREAM": self.tela.url}
        ):
            spec.loader.exec_module(mod)

        free_handler = None
        for route in ps.routes:
            if getattr(route, "path", None) == "/tela_vram_handoff/free":
                free_handler = route.handler
                break
        self.assertIsNotNone(free_handler)

        async def _cancel_unclaimed_hook():
            t = asyncio.create_task(free_handler(None))
            await asyncio.sleep(0.03)
            t.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await t
            self.assertEqual(mod._phase, "idle")

        async def _verify():
            self.mm.loaded_models.return_value = []

            # 1. 取消未领取 Hook 请求且无原生请求 -> 返回空字典，零卸载。
            await _cancel_unclaimed_hook()
            self.assertEqual(pq.get_flags(), {})
            self.mm.unload_all_models.assert_not_called()

            # 2. 取消未领取 Hook 请求后，原生仅设置 unload_models=True -> 必须完整保留！
            await _cancel_unclaimed_hook()
            pq.set_flag("unload_models", True)
            delivered = pq.get_flags()
            self.assertEqual(delivered, {"unload_models": True})
            self.mm.unload_all_models.assert_not_called()

            # 3. 取消未领取 Hook 请求后，原生同时设置 unload_models 与 free_memory -> 均保留！
            await _cancel_unclaimed_hook()
            pq.set_flag("unload_models", True)
            pq.set_flag("free_memory", True)
            delivered2 = pq.get_flags()
            self.assertEqual(
                delivered2, {"unload_models": True, "free_memory": True}
            )
            self.mm.unload_all_models.assert_not_called()

            # 4. 取消旧 Hook 请求后，紧接着既有原生 unload_models=True 又有新 Hook 请求 -> 互不干扰！
            await _cancel_unclaimed_hook()
            pq.set_flag("unload_models", True)
            new_hook_task = asyncio.create_task(free_handler(None))
            await asyncio.sleep(0.03)
            delivered3 = pq.get_flags()
            resp = await new_hook_task
            self.assertEqual(resp.status, 200)
            self.assertEqual(delivered3, {"unload_models": True})
            self.mm.unload_all_models.assert_called_once()

        asyncio.run(_verify())

    def test_r8_01_single_worker_thread_unload_and_enqueue_race(self):
        """R8-01: 真实单工作线程下，/free 检查空闲后新任务抢先入队也不应超时自锁。"""
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer

        events = []
        done_prompts = {}
        done_cond = threading.Condition()

        class ComfyStylePromptQueue:
            """模拟 ComfyUI 0.30.2 PromptQueue 的单锁等待/唤醒语义。"""

            def __init__(self):
                self.mutex = threading.RLock()
                self.not_empty = threading.Condition(self.mutex)
                self.queue = []
                self.currently_running = {}
                self.flags = {}
                self._next_id = 1
                self.on_set_flag_hook = None

            def put(self, prompt_id, prompt):
                with self.mutex:
                    self.queue.append((prompt_id, prompt))
                    self.not_empty.notify()

            def get(self, timeout=None):
                with self.not_empty:
                    while len(self.queue) == 0 and not self.flags:
                        self.not_empty.wait(timeout=timeout)
                        if timeout is not None and len(self.queue) == 0:
                            return None
                    if len(self.queue) == 0:
                        return None
                    item = self.queue.pop(0)
                    item_id = self._next_id
                    self._next_id += 1
                    self.currently_running[item_id] = item
                    return (item, item_id)

            def task_done(self, item_id):
                with self.mutex:
                    item = self.currently_running.pop(item_id, None)
                if item is not None:
                    with done_cond:
                        done_prompts[item[0]] = True
                        done_cond.notify_all()

            def get_tasks_remaining(self):
                with self.mutex:
                    return len(self.queue) + len(self.currently_running)

            def set_flag(self, name, data):
                with self.mutex:
                    self.flags[name] = data
                    if callable(self.on_set_flag_hook):
                        # 在工作线程消费唤醒前注入竞态新任务！
                        cb = self.on_set_flag_hook
                        self.on_set_flag_hook = None
                        cb()
                    self.not_empty.notify()

            def get_flags(self):
                with self.mutex:
                    f = dict(self.flags)
                    self.flags.clear()
                    return f

        class SingleWorkerExecutor:
            def execute(self, prompt, prompt_id, extra_data=None, execute_outputs=None):
                return asyncio.run(
                    self.execute_async(prompt, prompt_id, extra_data, execute_outputs)
                )

            async def execute_async(
                self, prompt, prompt_id, extra_data=None, execute_outputs=None
            ):
                events.append(("render", prompt_id))
                return prompt_id

        pq = ComfyStylePromptQueue()
        ps = SimpleNamespace(
            app=web.Application(), routes=web.RouteTableDef(), prompt_queue=pq
        )
        modules = {
            "execution": SimpleNamespace(PromptExecutor=SingleWorkerExecutor),
            "comfy": SimpleNamespace(model_management=self.mm),
            "comfy.model_management": self.mm,
            "server": SimpleNamespace(PromptServer=SimpleNamespace(instance=ps)),
        }
        spec = importlib.util.spec_from_file_location(
            "tela_vram_handoff_r8_01_test",
            "comfyui_hook/tela_vram_handoff/__init__.py",
        )
        mod = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, modules), patch.dict(
            "os.environ", {"TELA_UPSTREAM": self.tela.url}
        ):
            spec.loader.exec_module(mod)
        ps.app.add_routes(ps.routes)

        # 缩短超时便于快速暴露任何自锁回归。
        mod._SYNC_UNLOAD_TIMEOUT_SEC = 1.5
        self.mm.loaded_models.return_value = []
        self.mm.unload_all_models.side_effect = lambda: events.append(("unload", None))

        executor = SingleWorkerExecutor()
        native_prompt = {"1": {"class_type": "UNETLoader", "inputs": {}}}
        stop_worker = threading.Event()
        native_flags_seen = []

        def _prompt_worker():
            while not stop_worker.is_set():
                queue_item = pq.get(timeout=0.05)
                if queue_item is not None:
                    (prompt_id, prompt), item_id = queue_item
                    executor.execute(prompt, prompt_id)
                    pq.task_done(item_id)
                flags = pq.get_flags()
                if flags.get("unload_models"):
                    native_flags_seen.append(flags)

        wt = threading.Thread(target=_prompt_worker, daemon=True)
        wt.start()
        self.addCleanup(lambda: (stop_worker.set(), wt.join(timeout=2)))

        def _wait_prompt(pid, timeout=2.0):
            with done_cond:
                return done_cond.wait_for(lambda: pid in done_prompts, timeout=timeout)

        async def _verify():
            async with TestClient(TestServer(ps.app)) as client:
                # 1. 核心 R8-01 竞争：/free 检查空闲后、工作线程消费通知前，新任务抢先入队！
                pq.on_set_flag_hook = lambda: pq.put("race-prompt", native_prompt)

                resp = await client.post("/tela_vram_handoff/free")
                self.assertEqual(resp.status, 200)
                self.assertTrue((await resp.json())["unloaded"])

                self.assertTrue(await asyncio.to_thread(_wait_prompt, "race-prompt"))
                # 严格先完成卸载，再执行一次新任务，且队列归零。
                self.assertEqual(
                    events, [("unload", None), ("render", "race-prompt")]
                )
                self.assertEqual(pq.get_tasks_remaining(), 0)
                self.assertEqual(mod._phase, "idle")

                # 2. 交替请求 + 原生 unload_models 同批到达 + 无新任务卸载。
                events.clear()
                pq.set_flag("unload_models", True)
                pq.on_set_flag_hook = lambda: pq.put("after-native", native_prompt)
                resp2 = await client.post("/tela_vram_handoff/free")
                self.assertEqual(resp2.status, 200)
                self.assertTrue(await asyncio.to_thread(_wait_prompt, "after-native"))
                self.assertEqual(
                    events, [("unload", None), ("render", "after-native")]
                )
                self.assertTrue(any(f.get("unload_models") for f in native_flags_seen))

                # 3. 无新任务时独立卸载正常完成。
                events.clear()
                resp3 = await client.post("/tela_vram_handoff/free")
                self.assertEqual(resp3.status, 200)
                self.assertEqual(events, [("unload", None)])
                self.assertEqual(mod._phase, "idle")

        asyncio.run(_verify())

    def test_r8_01_async_worker_loop_on_change_wakes_deferred_prompt(self):
        """ComfyUI 0.48+ 异步 prompt_worker_loop 下，卸载期间暂缓的新任务应在卸载完成后立即被唤醒执行。"""
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer

        events = []
        done_prompts = {}
        done_cond = threading.Condition()

        class AsyncLoopPromptQueue:
            """模拟 ComfyUI 0.48.2 PromptQueue：on_change 驱动 asyncio.Event + get(timeout=0)。"""

            def __init__(self):
                self.mutex = threading.RLock()
                self.not_empty = threading.Condition(self.mutex)
                self.queue = []
                self.currently_running = {}
                self.flags = {}
                self.on_change = lambda: None
                self._next_id = 1
                self.on_set_flag_hook = None

            def put(self, prompt_id, prompt):
                with self.mutex:
                    self.queue.append((prompt_id, prompt))
                    self.not_empty.notify()
                    self.on_change()

            def get(self, timeout=None):
                with self.not_empty:
                    if len(self.queue) == 0:
                        return None
                    item = self.queue.pop(0)
                    item_id = self._next_id
                    self._next_id += 1
                    self.currently_running[item_id] = item
                    return (item, item_id)

            def task_done(self, item_id):
                with self.mutex:
                    item = self.currently_running.pop(item_id, None)
                    self.on_change()
                if item is not None:
                    with done_cond:
                        done_prompts[item[0]] = True
                        done_cond.notify_all()

            def get_tasks_remaining(self):
                with self.mutex:
                    return len(self.queue) + len(self.currently_running)

            def set_flag(self, name, data):
                with self.mutex:
                    self.flags[name] = data
                    if callable(self.on_set_flag_hook):
                        cb = self.on_set_flag_hook
                        self.on_set_flag_hook = None
                        cb()
                    self.not_empty.notify()
                    self.on_change()

            def get_flags(self):
                with self.mutex:
                    f = dict(self.flags)
                    self.flags.clear()
                    return f

        class AsyncLoopExecutor:
            async def execute_async(
                self, prompt, prompt_id, extra_data=None, execute_outputs=None
            ):
                # 核实 extra_data=None 时包装器会补全为 dict，避免 0.48.2 extra_data.get 报 AttributeError。
                self.last_extra_data = extra_data
                events.append(("render", prompt_id))
                return prompt_id

        pq = AsyncLoopPromptQueue()
        ps = SimpleNamespace(
            app=web.Application(), routes=web.RouteTableDef(), prompt_queue=pq
        )
        modules = {
            "execution": SimpleNamespace(PromptExecutor=AsyncLoopExecutor),
            "comfy": SimpleNamespace(model_management=self.mm),
            "comfy.model_management": self.mm,
            "server": SimpleNamespace(PromptServer=SimpleNamespace(instance=ps)),
        }
        spec = importlib.util.spec_from_file_location(
            "tela_vram_handoff_048_loop_test",
            "comfyui_hook/tela_vram_handoff/__init__.py",
        )
        mod = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, modules), patch.dict(
            "os.environ", {"TELA_UPSTREAM": self.tela.url}
        ):
            spec.loader.exec_module(mod)
        ps.app.add_routes(ps.routes)

        mod._SYNC_UNLOAD_TIMEOUT_SEC = 1.5
        self.mm.loaded_models.return_value = []
        self.mm.unload_all_models.side_effect = lambda: events.append(("unload", None))

        executor = AsyncLoopExecutor()
        native_prompt = {"1": {"class_type": "UNETLoader", "inputs": {}}}
        stop_worker = threading.Event()
        worker_ready = threading.Event()
        worker_loop_ref = [None]

        def _worker_thread():
            async def _prompt_worker_loop():
                changed = asyncio.Event()
                loop = asyncio.get_running_loop()
                worker_loop_ref[0] = loop
                pq.on_change = lambda: loop.call_soon_threadsafe(changed.set)
                worker_ready.set()
                while not stop_worker.is_set():
                    queue_item = pq.get(timeout=0)
                    if queue_item is not None:
                        (prompt_id, prompt), item_id = queue_item
                        await executor.execute_async(prompt, prompt_id)
                        pq.task_done(item_id)
                        continue
                    pq.get_flags()
                    try:
                        # 模拟 ComfyUI 0.48.2 的长休眠（1000s），若卸载后未触发 on_change 必超时失败。
                        await asyncio.wait_for(changed.wait(), 1000.0)
                    except asyncio.TimeoutError:
                        pass
                    changed.clear()

            asyncio.run(_prompt_worker_loop())

        wt = threading.Thread(target=_worker_thread, daemon=True)
        wt.start()
        self.assertTrue(worker_ready.wait(timeout=2.0))

        def _stop():
            stop_worker.set()
            if worker_loop_ref[0] is not None and worker_loop_ref[0].is_running():
                pq.on_change()
            wt.join(timeout=2)

        self.addCleanup(_stop)

        def _wait_prompt(pid, timeout=2.0):
            with done_cond:
                return done_cond.wait_for(lambda: pid in done_prompts, timeout=timeout)

        async def _verify():
            async with TestClient(TestServer(ps.app)) as client:
                # 在 /free 设置唤醒标志的同时抢先入队新任务，验证卸载后立刻唤醒执行而非卡在 1000s wait_for。
                pq.on_set_flag_hook = lambda: pq.put("deferred-048", native_prompt)
                resp = await client.post("/tela_vram_handoff/free")
                self.assertEqual(resp.status, 200)
                self.assertTrue((await resp.json())["unloaded"])

                self.assertTrue(
                    await asyncio.to_thread(_wait_prompt, "deferred-048", 2.0),
                    "deferred prompt stalled in ComfyUI 0.48+ prompt_worker_loop",
                )
                self.assertEqual(
                    events, [("unload", None), ("render", "deferred-048")]
                )
                self.assertIsInstance(executor.last_extra_data, dict)
                self.assertEqual(pq.get_tasks_remaining(), 0)
                self.assertEqual(mod._phase, "idle")

        asyncio.run(_verify())


if __name__ == "__main__":
    unittest.main()
