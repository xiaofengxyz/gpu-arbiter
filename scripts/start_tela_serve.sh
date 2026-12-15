#!/usr/bin/env bash
set -euo pipefail

export PATH="$HOME/.local/bin:$PATH"

TELA_BIN="${TELA_BIN:-$HOME/.local/bin/tela}"
LISTEN="${TELA_LISTEN:-127.0.0.1:8080}"
MODELS_DIR="${TELA_MODELS:-/media/zuo/nvme0n1p7/workplace/ComfyUI/ComfyUi-aki/models}"
SPILL_DIR="${TELA_SPILL_DIR:-/media/zuo/nvme0n1p7/tela-spill}"
WORK_DIR="${TELA_WORK_DIR:-/media/zuo/nvme0n1p7/tela-work}"
CHECKPOINT="${TELA_CHECKPOINT:-minimax_h3_ref2va_pruned_int8_convrot.safetensors}"
DIT_QUANT="${TELA_DIT_QUANT:-int8}"
TEXT_QUANT="${TELA_TEXT_QUANT:-auto}"
VRAM_BUDGET="${TELA_VRAM_BUDGET:-6000mb}"
RAM_BUDGET="${TELA_RAM_BUDGET:-10gb}"

mkdir -p "$SPILL_DIR" "$WORK_DIR" "$MODELS_DIR/loras" "$MODELS_DIR/refmods"

export TELA_MODELS="$MODELS_DIR"
export TELA_SPILL_DIR="$SPILL_DIR"
export TELA_OFFLINE="${TELA_OFFLINE:-1}"

exec "$TELA_BIN" serve \
  --listen "$LISTEN" \
  --models "$MODELS_DIR" \
  --checkpoint "$CHECKPOINT" \
  --quant "dit=$DIT_QUANT" \
  --quant "text=$TEXT_QUANT" \
  --vram-budget "$VRAM_BUDGET" \
  --ram-budget "$RAM_BUDGET" \
  --spill-dir "$SPILL_DIR" \
  --work-dir "$WORK_DIR" \
  --spark off \
  --step-cache off \
  "$@"
