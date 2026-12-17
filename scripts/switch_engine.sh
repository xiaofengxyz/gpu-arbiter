#!/usr/bin/env bash
# ComfyUI 与 tela-serve 引擎切换及状态检测脚本（Linux systemd --user）。
# 遵循 Google Shell Style Guide，支持严格 JSON 状态解析（jobs_queued/jobs_in_progress）、
# 白名单空闲保护、共存节点校验与非零退出码。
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
  both     按顺序启动 tela-serve（预释放显存）与 ComfyUI 并校验薄节点就绪
  free     空闲检查通过后，对运行中的引擎调用 POST /free 释放显存
  status   输出服务状态（STOPPED/STARTING/READY/BUSY/ERROR）与显存占用

Options:
  --force  忽略 BUSY 队列保护强制切换（仍不会绕过 ERROR 异常保护）
EOF
}

log_info() {
  echo "[switch] $*"
}

log_err() {
  echo "[switch] ERROR: $*" >&2
}

unit_active_state() {
  local unit="$1"
  systemctl --user is-active "$unit" 2>/dev/null || true
}

unit_is_active() {
  local unit="$1"
  [[ "$(unit_active_state "$unit")" == "active" ]]
}

unit_exists() {
  local unit="$1"
  systemctl --user list-unit-files "$unit" 2>/dev/null | grep -q "^${unit}"
}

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
    if not isinstance(data, dict):
        sys.exit(1)
    running = data.get("queue_running")
    pending = data.get("queue_pending")
    if not isinstance(running, list) or not isinstance(pending, list):
        sys.exit(1)
    print(f"{len(running)} {len(pending)}")
except Exception:
    sys.exit(1)
PY
}

# R2-02: 严格按 Tela v0.5.21 /health 结构（ready, jobs_queued, jobs_in_progress）判定状态。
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
    if (
        "ready" not in data
        or "jobs_queued" not in data
        or "jobs_in_progress" not in data
    ):
        print("ERROR")
        sys.exit(1)
    ready = data["ready"]
    queued = data["jobs_queued"]
    in_progress = data["jobs_in_progress"]
    # 严格校验类型：ready 必须为 bool，两个任务计数必须为非负 int（排除 bool）。
    if type(ready) is not bool:
        print("ERROR")
        sys.exit(1)
    if type(queued) is not int or queued < 0:
        print("ERROR")
        sys.exit(1)
    if type(in_progress) is not int or in_progress < 0:
        print("ERROR")
        sys.exit(1)
    if queued > 0 or in_progress > 0:
        print("BUSY")
        sys.exit(0)
    if ready is True:
        print("READY")
        sys.exit(0)
    print("STARTING")
    sys.exit(0)
except Exception:
    print("ERROR")
    sys.exit(1)
PY
}

comfy_endpoint_state() {
  local ustate
  ustate="$(unit_active_state "$COMFY_UNIT")"
  case "$ustate" in
    activating)
      echo "STARTING"
      return 0
      ;;
    deactivating)
      echo "BUSY"
      return 0
      ;;
    active)
      ;;
    *)
      if curl -fsS --max-time 2 "$COMFY_URL/system_stats" >/dev/null 2>&1; then
        echo "ERROR"
      else
        echo "STOPPED"
      fi
      return 0
      ;;
  esac
  if ! curl -fsS --max-time 2 "$COMFY_URL/system_stats" >/dev/null 2>&1; then
    echo "ERROR"
    return 0
  fi
  local counts running pending
  if counts="$(query_comfy_queue_counts)"; then
    read -r running pending <<<"$counts"
    if (( running > 0 || pending > 0 )); then
      echo "BUSY"
      return 0
    fi
    echo "READY"
    return 0
  fi
  echo "ERROR"
}

tela_endpoint_state() {
  local ustate
  ustate="$(unit_active_state "$TELA_UNIT")"
  case "$ustate" in
    activating)
      echo "STARTING"
      return 0
      ;;
    deactivating)
      echo "BUSY"
      return 0
      ;;
    active)
      ;;
    *)
      if curl -fsS --max-time 2 "$TELA_URL/health" >/dev/null 2>&1; then
        echo "ERROR"
      else
        echo "STOPPED"
      fi
      return 0
      ;;
  esac
  local state
  state="$(query_tela_health_state || true)"
  echo "${state:-ERROR}"
}

# R3-04: 按 arbiter.py status_dict() 严格校验必需字段、类型与合法状态。
# 对 comfy_error、comfy_unloading、awaiting_sync、awaiting_ack、handoff 及响应不完整一律返回 ERROR（禁止 --force 绕过）。
check_arbiter_idle() {
  if ! unit_is_active "$ARBITER_UNIT"; then
    return 0
  fi
  local body
  if ! body="$(curl -fsS --max-time 3 "$ARBITER_URL/arbiter/status" 2>/dev/null)"; then
    log_err "unit=$ARBITER_UNIT phase=precheck cannot read $ARBITER_URL/arbiter/status"
    return 1
  fi
  local verdict rc=0
  verdict="$(python3 - "$body" <<'PY'
import json
import sys

try:
    d = json.loads(sys.argv[1])
    if not isinstance(d, dict):
        print("ERROR non_dict_response")
        sys.exit(1)

    req_bools = ("comfy_active", "comfy_has_models", "handoff", "awaiting_ack", "awaiting_sync")
    req_ints = ("llm_active", "llm_waiting", "comfy_waiting")
    if "owner" not in d or not isinstance(d["owner"], str):
        print("ERROR missing_or_invalid_owner")
        sys.exit(1)
    for k in req_bools:
        if k not in d or type(d[k]) is not bool:
            print(f"ERROR missing_or_invalid_bool_{k}")
            sys.exit(1)
    for k in req_ints:
        if k not in d or type(d[k]) is not int or d[k] < 0:
            print(f"ERROR missing_or_invalid_int_{k}")
            sys.exit(1)

    owner = d["owner"]
    valid_owners = {"none", "llm", "comfy", "comfy_unloading", "comfy_error"}
    if owner not in valid_owners:
        print(f"ERROR unknown_owner={owner}")
        sys.exit(1)

    # 异常或未同步状态严禁 --force 绕过。
    if (
        owner in ("comfy_error", "comfy_unloading")
        or d["awaiting_sync"]
        or d["awaiting_ack"]
        or d["handoff"]
    ):
        print(
            f"ERROR owner={owner} awaiting_sync={d['awaiting_sync']} "
            f"awaiting_ack={d['awaiting_ack']} handoff={d['handoff']} "
            f"comfy_has_models={d['comfy_has_models']}"
        )
        sys.exit(1)

    if (
        d["comfy_active"]
        or d["llm_active"] > 0
        or d["comfy_waiting"] > 0
        or d["llm_waiting"] > 0
    ):
        print(
            f"BUSY owner={owner} comfy_active={d['comfy_active']} "
            f"llm_active={d['llm_active']} comfy_waiting={d['comfy_waiting']} "
            f"llm_waiting={d['llm_waiting']}"
        )
        sys.exit(2)

    print("IDLE")
except Exception as exc:
    print(f"ERROR parse_failed={exc}")
    sys.exit(1)
PY
  )" || rc=$?

  if (( rc == 0 )); then
    return 0
  fi
  if (( rc == 2 )) && (( FORCE )) && [[ "$verdict" == BUSY* ]]; then
    log_info "unit=$ARBITER_UNIT phase=precheck overriding BUSY due to --force ($verdict)"
    return 0
  fi
  log_err "unit=$ARBITER_UNIT phase=precheck arbiter not idle or unhealthy ($verdict)"
  return 1
}

# R2-03: 白名单空闲检查——仅允许 STOPPED 或 READY 放行；ERROR/STARTING 始终中止。
ensure_comfy_idle() {
  check_arbiter_idle || return 1
  local st
  st="$(comfy_endpoint_state)"
  case "$st" in
    STOPPED|READY)
      return 0
      ;;
    BUSY)
      if (( FORCE )); then
        log_info "unit=$COMFY_UNIT phase=precheck overriding BUSY due to --force"
        return 0
      fi
      log_err "unit=$COMFY_UNIT phase=precheck ComfyUI is BUSY; aborting"
      return 1
      ;;
    *)
      log_err "unit=$COMFY_UNIT phase=precheck ComfyUI state=$st (cannot confirm idle); aborting"
      return 1
      ;;
  esac
}

ensure_tela_idle() {
  check_arbiter_idle || return 1
  local st
  st="$(tela_endpoint_state)"
  case "$st" in
    STOPPED|READY)
      return 0
      ;;
    BUSY)
      if (( FORCE )); then
        log_info "unit=$TELA_UNIT phase=precheck overriding BUSY due to --force"
        return 0
      fi
      log_err "unit=$TELA_UNIT phase=precheck tela-serve is BUSY; aborting"
      return 1
      ;;
    *)
      log_err "unit=$TELA_UNIT phase=precheck tela-serve state=$st (cannot confirm idle); aborting"
      return 1
      ;;
  esac
}

ensure_all_running_idle() {
  ensure_comfy_idle || return 1
  ensure_tela_idle || return 1
}

free_tela() {
  local require_up="${1:-0}"
  local st
  st="$(tela_endpoint_state)"
  if [[ "$st" == "STOPPED" ]] && (( require_up == 0 )); then
    log_info "unit=$TELA_UNIT phase=free skipped (STOPPED)"
    return 0
  fi
  if [[ "$st" != "READY" ]]; then
    log_err "unit=$TELA_UNIT phase=free blocked because state=$st"
    return 1
  fi
  if curl -fsS --max-time 5 -X POST "$TELA_URL/free" >/dev/null 2>&1; then
    log_info "unit=$TELA_UNIT phase=free tela VRAM freed ($TELA_URL/free)"
    return 0
  fi
  log_err "unit=$TELA_UNIT phase=free POST $TELA_URL/free failed"
  return 1
}

# R3-06: 必须获得工作线程同步卸载完成确认（禁止仅凭原生 /free 200 + 队列为空报成功）。
free_comfy() {
  local require_up="${1:-0}"
  local st
  st="$(comfy_endpoint_state)"
  if [[ "$st" == "STOPPED" ]] && (( require_up == 0 )); then
    log_info "unit=$COMFY_UNIT phase=free skipped (STOPPED)"
    return 0
  fi
  if [[ "$st" != "READY" ]]; then
    log_err "unit=$COMFY_UNIT phase=free blocked because state=$st"
    return 1
  fi

  # PC1（带仲裁器）：使用 gpu_arbiter_hook 的同步卸载端点 /gpu_arbiter/free。
  if unit_is_active "$ARBITER_UNIT"; then
    local gstate warm
    if ! gstate="$(curl -fsS --max-time 5 "$COMFY_URL/gpu_arbiter/state" 2>/dev/null)"; then
      log_err "unit=$COMFY_UNIT phase=free unable to read $COMFY_URL/gpu_arbiter/state"
      return 1
    fi
    if ! warm="$(python3 - "$gstate" <<'PY'
import json
import sys

try:
    d = json.loads(sys.argv[1])
    if d.get("running") is not False or type(d.get("instance")) is not int:
        sys.exit(1)
    w = d.get("warm")
    print("" if w is None else str(w))
except Exception:
    sys.exit(1)
PY
    )"; then
      log_err "unit=$COMFY_UNIT phase=free invalid or busy /gpu_arbiter/state ($gstate)"
      return 1
    fi
    if [[ -z "$warm" ]]; then
      log_info "unit=$COMFY_UNIT phase=free confirmed no warm ComfyUI models via /gpu_arbiter/state"
      return 0
    fi
    local fresp
    if ! fresp="$(curl -fsS --max-time 30 -X POST "$COMFY_URL/gpu_arbiter/free" \
        -H "Content-Type: application/json" \
        -d "{\"lease_id\":\"$warm\"}" 2>/dev/null)"; then
      log_err "unit=$COMFY_UNIT phase=free POST $COMFY_URL/gpu_arbiter/free failed"
      return 1
    fi
    if ! python3 - "$fresp" "$warm" <<'PY'
import json
import sys

try:
    d = json.loads(sys.argv[1])
    if d.get("unloaded") == sys.argv[2]:
        sys.exit(0)
except Exception:
    pass
sys.exit(1)
PY
    then
      log_err "unit=$COMFY_UNIT phase=free /gpu_arbiter/free did not confirm unload ($fresp)"
      return 1
    fi
    log_info "unit=$COMFY_UNIT phase=free synchronous unload confirmed via /gpu_arbiter/free"
    return 0
  fi

  # PC2 独立模式：调用 tela_vram_handoff 的同步卸载确认端点 /tela_vram_handoff/free。
  local hresp
  if ! hresp="$(curl -fsS --max-time 30 -X POST "$COMFY_URL/tela_vram_handoff/free" 2>/dev/null)"; then
    log_err "unit=$COMFY_UNIT phase=free POST $COMFY_URL/tela_vram_handoff/free failed (cannot confirm unload)"
    return 1
  fi
  if ! python3 - "$hresp" <<'PY'
import json
import sys

try:
    d = json.loads(sys.argv[1])
    if d.get("ok") is True and d.get("unloaded") is True:
        sys.exit(0)
except Exception:
    pass
sys.exit(1)
PY
  then
    log_err "unit=$COMFY_UNIT phase=free /tela_vram_handoff/free did not confirm unload ($hresp)"
    return 1
  fi
  log_info "unit=$COMFY_UNIT phase=free synchronous unload confirmed via /tela_vram_handoff/free"
}

wait_comfy_ready() {
  local tries="${1:-$READY_TIMEOUT_SEC}"
  for _ in $(seq 1 "$tries"); do
    if curl -fsS --max-time 2 "$COMFY_URL/system_stats" >/dev/null 2>&1 \
        && query_comfy_queue_counts >/dev/null 2>&1; then
      log_info "unit=$COMFY_UNIT phase=ready ComfyUI READY ($COMFY_URL)"
      return 0
    fi
    sleep 1
  done
  log_err "unit=$COMFY_UNIT phase=ready ComfyUI did not become READY (/system_stats & /queue) within ${tries}s"
  return 1
}

wait_tela_ready() {
  local tries="${1:-$READY_TIMEOUT_SEC}"
  for _ in $(seq 1 "$tries"); do
    local state
    state="$(query_tela_health_state || true)"
    if [[ "$state" == "READY" ]]; then
      log_info "unit=$TELA_UNIT phase=ready tela-serve READY ($TELA_URL/health)"
      return 0
    fi
    sleep 1
  done
  log_err "unit=$TELA_UNIT phase=ready tela-serve did not become READY (ready=true, jobs=0) within ${tries}s"
  return 1
}

# R2-08 & R3-05: 共存模式强制确认薄节点以及当前进程已实际加载对应 Hook。
verify_comfy_tela_nodes() {
  local r1 r2
  if ! r1="$(curl -fsS --max-time 5 "$COMFY_URL/object_info/TelaVideoRender" 2>/dev/null)" \
      || ! r2="$(curl -fsS --max-time 5 "$COMFY_URL/object_info/TelaFreeVRAM" 2>/dev/null)"; then
    log_err "unit=$COMFY_UNIT phase=verify failed to query /object_info for Tela thin nodes"
    return 1
  fi
  if ! python3 - "$r1" "$r2" <<'PY'
import json
import sys

try:
    d1 = json.loads(sys.argv[1])
    d2 = json.loads(sys.argv[2])
    if "TelaVideoRender" in d1 and "TelaFreeVRAM" in d2:
        sys.exit(0)
except Exception:
    pass
sys.exit(1)
PY
  then
    log_err "unit=$COMFY_UNIT phase=verify TelaVideoRender or TelaFreeVRAM missing in /object_info"
    return 1
  fi

  # 核实当前运行中的 ComfyUI 进程已加载对应 Hook。
  if unit_is_active "$ARBITER_UNIT"; then
    local gstate
    if ! gstate="$(curl -fsS --max-time 5 "$COMFY_URL/gpu_arbiter/state" 2>/dev/null)"; then
      log_err "unit=$COMFY_UNIT phase=verify gpu_arbiter_hook not active (/gpu_arbiter/state unavailable)"
      return 1
    fi
    if ! python3 - "$gstate" <<'PY'
import json
import sys

try:
    d = json.loads(sys.argv[1])
    if type(d.get("instance")) is int and type(d.get("running")) is bool:
        sys.exit(0)
except Exception:
    pass
sys.exit(1)
PY
    then
      log_err "unit=$COMFY_UNIT phase=verify invalid /gpu_arbiter/state ($gstate)"
      return 1
    fi
    check_arbiter_idle || return 1
    log_info "unit=$COMFY_UNIT phase=verify thin nodes + gpu_arbiter_hook active"
    return 0
  fi

  local hstate
  if ! hstate="$(curl -fsS --max-time 5 "$COMFY_URL/tela_vram_handoff/state" 2>/dev/null)"; then
    log_err "unit=$COMFY_UNIT phase=verify tela_vram_handoff not active (/tela_vram_handoff/state unavailable)"
    return 1
  fi
  if ! python3 - "$hstate" <<'PY'
import json
import sys

try:
    d = json.loads(sys.argv[1])
    if d.get("installed") is True and isinstance(d.get("target"), str) and d.get("target"):
        sys.exit(0)
except Exception:
    pass
sys.exit(1)
PY
  then
    log_err "unit=$COMFY_UNIT phase=verify tela_vram_handoff did not confirm wrapper ($hstate)"
    return 1
  fi
  log_info "unit=$COMFY_UNIT phase=verify thin nodes + tela_vram_handoff active"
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
    ensure_all_running_idle
    free_tela 0
    stop_unit_safely "$TELA_UNIT"
    start_unit_safely "$COMFY_UNIT"
    wait_comfy_ready "$READY_TIMEOUT_SEC"
    show_status
    ;;
  tela)
    ensure_all_running_idle
    free_comfy 0
    stop_unit_safely "$COMFY_UNIT"
    start_unit_safely "$TELA_UNIT"
    wait_tela_ready "$READY_TIMEOUT_SEC"
    show_status
    ;;
  both)
    # R2-06: 先检查已运行服务与仲裁器空闲，有任务时绝不先行启动另一引擎。
    ensure_all_running_idle
    if ! unit_is_active "$TELA_UNIT"; then
      start_unit_safely "$TELA_UNIT"
    fi
    wait_tela_ready "$READY_TIMEOUT_SEC"
    ensure_all_running_idle
    free_tela 1
    if ! unit_is_active "$COMFY_UNIT"; then
      start_unit_safely "$COMFY_UNIT"
    fi
    wait_comfy_ready "$READY_TIMEOUT_SEC"
    verify_comfy_tela_nodes
    show_status
    ;;
  free)
    # R2-08: 手动释放同样复用空闲检查与仲裁器保护。
    ensure_all_running_idle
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
