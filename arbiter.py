#!/usr/bin/env python3
"""
GPU Arbiter & Reverse Proxy for llama-server (Router) <-> ComfyUI.

Policy (Option B):
- LLM stays permanently resident when ComfyUI has no queued tasks (no idle unload).
- When ComfyUI wants to run a task:
    * If LLM is actively generating -> ComfyUI waits for the current LLM reply to finish.
    * If LLM is idle -> immediately unload all loaded LLM models via llama-server Router
      API (POST /models/unload?wait=true), then grant GPU to ComfyUI.
- ComfyUI executes one task at a time before checking in with the arbiter:
    * If LLM has a waiting request (higher priority) -> ComfyUI finishes the current
      single task, unloads its models + clears cache, and yields GPU to LLM.
    * If ComfyUI has finished all queued tasks -> ComfyUI automatically unloads its
      models + clears cache.
    * If ComfyUI has more tasks AND no LLM is waiting -> ComfyUI keeps its models
      loaded and runs the next task immediately with zero reload overhead.
- When LLM preempts a queued ComfyUI backlog and finishes replying:
    * Keep LLM resident for LLM_GRACE_SECONDS (default 30s) in case the user sends a
      follow-up question. Any follow-up resets the window. Once quiet for the grace
      window, automatically unload LLM and hand GPU back to ComfyUI's remaining queue.
"""

import asyncio
import json
import logging
import os
import time
from typing import Optional

import aiohttp
from aiohttp import web

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [gpu-arbiter] %(levelname)s %(message)s",
)
log = logging.getLogger("gpu-arbiter")

LLAMA_UPSTREAM = os.environ.get("LLAMA_UPSTREAM", "http://127.0.0.1:18082").rstrip("/")
COMFY_UPSTREAM = os.environ.get("COMFY_UPSTREAM", "http://127.0.0.1:8188").rstrip("/")
ARBITER_HOST = os.environ.get("ARBITER_HOST", "0.0.0.0")
ARBITER_PORT = int(os.environ.get("ARBITER_PORT", "8081"))
LLM_GRACE_SECONDS = float(os.environ.get("LLM_GRACE_SECONDS", "30"))

# Paths on llama-server that actually need GPU (inference / model loading)
LLM_GPU_PATHS = {
    "/v1/chat/completions",
    "/v1/completions",
    "/v1/embeddings",
    "/v1/responses",
    "/v1/messages",
    "/completion",
    "/completions",
    "/chat/completions",
    "/infill",
    "/embedding",
    "/embeddings",
    "/rerank",
    "/reranking",
    "/models/load",
}

HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
    "content-encoding",
}


class GPUArbiter:
    def __init__(self, session: aiohttp.ClientSession):
        self.session = session
        self.cond = asyncio.Condition()

        # Ownership state: "none" | "llm" | "comfy" | "comfy_unloading"
        self.owner: str = "none"
        self.llm_active: int = 0
        self.llm_waiting: int = 0
        self.comfy_active: bool = False
        self.comfy_waiting: int = 0
        self.comfy_prompt_id: Optional[str] = None
        self.comfy_has_models: bool = False

        # Option B: grace window after LLM preempts a queued ComfyUI backlog
        self.llm_preempted_comfy: bool = False
        self.grace_deadline: float = 0.0
        self._grace_task: Optional[asyncio.Task] = None

    def status_dict(self) -> dict:
        now = time.monotonic()
        return {
            "owner": self.owner,
            "llm_active": self.llm_active,
            "llm_waiting": self.llm_waiting,
            "comfy_active": self.comfy_active,
            "comfy_waiting": self.comfy_waiting,
            "comfy_prompt_id": self.comfy_prompt_id,
            "comfy_has_models": self.comfy_has_models,
            "llm_preempted_comfy": self.llm_preempted_comfy,
            "grace_remaining_s": round(max(0.0, self.grace_deadline - now), 2),
            "grace_config_s": LLM_GRACE_SECONDS,
        }

    def _cancel_grace(self):
        self.grace_deadline = 0.0
        if self._grace_task and not self._grace_task.done():
            self._grace_task.cancel()
        self._grace_task = None

    def _schedule_grace(self):
        self._cancel_grace()
        if LLM_GRACE_SECONDS <= 0:
            return
        self.grace_deadline = time.monotonic() + LLM_GRACE_SECONDS
        log.info(
            "LLM finished after preempting ComfyUI; holding LLM for %.0fs grace window",
            LLM_GRACE_SECONDS,
        )

        async def _timer():
            try:
                await asyncio.sleep(LLM_GRACE_SECONDS)
                async with self.cond:
                    if self.llm_active == 0 and self.llm_waiting == 0:
                        log.info("LLM grace window expired; waking waiting ComfyUI tasks")
                        self.grace_deadline = 0.0
                        self.llm_preempted_comfy = False
                        self.cond.notify_all()
            except asyncio.CancelledError:
                pass

        self._grace_task = asyncio.create_task(_timer())

    async def _unload_all_llm_models(self):
        """Ask llama-server router to unload every loaded/loading model and wait."""
        try:
            async with self.session.get(
                f"{LLAMA_UPSTREAM}/models", timeout=aiohttp.ClientTimeout(total=10)
            ) as resp:
                if resp.status != 200:
                    return
                data = await resp.json()
        except Exception as e:
            log.warning("Could not query llama-server /models before unload: %s", e)
            return

        models = data.get("data", []) if isinstance(data, dict) else []
        to_unload = []
        for m in models:
            mid = m.get("id")
            st = m.get("status", {})
            val = st.get("value") if isinstance(st, dict) else str(st)
            if mid and val in ("loaded", "loading"):
                to_unload.append(mid)

        for mid in to_unload:
            log.info("Unloading LLM model %s for ComfyUI...", mid)
            try:
                async with self.session.post(
                    f"{LLAMA_UPSTREAM}/models/unload?wait=true",
                    json={"model": mid},
                    timeout=aiohttp.ClientTimeout(total=60),
                ) as resp:
                    txt = await resp.text()
                    log.info("Unloaded %s -> HTTP %d %s", mid, resp.status, txt[:120])
            except Exception as e:
                log.warning("Failed unloading %s: %s", mid, e)

    async def _free_comfy_fallback(self):
        """Best-effort HTTP /free to ComfyUI if models might still be resident."""
        try:
            async with self.session.post(
                f"{COMFY_UPSTREAM}/free",
                json={"unload_models": True, "free_memory": True},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                log.info("Fallback ComfyUI POST /free -> HTTP %d", resp.status)
        except Exception as e:
            log.warning("Fallback ComfyUI /free failed: %s", e)

    # ---------------- LLM side ----------------

    async def acquire_llm(self):
        async with self.cond:
            self.llm_waiting += 1
            # Cancel any running grace timer because user sent a follow-up!
            self._cancel_grace()
            try:
                if self.comfy_active or self.comfy_waiting > 0 or self.owner == "comfy":
                    self.llm_preempted_comfy = True
                    log.info(
                        "LLM request queued (priority over ComfyUI; comfy_active=%s comfy_waiting=%d)",
                        self.comfy_active,
                        self.comfy_waiting,
                    )

                # Wait until ComfyUI is neither running nor mid-unload
                while self.comfy_active or self.owner == "comfy_unloading":
                    await self.cond.wait()

                need_comfy_free = self.comfy_has_models
                if need_comfy_free:
                    self.owner = "comfy_unloading"
            except BaseException:
                self.llm_waiting -= 1
                self.cond.notify_all()
                raise

        if need_comfy_free:
            await self._free_comfy_fallback()

        async with self.cond:
            self.llm_waiting -= 1
            self.comfy_has_models = False
            self.owner = "llm"
            self.llm_active += 1
            log.info("GPU granted to LLM (llm_active=%d)", self.llm_active)

    async def release_llm(self):
        async with self.cond:
            self.llm_active = max(0, self.llm_active - 1)
            log.info(
                "LLM request done (llm_active=%d llm_waiting=%d comfy_waiting=%d preempted=%s)",
                self.llm_active,
                self.llm_waiting,
                self.comfy_waiting,
                self.llm_preempted_comfy,
            )
            if self.llm_active == 0 and self.llm_waiting == 0:
                if self.comfy_waiting > 0 and self.llm_preempted_comfy:
                    # Option B: hold LLM for grace window so user can ask follow-up
                    self._schedule_grace()
                else:
                    # Either no ComfyUI tasks (stay resident forever!) or ComfyUI arrived freshly
                    self.llm_preempted_comfy = False
                    self.cond.notify_all()
            else:
                self.cond.notify_all()

    # ---------------- ComfyUI side ----------------

    async def acquire_comfy(self, prompt_id: str):
        async with self.cond:
            self.comfy_waiting += 1
            try:
                while True:
                    now = time.monotonic()
                    in_grace = self.grace_deadline > now
                    if (
                        not self.comfy_active
                        and self.owner != "comfy_unloading"
                        and self.llm_active == 0
                        and self.llm_waiting == 0
                        and not in_grace
                    ):
                        break
                    if in_grace and self.llm_active == 0 and self.llm_waiting == 0:
                        log.info(
                            "ComfyUI prompt %s waiting %.1fs for LLM follow-up grace window",
                            prompt_id,
                            self.grace_deadline - now,
                        )
                    else:
                        log.info(
                            "ComfyUI prompt %s waiting (owner=%s llm_active=%d llm_waiting=%d comfy_active=%s)",
                            prompt_id,
                            self.owner,
                            self.llm_active,
                            self.llm_waiting,
                            self.comfy_active,
                        )
                    await self.cond.wait()

                # Reserve GPU for ComfyUI before releasing lock to unload LLM
                self.comfy_waiting -= 1
                self.comfy_active = True
                self.comfy_prompt_id = prompt_id
                need_llm_unload = self.owner != "comfy"
                self.owner = "comfy"
                self.llm_preempted_comfy = False
                self._cancel_grace()
            except BaseException:
                self.comfy_waiting -= 1
                self.cond.notify_all()
                raise

        if need_llm_unload:
            try:
                await self._unload_all_llm_models()
            except Exception:
                async with self.cond:
                    self.comfy_active = False
                    self.comfy_prompt_id = None
                    self.owner = "none"
                    self.cond.notify_all()
                raise

        async with self.cond:
            self.comfy_has_models = True
            log.info("GPU granted to ComfyUI prompt %s", prompt_id)

    async def release_comfy(self, prompt_id: str, has_more_tasks: bool) -> bool:
        """Called when ComfyUI finishes one prompt. Returns True if ComfyUI must unload."""
        async with self.cond:
            should_unload = (self.llm_waiting > 0) or (not has_more_tasks)
            log.info(
                "ComfyUI prompt %s finished (has_more=%s llm_waiting=%d -> unload=%s)",
                prompt_id,
                has_more_tasks,
                self.llm_waiting,
                should_unload,
            )
            self.comfy_active = False
            self.comfy_prompt_id = None
            if should_unload:
                # Hold owner as comfy_unloading until ComfyUI confirms unload completed
                self.owner = "comfy_unloading"
            else:
                # Keep models warm for next ComfyUI task
                self.owner = "comfy"
                self.cond.notify_all()
            return should_unload

    async def confirm_comfy_unloaded(self):
        async with self.cond:
            self.comfy_has_models = False
            if self.owner == "comfy_unloading":
                self.owner = "none"
            log.info("ComfyUI confirmed models unloaded; GPU is free")
            self.cond.notify_all()

    async def reset_comfy(self):
        """Called on ComfyUI startup to clear any stale state after a crash/restart."""
        async with self.cond:
            self.comfy_active = False
            self.comfy_waiting = 0
            self.comfy_prompt_id = None
            self.comfy_has_models = False
            if self.owner in ("comfy", "comfy_unloading"):
                self.owner = "none"
            self.llm_preempted_comfy = False
            self._cancel_grace()
            log.info("ComfyUI state reset (startup sync)")
            self.cond.notify_all()


# ---------------- HTTP Handlers ----------------

async def handle_status(request: web.Request) -> web.Response:
    arb: GPUArbiter = request.app["arbiter"]
    return web.json_response(arb.status_dict())


async def handle_comfy_acquire(request: web.Request) -> web.Response:
    arb: GPUArbiter = request.app["arbiter"]
    body = await request.json() if request.can_read_body else {}
    prompt_id = str(body.get("prompt_id", "unknown"))
    await arb.acquire_comfy(prompt_id)
    return web.json_response({"ok": True, "prompt_id": prompt_id})


async def handle_comfy_release(request: web.Request) -> web.Response:
    arb: GPUArbiter = request.app["arbiter"]
    body = await request.json() if request.can_read_body else {}
    prompt_id = str(body.get("prompt_id", "unknown"))
    has_more = bool(body.get("has_more_tasks", False))
    should_unload = await arb.release_comfy(prompt_id, has_more)
    return web.json_response({"ok": True, "unload": should_unload})


async def handle_comfy_unloaded(request: web.Request) -> web.Response:
    arb: GPUArbiter = request.app["arbiter"]
    await arb.confirm_comfy_unloaded()
    return web.json_response({"ok": True})


async def handle_comfy_reset(request: web.Request) -> web.Response:
    arb: GPUArbiter = request.app["arbiter"]
    await arb.reset_comfy()
    return web.json_response({"ok": True})


async def handle_llama_proxy(request: web.Request) -> web.StreamResponse:
    arb: GPUArbiter = request.app["arbiter"]
    session: aiohttp.ClientSession = request.app["session"]

    path = request.path
    needs_gpu = (request.method == "POST") and (path in LLM_GPU_PATHS)

    # Read request body BEFORE waiting on GPU lock (handles large image/video payloads)
    body = await request.read()
    fwd_headers = {
        k: v for k, v in request.headers.items() if k.lower() not in HOP_BY_HOP_HEADERS
    }
    target_url = f"{LLAMA_UPSTREAM}{request.raw_path}"

    if needs_gpu:
        await arb.acquire_llm()

    try:
        timeout = aiohttp.ClientTimeout(total=None, connect=30, sock_read=None)
        async with session.request(
            request.method,
            target_url,
            headers=fwd_headers,
            data=body if body else None,
            timeout=timeout,
            allow_redirects=False,
        ) as upstream:
            resp_headers = {
                k: v
                for k, v in upstream.headers.items()
                if k.lower() not in HOP_BY_HOP_HEADERS
            }
            resp = web.StreamResponse(status=upstream.status, headers=resp_headers)
            await resp.prepare(request)
            async for chunk in upstream.content.iter_any():
                if chunk:
                    await resp.write(chunk)
            await resp.write_eof()
            return resp
    except (aiohttp.ClientError, asyncio.CancelledError) as e:
        log.warning("Proxy error for %s %s: %s", request.method, path, e)
        raise
    finally:
        if needs_gpu:
            await arb.release_llm()


async def create_app() -> web.Application:
    # Allow up to 256MB payloads for video/high-res image uploads to Qwen4
    app = web.Application(client_max_size=256 * 1024 * 1024)

    async def on_startup(app: web.Application):
        connector = aiohttp.TCPConnector(limit=64, keepalive_timeout=30)
        app["session"] = aiohttp.ClientSession(connector=connector)
        app["arbiter"] = GPUArbiter(app["session"])

    async def on_cleanup(app: web.Application):
        await app["session"].close()

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)

    app.router.add_get("/arbiter/status", handle_status)
    app.router.add_post("/arbiter/comfy/acquire", handle_comfy_acquire)
    app.router.add_post("/arbiter/comfy/release", handle_comfy_release)
    app.router.add_post("/arbiter/comfy/unloaded", handle_comfy_unloaded)
    app.router.add_post("/arbiter/comfy/reset", handle_comfy_reset)
    app.router.add_route("*", "/{tail:.*}", handle_llama_proxy)
    return app


def main():
    log.info(
        "Starting GPU Arbiter on %s:%d (llama=%s, comfy=%s, grace=%.0fs)",
        ARBITER_HOST,
        ARBITER_PORT,
        LLAMA_UPSTREAM,
        COMFY_UPSTREAM,
        LLM_GRACE_SECONDS,
    )
    web.run_app(create_app(), host=ARBITER_HOST, port=ARBITER_PORT, access_log=None)


if __name__ == "__main__":
    main()
