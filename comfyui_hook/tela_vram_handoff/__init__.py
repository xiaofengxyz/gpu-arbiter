"""
Lightweight standalone ComfyUI <-> tela-serve VRAM handoff hook (for nodes
without gpu-arbiter, e.g. PC2).

- Before a ComfyUI prompt containing TelaVideoRender / TelaImageRender runs:
  unloads any warm ComfyUI GPU models so tela-serve has the full VRAM budget.
- Before a native ComfyUI prompt runs:
  sends POST http://127.0.0.1:8080/free (best-effort) so tela-serve parks VRAM
  in ~0.5 s before ComfyUI loads its models.
"""

import gc
import logging
import os
import urllib.request

import comfy.model_management as mm
import execution

NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}

log = logging.getLogger("tela_vram_handoff")
TELA_URL = os.environ.get("TELA_UPSTREAM", "http://127.0.0.1:8080").rstrip("/")
TELA_RENDER_NODES = frozenset({"TelaVideoRender", "TelaImageRender"})


def _uses_tela(prompt) -> bool:
    if not isinstance(prompt, dict):
        return False
    return any(
        isinstance(node, dict) and node.get("class_type") in TELA_RENDER_NODES
        for node in prompt.values()
    )


def _unload_comfy() -> None:
    mm.unload_all_models()
    mm.soft_empty_cache(True)
    gc.collect()
    log.info("Unloaded ComfyUI GPU models before tela-serve render")


def _free_tela() -> None:
    if not TELA_URL:
        return
    try:
        req = urllib.request.Request(f"{TELA_URL}/free", data=b"", method="POST")
        with urllib.request.urlopen(req, timeout=5) as resp:
            if resp.status == 200:
                log.info("Parked tela-serve VRAM via %s/free before native ComfyUI run", TELA_URL)
            else:
                log.warning("tela /free returned HTTP %d", resp.status)
    except Exception:
        # tela-serve is optional; ignore when not running.
        pass


_original_execute = execution.PromptExecutor.execute


async def _wrapped_execute(self, prompt, prompt_id, extra_data=None, execute_outputs=None):
    if _uses_tela(prompt):
        _unload_comfy()
    else:
        _free_tela()
    return await _original_execute(
        self,
        prompt,
        prompt_id,
        extra_data,
        [] if execute_outputs is None else execute_outputs,
    )


execution.PromptExecutor.execute = _wrapped_execute
log.info("tela_vram_handoff hook installed (TELA_UPSTREAM=%s)", TELA_URL)
