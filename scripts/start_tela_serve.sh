#!/usr/bin/env bash
set -euo pipefail

export PATH="$HOME/.local/bin:$PATH"

if [ -d "$HOME/workplace/Comfyui/ComfyUI/models" ]; then
  DEFAULT_MODELS_DIR="$HOME/workplace/Comfyui/ComfyUI/models"
  DEFAULT_SPILL_DIR="$HOME/workplace/tela-spill"
  DEFAULT_WORK_DIR="$HOME/workplace/tela-work"
  DEFAULT_VRAM_BUDGET="6500mb"
  DEFAULT_RAM_BUDGET="24gb"
else
  DEFAULT_MODELS_DIR="/media/zuo/nvme0n1p7/workplace/ComfyUI/ComfyUi-aki/models"
  DEFAULT_SPILL_DIR="/media/zuo/nvme0n1p7/tela-spill"
  DEFAULT_WORK_DIR="/media/zuo/nvme0n1p7/tela-work"
  DEFAULT_VRAM_BUDGET="6000mb"
  DEFAULT_RAM_BUDGET="10gb"
fi

TELA_BIN="${TELA_BIN:-$HOME/.local/bin/tela}"
LISTEN="${TELA_LISTEN:-127.0.0.1:8080}"
MODELS_DIR="${TELA_MODELS:-$DEFAULT_MODELS_DIR}"
SPILL_DIR="${TELA_SPILL_DIR:-$DEFAULT_SPILL_DIR}"
WORK_DIR="${TELA_WORK_DIR:-$DEFAULT_WORK_DIR}"
CHECKPOINT="${TELA_CHECKPOINT:-minimax_h3_ref2va_pruned_int8_convrot.safetensors}"
DIT_QUANT="${TELA_DIT_QUANT:-int8}"
TEXT_QUANT="${TELA_TEXT_QUANT:-auto}"
VAE_ENC_QUANT="${TELA_VAE_ENC_QUANT:-fp16}"
VAE_DEC_QUANT="${TELA_VAE_DEC_QUANT:-int8:bf16}"
SAMPLER="${TELA_SAMPLER:-res_multistep}"
STEPS="${TELA_STEPS:-14}"
VRAM_BUDGET="${TELA_VRAM_BUDGET:-$DEFAULT_VRAM_BUDGET}"
RAM_BUDGET="${TELA_RAM_BUDGET:-$DEFAULT_RAM_BUDGET}"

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
  --quant "vae-video-enc=$VAE_ENC_QUANT" \
  --quant "vae-video-dec=$VAE_DEC_QUANT" \
  --sampler "$SAMPLER" \
  --steps "$STEPS" \
  --vram-budget "$VRAM_BUDGET" \
  --ram-budget "$RAM_BUDGET" \
  --spill-dir "$SPILL_DIR" \
  --work-dir "$WORK_DIR" \
  --spark off \
  --step-cache off \
  "$@"
