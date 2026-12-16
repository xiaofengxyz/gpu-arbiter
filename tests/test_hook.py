import asyncio
import importlib.util
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import arbiter


class HookTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        app = await arbiter.create_app()
        self.client = await self.enterAsyncContext(TestClient(TestServer(app)))
        self.a = app['arbiter']
        self.a._unload_all_llm_models = AsyncMock()
        self.executor = MagicMock()
        self.executor.execute_async = AsyncMock(return_value='executed')
        self.mm = MagicMock()
        self.mm.loaded_models.return_value = []
        self.ps = SimpleNamespace(app=web.Application(), routes=web.RouteTableDef(), prompt_queue=MagicMock())
        self.ps.prompt_queue.get_tasks_remaining.return_value = 1
        modules = {
            'server': SimpleNamespace(PromptServer=SimpleNamespace(instance=self.ps)),
            'execution': SimpleNamespace(PromptExecutor=self.executor, PromptRun=MagicMock()),
            'torch': MagicMock(), 'comfy': SimpleNamespace(model_management=self.mm),
            'comfy.model_management': self.mm,
        }
        spec = importlib.util.spec_from_file_location('hook', 'comfyui_hook/gpu_arbiter_hook/__init__.py')
        self.hook = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, modules):
            spec.loader.exec_module(self.hook)
        self.hook.ARBITER_URL = str(self.client.make_url('/')).rstrip('/')
        self.hook.TELA_URL = ''
        self.ps.app.add_routes(self.ps.routes)
        upstream = await self.enterAsyncContext(TestServer(self.ps.app))
        self.enterContext(patch.object(arbiter, 'COMFY_UPSTREAM', str(upstream.make_url('/')).rstrip('/')))
        self.enterContext(patch.object(arbiter, 'TELA_UPSTREAM', ''))

    async def test_execute_and_release(self):
        cpu_model = MagicMock()
        cpu_model.current_loaded_device.return_value.type = 'cpu'
        self.mm.loaded_models.return_value = [cpu_model]
        result = await self.hook.execute(self.executor, {}, 'a')
        self.assertEqual(result, 'executed')
        self.mm.unload_all_models.assert_called_once()
        self.assertEqual(self.a.owner, 'none')

    async def test_warm_switch(self):
        self.ps.prompt_queue.get_tasks_remaining.return_value = 2
        await self.hook.execute(self.executor, {}, 'a')
        self.mm.unload_all_models.assert_not_called()
        await asyncio.wait_for(self.a.acquire_llm(), 1)
        self.mm.unload_all_models.assert_called_once()
        self.assertEqual(self.a.owner, 'llm')

    async def test_arbiter_restart(self):
        fresh = arbiter.GPUArbiter(self.a.session, sync_on_start=True)
        self.hook._running = True
        with self.assertRaises(web.HTTPServiceUnavailable):
            await fresh.acquire_llm()
        self.assertEqual(fresh.llm_active, 0)
        self.hook._running = False
        self.ps.prompt_queue.get_tasks_remaining.return_value = 2
        await self.hook.execute(self.executor, {}, 'a')
        await fresh.acquire_llm()
        self.mm.unload_all_models.assert_called_once()
        self.assertEqual(fresh.owner, 'llm')

    async def test_failed_acquire_does_not_run(self):
        self.a._unload_all_llm_models.side_effect = TimeoutError()
        run = await self.hook.execute(self.executor, {}, 'a')
        self.assertFalse(run.success)
        self.hook._original.assert_not_awaited()

    async def test_lost_release(self):
        post = self.hook._post

        async def lost_release(session, action, payload):
            if action == 'release':
                raise TimeoutError()
            return await post(session, action, payload)

        with patch.object(self.hook, '_post', lost_release), self.assertLogs('gpu_arbiter_hook', level='ERROR'):
            await self.hook.execute(self.executor, {}, 'a')
        self.assertFalse(self.a.comfy_active)
        self.assertEqual(self.a.owner, 'none')

    async def test_failed_unload_is_not_acknowledged(self):
        gpu_model = MagicMock()
        gpu_model.current_loaded_device.return_value.type = 'cuda'
        self.mm.loaded_models.return_value = [gpu_model]
        with self.assertLogs('gpu_arbiter_hook', level='ERROR'):
            await self.hook.execute(self.executor, {}, 'a')
        self.assertEqual(self.a.owner, 'comfy_error')
        self.assertTrue(self.a.comfy_has_models)
        self.mm.loaded_models.return_value = []
        await asyncio.wait_for(self.a.acquire_llm(), 1)
        self.assertEqual(self.a.owner, 'llm')

    async def test_disconnect_while_waiting(self):
        await self.a.acquire_llm()
        request = asyncio.create_task(self.client.post('/arbiter/comfy/acquire', json={
            'instance': self.hook.INSTANCE, 'prompt_id': 'a'}))
        async with asyncio.timeout(1):
            while not self.a.comfy_waiting:
                await asyncio.sleep(0.001)
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)
            while self.a.comfy_waiting:
                await asyncio.sleep(0.001)
        await self.a.release_llm()
        self.assertFalse(self.a.comfy_active)

    async def test_tela_and_native_cross_engine_handoff(self):
        tela_freed = []
        tela_app = web.Application()
        async def handle_free(request):
            tela_freed.append(True)
            return web.json_response({"ok": True})
        tela_app.router.add_post('/free', handle_free)
        tela_server = await self.enterAsyncContext(TestServer(tela_app))
        self.hook.TELA_URL = str(tela_server.make_url('/')).rstrip('/')

        self.ps.prompt_queue.get_tasks_remaining.return_value = 2
        tela_prompt = {"1": {"class_type": "TelaVideoRender", "inputs": {}}}
        native_prompt = {"1": {"class_type": "UNETLoader", "inputs": {}}}

        # 1. Tela prompt unloads any warm ComfyUI models and does not /free tela beforehand
        await self.hook.execute(self.executor, tela_prompt, 't1')
        self.mm.unload_all_models.assert_called_once()
        self.assertEqual(len(tela_freed), 0)

        # 2. Native ComfyUI prompt parks tela VRAM via POST /free beforehand
        self.mm.unload_all_models.reset_mock()
        await self.hook.execute(self.executor, native_prompt, 'n1')
        self.mm.unload_all_models.assert_not_called()
        self.assertEqual(len(tela_freed), 1)

    async def test_pre_handoff_unload_fails_once_then_recovers(self):
        """预交接卸载首次失败、finally 重试成功时，应跳过渲染并正常释放租约。"""
        gpu_model = MagicMock()
        gpu_model.current_loaded_device.return_value.type = 'cuda'
        # 第一次调用（预交接）发现模型仍在 CUDA，第二次（_finish 重试）卸载成功。
        self.mm.loaded_models.side_effect = [[gpu_model], []]
        tela_prompt = {"1": {"class_type": "TelaVideoRender", "inputs": {}}}

        with self.assertLogs('gpu_arbiter_hook', level='ERROR'):
            run = await self.hook.execute(self.executor, tela_prompt, 'p-retry')

        self.assertFalse(run.success)
        self.hook._original.assert_not_awaited()
        self.assertFalse(self.hook._running)
        self.assertFalse(self.a.comfy_active)
        self.assertEqual(self.a.owner, 'none')

    async def test_pre_handoff_unload_persistent_failure_blocks_llm_until_recovered(self):
        """预交接与收尾持续卸载失败时，保持 comfy_error，恢复卸载后 LLM 才能获取 GPU。"""
        gpu_model = MagicMock()
        gpu_model.current_loaded_device.return_value.type = 'cuda'
        self.mm.loaded_models.return_value = [gpu_model]
        tela_prompt = {"1": {"class_type": "TelaVideoRender", "inputs": {}}}

        with self.assertLogs('gpu_arbiter_hook', level='ERROR'):
            run = await self.hook.execute(self.executor, tela_prompt, 'p-stuck')

        self.assertFalse(run.success)
        self.hook._original.assert_not_awaited()
        self.assertFalse(self.hook._running)
        self.assertFalse(self.a.comfy_active)
        self.assertEqual(self.a.owner, 'comfy_error')
        self.assertTrue(self.a.comfy_has_models)

        # 未确认卸载前禁止把 GPU 交给 LLM。
        with self.assertRaises(web.HTTPServiceUnavailable):
            await self.a.acquire_llm()
        self.assertEqual(self.a.owner, 'comfy_error')

        # 恢复卸载能力后，下一次 LLM 请求可成功完成。
        self.mm.loaded_models.return_value = []
        await asyncio.wait_for(self.a.acquire_llm(), 1)
        self.assertEqual(self.a.owner, 'llm')

    async def test_pre_handoff_cancelled_releases_lease(self):
        """预交接期间被取消时，必须退出运行态并强制释放租约，不执行原渲染。"""
        cancel_gate = asyncio.Event()
        entered = asyncio.Event()

        async def slow_free_tela(session):
            entered.set()
            await cancel_gate.wait()

        native_prompt = {"1": {"class_type": "UNETLoader", "inputs": {}}}
        self.ps.prompt_queue.get_tasks_remaining.return_value = 3

        with patch.object(self.hook, '_free_tela', slow_free_tela):
            task = asyncio.create_task(
                self.hook.execute(self.executor, native_prompt, 'p-cancel')
            )
            await asyncio.wait_for(entered.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        self.hook._original.assert_not_awaited()
        self.assertFalse(self.hook._running)
        self.assertFalse(self.a.comfy_active)
        self.assertEqual(self.a.owner, 'none')
        self.mm.unload_all_models.assert_called_once()

    async def test_pre_handoff_failure_forces_unload_even_with_queued_tasks(self):
        """即使队列仍有后续排队任务，预交接失败也必须以 has_more=False 强制卸载。"""
        self.ps.prompt_queue.get_tasks_remaining.return_value = 5
        gpu_model = MagicMock()
        gpu_model.current_loaded_device.return_value.type = 'cuda'
        self.mm.loaded_models.side_effect = [[gpu_model], []]
        tela_prompt = {"1": {"class_type": "TelaVideoRender", "inputs": {}}}

        with self.assertLogs('gpu_arbiter_hook', level='ERROR'):
            run = await self.hook.execute(self.executor, tela_prompt, 'p-more')

        self.assertFalse(run.success)
        self.hook._original.assert_not_awaited()
        self.assertFalse(self.hook._running)
        self.assertFalse(self.a.comfy_active)
        self.assertEqual(self.a.owner, 'none')
        self.assertFalse(self.a.comfy_has_models)

    async def test_r2_04_tela_free_500_skips_native_render_and_releases_lease(self):
        """R2-04: 共存模式下 tela /free 返回 500 时，跳过原生渲染并释放租约。"""
        tela_app = web.Application()

        async def handle_free_500(request):
            return web.json_response({"error": "busy"}, status=500)

        tela_app.router.add_post('/free', handle_free_500)
        tela_server = await self.enterAsyncContext(TestServer(tela_app))
        self.hook.TELA_URL = str(tela_server.make_url('/')).rstrip('/')

        native_prompt = {"1": {"class_type": "UNETLoader", "inputs": {}}}
        with self.assertLogs('gpu_arbiter_hook', level='ERROR'):
            run = await self.hook.execute(self.executor, native_prompt, 'n-500')

        self.assertFalse(run.success)
        self.hook._original.assert_not_awaited()
        self.assertFalse(self.hook._running)
        self.assertFalse(self.a.comfy_active)
        self.assertEqual(self.a.owner, 'none')

    async def test_r2_07_failed_run_compatible_without_prompt_run_class(self):
        """R2-07: 无 execution.PromptRun（如 ComfyUI 0.30.2）时写入执行器实例失败状态。"""
        self.a._unload_all_llm_models.side_effect = TimeoutError()
        exec_030 = SimpleNamespace(
            server=SimpleNamespace(client_id=None),
            success=True,
            history_result={"outputs": {"old": 1}, "meta": {}},
            status_messages=[],
        )
        exec_030.add_message = lambda ev, data, broadcast=False: exec_030.status_messages.append((ev, data))

        with patch.object(self.hook, 'execution', SimpleNamespace(PromptExecutor=self.executor)):
            with self.assertLogs('gpu_arbiter_hook', level='ERROR'):
                ret = await self.hook.execute(exec_030, {}, 'p-030', {"client_id": "c-1"})

        self.assertIsNone(ret)
        self.assertFalse(exec_030.success)
        self.assertEqual(exec_030.history_result, {"outputs": {}, "meta": {}})
        self.assertEqual(exec_030.status_messages[0][0], "execution_error")
        self.assertEqual(exec_030.server.client_id, "c-1")
