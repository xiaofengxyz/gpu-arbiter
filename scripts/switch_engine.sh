#!/usr/bin/env bash
# ComfyUI 与 tela-serve 引擎切换及状态检测脚本（Linux systemd --user）。
# 遵循 Google Shell Style Guide，支持繁忙保护、JSON 就绪校验与严格非零退出码。
set -euo pipefail

if [[ -z "${COMFY_UNIT:-}" ]]; then
  if systemctl --user list-unit-files comfyui.service 2>/dev/null | grep -q '^comfyui\.service'; then
    COMFY_UNIT="comfyui.service"
  else
    COMFY_UNIT="comfyui-local.service"
  fi
fi

TELA_UNIT="${TELA_UNIT:-tela-serve.service}"
ARBITER_UNIT="${ARBITER_UNIT:-gpu-arbiter.service}"
COMFY_URL="${COMFY_URL:-http://127.0.0.1:8188}"
TELA_URL="${TELA_URL:-http://127.0.0.1:8080}"
ARBITER_URL="${ARBITER_URL:-http://127.0.0.1:8081}"
READY_TIMEOUT_SEC="${READY_TIMEOUT_SEC:-30}"
FORCE=0

usage() {
  cat <<'EOF'
Usage: switch_engine.sh [--force] <comfyui|tela|both|free|status>

Modes:
  comfyui  安全停止 tela-serve 并仅运行 ComfyUI（独占 GPU/RAM）
  tela     安全停止 ComfyUI 并仅运行 tela-serve（独占 GPU/RAM）
  both     同时运行 ComfyUI（含 tela-comfyui 薄节点）与 tela-serve，并预释放 tela 显存
  free     对当前运行中的引擎调用 POST /free 释放显存
  status   输出服务状态（STOPPED/STARTING/READY/BUSY/ERROR）与显存占用

Options:
  --force  忽略繁忙队列/仲裁状态保护，强制执行切换（谨慎使用）
EOF
}

log_info() {
  echo "[switch] $*"
}

log_err() {
  echo "[switch] ERROR: $*" >&2
}

# 检查指定 systemd --user 单元是否处于活跃态。
unit_is_active() {
  local unit="$1"
  systemctl --user is-active --quiet "$unit" 2>/dev/null
}

# 检查指定 systemd --user 单元是否已注册。
unit_exists() {
  local unit="$1"
  systemctl --user list-unit-files "$unit" 2>/dev/null | grep -q "^${unit}"
}

# 安全停止服务：区分“已停止/不存在”与“停止失败”。
stop_unit_safely() {
  local unit="$1"
  if ! unit_exists "$unit"; then
    log_info "unit=$unit phase=stop state=SKIPPED (unit not installed)"
    return 0
  fi
  if ! unit_is_active "$unit"; then
    log_info "unit=$unit phase=stop state=STOPPED (already inactive)"
    return 0
  fi
  if ! systemctl --user stop "$unit"; then
    log_err "unit=$unit phase=stop failed to stop service"
    return 1
  fi
  if unit_is_active "$unit"; then
    log_err "unit=$unit phase=stop service still active after stop"
    return 1
  fi
  log_info "unit=$unit phase=stop state=STOPPED"
}

# 安全启动服务。
start_unit_safely() {
  local unit="$1"
  if ! systemctl --user start "$unit"; then
    log_err "unit=$unit phase=start failed to start service"
    return 1
  fi
  log_info "unit=$unit phase=start triggered"
}

# 解析 ComfyUI /queue JSON，返回 "running pending"；失败返回非零。
query_comfy_queue_counts() {
  local body
  if ! body="$(curl -fsS --max-time 3 "$COMFY_URL/queue" 2>/dev/null)"; then
    return 1
  fi
  python3 - "$body" <<'PY'
import json
import sys

try:
    data = json.loads(sys.argv[1])
    running = len(data.get("queue_running", []))
    pending = len(data.get("queue_pending", []))
    print(f"{running} {pending}")
except Exception:
    sys.exit(1)
PY
}

# 解析 Tela /health JSON，返回 "READY" / "BUSY" / "STARTING" / "ERROR"。
query_tela_health_state() {
  local body
  if ! body="$(curl -fsS --max-time 3 "$TELA_URL/health" 2>/dev/null)"; then
    echo "ERROR"
    return 1
  fi
  python3 - "$body" <<'PY'
import json
import sys

try:
    data = json.loads(sys.argv[1])
    if not isinstance(data, dict):
        print("ERROR")
        sys.exit(1)
    # 若上游报告在途任务字段（busy/active_jobs/in_flight），优先判定为 BUSY。
    busy = bool(
        data.get("busy")
        or data.get("active_jobs")
        or data.get("in_flight")
        or data.get("running")
    )
    if busy:
        print("BUSY")
        sys.exit(0)
    ready = data.get("ready")
    if ready is True:
        print("READY")
        sys.exit(0)
    if ready is False:
        print("STARTING")
        sys.exit(0)
    print("ERROR")
    sys.exit(1)
except Exception:
    print("ERROR")
    sys.exit(1)
PY
}

# 若存在 gpu-arbiter，检查其是否正在处理 ComfyUI 或 LLM 任务。
check_arbiter_idle() {
  if ! unit_is_active "$ARBITER_UNIT"; then
    return 0
  fi
  local body
  if ! body="$(curl -fsS --max-time 3 "$ARBITER_URL/arbiter/status" 2>/dev/null)"; then
    log_err "unit=$ARBITER_UNIT phase=precheck cannot read $ARBITER_URL/arbiter/status"
    return 1
  fi
  local verdict
  if ! verdict="$(python3 - "$body" <<'PY'
import json
import sys

try:
    d = json.loads(sys.argv[1])
    active = (
        bool(d.get("comfy_active"))
        or int(d.get("llm_active", 0)) > 0
        or int(d.get("comfy_waiting", 0)) > 0
        or int(d.get("llm_waiting", 0)) > 0
    )
    if active:
        print(
            f"BUSY owner={d.get('owner')} comfy_active={d.get('comfy_active')} "
            f"llm_active={d.get('llm_active')} comfy_waiting={d.get('comfy_waiting')} "
            f"llm_waiting={d.get('llm_waiting')}"
        )
        sys.exit(2)
    print("IDLE")
except Exception as exc:
    print(f"PARSE_ERROR {exc}")
    sys.exit(1)
PY
  )"; then
    log_err "unit=$ARBITER_UNIT phase=precheck arbiter busy or unreadable ($verdict); pause dispatch or use --force"
    return 1
  fi
  return 0
}

# 停止 ComfyUI 前确认其队列为空且仲裁器空闲。
ensure_comfy_idle() {
  if (( FORCE )); then
    return 0
  fi
  check_arbiter_idle || return 1
  if ! unit_is_active "$COMFY_UNIT"; then
    return 0
  fi
  local counts running pending
  if ! counts="$(query_comfy_queue_counts)"; then
    log_err "unit=$COMFY_UNIT phase=precheck unable to query $COMFY_URL/queue while service is active; aborting to protect running jobs"
    return 1
  fi
  read -r running pending <<<"$counts"
  if (( running > 0 || pending > 0 )); then
    log_err "unit=$COMFY_UNIT phase=precheck ComfyUI queue busy (running=$running, pending=$pending); aborting switch"
    return 1
  fi
}

# 停止 tela-serve 前确认其不处于繁忙态且 ComfyUI 无在途 Tela 任务。
ensure_tela_idle() {
  if (( FORCE )); then
    return 0
  fi
  check_arbiter_idle || return 1
  if unit_is_active "$COMFY_UNIT"; then
    local counts running pending
    if ! counts="$(query_comfy_queue_counts)"; then
      log_err "unit=$COMFY_UNIT phase=precheck unable to verify ComfyUI queue before stopping $TELA_UNIT"
      return 1
    fi
    read -r running pending <<<"$counts"
    if (( running > 0 || pending > 0 )); then
      log_err "unit=$COMFY_UNIT phase=precheck ComfyUI queue busy (running=$running, pending=$pending); aborting tela stop"
      return 1
    fi
  fi
  if ! unit_is_active "$TELA_UNIT"; then
    return 0
  fi
  local state
  state="$(query_tela_health_state || true)"
  if [[ "$state" == "BUSY" ]]; then
    log_err "unit=$TELA_UNIT phase=precheck tela-serve reports BUSY; aborting stop"
    return 1
  fi
}

# 释放 tela 显存：require_up=1 时要求服务可达且返回 2xx，否则报错返回非零。
free_tela() {
  local require_up="${1:-0}"
  if ! unit_is_active "$TELA_UNIT" && (( require_up == 0 )); then
    log_info "unit=$TELA_UNIT phase=free skipped (service stopped)"
    return 0
  fi
  if curl -fsS --max-time 5 -X POST "$TELA_URL/free" >/dev/null 2>&1; then
    log_info "unit=$TELA_UNIT phase=free tela VRAM freed ($TELA_URL/free)"
    return 0
  fi
  log_err "unit=$TELA_UNIT phase=free POST $TELA_URL/free failed"
  return 1
}

# 释放 ComfyUI 显存：require_up=1 时要求服务可达且返回 2xx，否则报错返回非零。
free_comfy() {
  local require_up="${1:-0}"
  if ! unit_is_active "$COMFY_UNIT" && (( require_up == 0 )); then
    log_info "unit=$COMFY_UNIT phase=free skipped (service stopped)"
    return 0
  fi
  if curl -fsS --max-time 5 -X POST "$COMFY_URL/free" \
      -H "Content-Type: application/json" \
      -d '{"unload_models":true,"free_memory":true}' >/dev/null 2>&1; then
    log_info "unit=$COMFY_UNIT phase=free ComfyUI VRAM freed ($COMFY_URL/free)"
    return 0
  fi
  log_err "unit=$COMFY_UNIT phase=free POST $COMFY_URL/free failed"
  return 1
}

wait_comfy_ready() {
  local tries="${1:-$READY_TIMEOUT_SEC}"
  for _ in $(seq 1 "$tries"); do
    if curl -fsS --max-time 2 "$COMFY_URL/system_stats" >/dev/null 2>&1; then
      log_info "unit=$COMFY_UNIT phase=ready ComfyUI READY ($COMFY_URL)"
      return 0
    fi
    sleep 1
  done
  log_err "unit=$COMFY_UNIT phase=ready ComfyUI did not become READY at $COMFY_URL within ${tries}s"
  return 1
}

wait_tela_ready() {
  local tries="${1:-$READY_TIMEOUT_SEC}"
  for _ in $(seq 1 "$tries"); do
    local state
    state="$(query_tela_health_state || true)"
    if [[ "$state" == "READY" || "$state" == "BUSY" ]]; then
      log_info "unit=$TELA_UNIT phase=ready tela-serve $state ($TELA_URL/health)"
      return 0
    fi
    sleep 1
  done
  log_err "unit=$TELA_UNIT phase=ready tela-serve did not become READY (ready=true) at $TELA_URL within ${tries}s"
  return 1
}

comfy_endpoint_state() {
  if ! unit_is_active "$COMFY_UNIT"; then
    echo "STOPPED"
    return 0
  fi
  if ! curl -fsS --max-time 2 "$COMFY_URL/system_stats" >/dev/null 2>&1; then
    echo "STARTING"
    return 0
  fi
  local counts running pending
  if counts="$(query_comfy_queue_counts)"; then
    read -r running pending <<<"$counts"
    if (( running > 0 || pending > 0 )); then
      echo "BUSY (running=$running, pending=$pending)"
      return 0
    fi
    echo "READY"
    return 0
  fi
  echo "ERROR"
}

tela_endpoint_state() {
  if ! unit_is_active "$TELA_UNIT"; then
    echo "STOPPED"
    return 0
  fi
  local state
  state="$(query_tela_health_state || true)"
  echo "${state:-ERROR}"
}

show_status() {
  echo "=== systemd --user services ==="
  local extra_units=()
  local candidate
  for candidate in "$ARBITER_UNIT" frpc-ai.service frpc-comfy.service; do
    if unit_exists "$candidate"; then
      extra_units+=("$candidate")
    fi
  done
  local u state
  for u in "$COMFY_UNIT" "$TELA_UNIT" "${extra_units[@]}"; do
    state="$(systemctl --user is-active "$u" 2>/dev/null || true)"
    printf "  %-24s %s\n" "$u" "${state:-inactive}"
  done
  echo "=== Engine readiness ==="
  printf "  ComfyUI (%s): %s\n" "$COMFY_URL" "$(comfy_endpoint_state)"
  printf "  tela    (%s): %s\n" "$TELA_URL" "$(tela_endpoint_state)"
  echo "=== GPU memory ==="
  nvidia-smi --query-gpu=name,memory.used,memory.total,utilization.gpu --format=csv,noheader 2>/dev/null || true
}

# 解析参数（支持 --force 位于命令前后）。
cmd=""
for arg in "$@"; do
  case "$arg" in
    --force)
      FORCE=1
      ;;
    -h|--help|help)
      usage
      exit 0
      ;;
    comfyui|tela|both|free|status)
      if [[ -n "$cmd" ]]; then
        usage >&2
        exit 1
      fi
      cmd="$arg"
      ;;
    *)
      usage >&2
      exit 1
      ;;
  esac
done
cmd="${cmd:-status}"

case "$cmd" in
  comfyui)
    ensure_tela_idle
    free_tela 0
    stop_unit_safely "$TELA_UNIT"
    start_unit_safely "$COMFY_UNIT"
    wait_comfy_ready "$READY_TIMEOUT_SEC"
    show_status
    ;;
  tela)
    ensure_comfy_idle
    free_comfy 0
    stop_unit_safely "$COMFY_UNIT"
    start_unit_safely "$TELA_UNIT"
    wait_tela_ready "$READY_TIMEOUT_SEC"
    show_status
    ;;
  both)
    start_unit_safely "$TELA_UNIT"
    start_unit_safely "$COMFY_UNIT"
    wait_tela_ready "$READY_TIMEOUT_SEC"
    # 确认 tela 就绪后，仅在队列空闲时预释放 tela 显存，超时则已在上面退出。
    ensure_tela_idle
    free_tela 1
    wait_comfy_ready "$READY_TIMEOUT_SEC"
    show_status
    ;;
  free)
    rc=0
    if unit_is_active "$TELA_UNIT"; then
      free_tela 1 || rc=1
    fi
    if unit_is_active "$COMFY_UNIT"; then
      free_comfy 1 || rc=1
    fi
    show_status
    exit "$rc"
    ;;
  status)
    show_status
    ;;
esac
