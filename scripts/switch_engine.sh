#!/usr/bin/env bash
set -euo pipefail

if [ -z "${COMFY_UNIT:-}" ]; then
  if systemctl --user list-unit-files comfyui.service 2>/dev/null | grep -q '^comfyui\.service'; then
    COMFY_UNIT="comfyui.service"
  else
    COMFY_UNIT="comfyui-local.service"
  fi
fi
TELA_UNIT="${TELA_UNIT:-tela-serve.service}"
COMFY_URL="${COMFY_URL:-http://127.0.0.1:8188}"
TELA_URL="${TELA_URL:-http://127.0.0.1:8080}"

usage() {
  cat <<'EOF'
Usage: switch_engine.sh <comfyui|tela|both|free|status>

Modes:
  comfyui  Unload & stop tela-serve, start ComfyUI only (exclusive GPU/RAM)
  tela     Unload & stop ComfyUI, start tela-serve only (exclusive GPU/RAM)
  both     Run both ComfyUI (with tela-comfyui thin nodes) and tela-serve
  free     Release VRAM on whichever engine(s) are running via POST /free
  status   Show service status, HTTP health, and nvidia-smi memory usage
EOF
}

free_tela() {
  if curl -fsS --max-time 5 -X POST "$TELA_URL/free" >/dev/null 2>&1; then
    echo "[switch] tela VRAM freed ($TELA_URL/free)"
  fi
}

free_comfy() {
  if curl -fsS --max-time 5 -X POST "$COMFY_URL/free" \
      -H "Content-Type: application/json" \
      -d '{"unload_models":true,"free_memory":true}' >/dev/null 2>&1; then
    echo "[switch] ComfyUI VRAM freed ($COMFY_URL/free)"
  fi
}

wait_http() {
  local name="$1" url="$2" tries="${3:-30}"
  for _ in $(seq 1 "$tries"); do
    if curl -fsS --max-time 2 "$url" >/dev/null 2>&1; then
      echo "[switch] $name ready ($url)"
      return 0
    fi
    sleep 1
  done
  echo "[switch] WARNING: $name did not respond at $url within ${tries}s" >&2
  return 1
}

wait_tela_ready() {
  local tries="${1:-30}"
  for _ in $(seq 1 "$tries"); do
    local h
    h="$(curl -fsS --max-time 2 "$TELA_URL/health" 2>/dev/null || true)"
    if printf '%s' "$h" | grep -q '"ready":true'; then
      echo "[switch] tela-serve ready ($TELA_URL/health)"
      return 0
    fi
    sleep 1
  done
  echo "[switch] WARNING: tela-serve did not become ready at $TELA_URL within ${tries}s" >&2
  return 1
}

show_status() {
  echo "=== systemd --user services ==="
  local extra_units=()
  for candidate in gpu-arbiter.service frpc-ai.service frpc-comfy.service; do
    if systemctl --user list-unit-files "$candidate" 2>/dev/null | grep -q "^${candidate}"; then
      extra_units+=("$candidate")
    fi
  done
  for u in "$COMFY_UNIT" "$TELA_UNIT" "${extra_units[@]}"; do
    state="$(systemctl --user is-active "$u" 2>/dev/null || true)"
    printf "  %-24s %s\n" "$u" "${state:-unknown}"
  done
  echo "=== HTTP endpoints ==="
  if curl -fsS --max-time 2 "$COMFY_URL/system_stats" >/dev/null 2>&1; then
    echo "  ComfyUI ($COMFY_URL): UP"
  else
    echo "  ComfyUI ($COMFY_URL): DOWN"
  fi
  if curl -fsS --max-time 2 "$TELA_URL/health" >/dev/null 2>&1; then
    echo "  tela    ($TELA_URL): UP"
  else
    echo "  tela    ($TELA_URL): DOWN"
  fi
  echo "=== GPU memory ==="
  nvidia-smi --query-gpu=name,memory.used,memory.total,utilization.gpu --format=csv,noheader 2>/dev/null || true
}

cmd="${1:-status}"
case "$cmd" in
  comfyui)
    free_tela
    systemctl --user stop "$TELA_UNIT" 2>/dev/null || true
    systemctl --user start "$COMFY_UNIT"
    wait_http "ComfyUI" "$COMFY_URL/system_stats" 30 || true
    show_status
    ;;
  tela)
    free_comfy
    systemctl --user stop "$COMFY_UNIT" 2>/dev/null || true
    systemctl --user start "$TELA_UNIT"
    wait_tela_ready 30 || true
    show_status
    ;;
  both)
    systemctl --user start "$TELA_UNIT"
    systemctl --user start "$COMFY_UNIT"
    wait_tela_ready 30 || true
    # Park tela VRAM (~0.5s restore on demand) so native ComfyUI workflows have full VRAM
    free_tela
    wait_http "ComfyUI" "$COMFY_URL/system_stats" 30 || true
    show_status
    ;;
  free)
    free_tela
    free_comfy
    show_status
    ;;
  status)
    show_status
    ;;
  -h|--help|help)
    usage
    ;;
  *)
    usage >&2
    exit 1
    ;;
esac
