# Download commercial-friendly 8GB VRAM image checkpoint for local ComfyUI
# Model: Juggernaut-XL-v9-RunDiffusionPhoto-v2-Lightning (SDXL Lightning, 4-8 steps, ~6.6GB)
# Fallback mirror: hf-mirror.com (supports resume via curl.exe -C -)

$ErrorActionPreference = "Stop"
$TargetDir = "D:\workplace\ComfyUI-aki-v3.2\ComfyUI\models\checkpoints"
if (-not (Test-Path $TargetDir)) {
  New-Item -ItemType Directory -Path $TargetDir -Force | Out-Null
}

$FileName = "juggernautXL_v9Rdphoto2Lightning.safetensors"
$TargetFile = Join-Path $TargetDir $FileName
$Url = "https://hf-mirror.com/RunDiffusion/Juggernaut-XL-Lightning/resolve/main/Juggernaut_RunDiffusionPhoto2_Lightning_4Steps.safetensors"

Write-Host "Downloading 8GB-friendly commercial SDXL Lightning checkpoint..." -ForegroundColor Cyan
Write-Host "Target: $TargetFile" -ForegroundColor Gray
curl.exe -L -C - --retry 5 -o $TargetFile $Url
Write-Host "Download finished! ComfyUI will auto-detect $FileName." -ForegroundColor Green
