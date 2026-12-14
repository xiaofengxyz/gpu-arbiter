# ComfyUI-aki-v3.2 Auto Setup Script (RTX 4060 8GB)
param(
    [string]$Password = ""
)
$ErrorActionPreference = "Stop"

$ArchivePath = "C:\Users\bibao\Downloads\ComfyUI-aki\ComfyUI-aki-v3.2.7z"
$ExistingModelsDir = "C:\Users\bibao\Downloads\ComfyUI-aki\models"
$TargetDir = "D:\workplace\ComfyUI-aki-v3.2"

if (-not (Test-Path $ArchivePath)) {
    Write-Error "Archive not found: $ArchivePath"
    exit 1
}

New-Item -ItemType Directory -Force -Path $TargetDir | Out-Null

Write-Host "=== 1. Extracting ComfyUI-aki-v3.2.7z to $TargetDir ===" -ForegroundColor Cyan
$sevenZip = Get-Command 7z -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source
if (-not $sevenZip -and (Test-Path "C:\Program Files\7-Zip\7z.exe")) {
    $sevenZip = "C:\Program Files\7-Zip\7z.exe"
}
if ($sevenZip) {
    if ($Password) {
        & $sevenZip x $ArchivePath "-o$TargetDir" "-p$Password" -y
    } else {
        & $sevenZip x $ArchivePath "-o$TargetDir" -y
    }
} else {
    & tar -xf $ArchivePath -C $TargetDir
}
if ($LASTEXITCODE -ne 0) {
    Write-Error "Extraction failed with exit code $LASTEXITCODE"
    exit $LASTEXITCODE
}

$ComfyRoot = Get-ChildItem -Path $TargetDir -Recurse -Filter "main.py" -Depth 3 | Select-Object -First 1 -ExpandProperty DirectoryName
if (-not $ComfyRoot) {
    $ComfyRoot = $TargetDir
}

Write-Host "=== 2. Writing extra_model_paths.yaml to $ComfyRoot ===" -ForegroundColor Green
$YamlPath = Join-Path $ComfyRoot "extra_model_paths.yaml"
$YamlContent = @"
comfyui_aki_downloads:
    base_path: $($ExistingModelsDir -replace '\\','/')
    checkpoints: .
    controlnet: ControlNet
    diffusion_models: diffusion_models
    unet: diffusion_models
    text_encoders: text_encoders
    clip: text_encoders
    vae: vae
"@
Set-Content -Path $YamlPath -Value $YamlContent -Encoding UTF8
Write-Host "ComfyUI-aki-v3.2 setup complete at: $ComfyRoot" -ForegroundColor Yellow
