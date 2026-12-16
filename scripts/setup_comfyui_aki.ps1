# ComfyUI-aki-v3.2 安全安装/修复脚本（PC3 RTX 4060 8GB）
# 复用 deploy/windows/pc3.config.psd1 统一路径配置，避免误创建 D 盘第二套目录或覆盖已有 YAML。
param(
    [string]$Password = "",
    [string]$ArchivePath = "C:\Users\bibao\Downloads\ComfyUI-aki\ComfyUI-aki-v3.2.7z",
    [string]$ExtraModelsDir = "",
    [switch]$WriteExtraModelPaths,
    [string]$ConfigPath = ""
)

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "pc3_common.ps1")

$cfg = Get-Pc3Config -ConfigPath $ConfigPath
$TargetDir = $cfg.ComfyPackageRoot
$driveRoot = [System.IO.Path]::GetPathRoot($TargetDir)

if (-not (Test-Path -LiteralPath $driveRoot)) {
    Write-Error "目标盘 $driveRoot 未挂载，已中止（禁止回退到旧 D 盘路径）。"
    exit 1
}

if (Test-Path -LiteralPath $cfg.ComfyMainPy) {
    Write-Host "检测到已有 ComfyUI 安装：$($cfg.ComfyMainPy)，跳过解压以保护现有模型与节点。" -ForegroundColor Yellow
} else {
    if (-not (Test-Path -LiteralPath $ArchivePath)) {
        Write-Error "未找到安装包：$ArchivePath"
        exit 1
    }

    New-Item -ItemType Directory -Force -Path $TargetDir | Out-Null
    Write-Host "=== 1. 解压 ComfyUI-aki-v3.2.7z 到 $TargetDir ===" -ForegroundColor Cyan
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
        Write-Error "解压失败，退出码：$LASTEXITCODE"
        exit $LASTEXITCODE
    }
}

# 本机默认使用整合包内置 models 目录，仅在显式传入 -WriteExtraModelPaths 时才写入 YAML。
if ($WriteExtraModelPaths) {
    if (-not $ExtraModelsDir) {
        Write-Error "启用 -WriteExtraModelPaths 时必须通过 -ExtraModelsDir 指定额外模型目录。"
        exit 1
    }
    $YamlPath = Join-Path $cfg.ComfyDir "extra_model_paths.yaml"
    $YamlContent = @"
comfyui_aki_extra:
    base_path: $($ExtraModelsDir -replace '\\','/')
    checkpoints: .
    controlnet: ControlNet
    diffusion_models: diffusion_models
    unet: diffusion_models
    text_encoders: text_encoders
    clip: text_encoders
    vae: vae
"@
    if (Test-Path -LiteralPath $YamlPath) {
        $existing = Get-Content -LiteralPath $YamlPath -Raw -Encoding UTF8
        if ($existing.Trim() -eq $YamlContent.Trim()) {
            Write-Host "extra_model_paths.yaml 内容一致，无需覆盖。" -ForegroundColor Gray
        } else {
            $backupPath = "$YamlPath.bak.$(Get-Date -Format 'yyyyMMddHHmmss')"
            Copy-Item -LiteralPath $YamlPath -Destination $backupPath -Force
            Write-Host "已备份现有 YAML 至：$backupPath" -ForegroundColor Yellow
            Set-Content -LiteralPath $YamlPath -Value $YamlContent -Encoding UTF8
            Write-Host "已更新：$YamlPath" -ForegroundColor Green
        }
    } else {
        Set-Content -LiteralPath $YamlPath -Value $YamlContent -Encoding UTF8
        Write-Host "已创建：$YamlPath" -ForegroundColor Green
    }
} else {
    Write-Host "本机使用内置共享模型目录 ($($cfg.ModelsDir))，跳过写入 extra_model_paths.yaml。" -ForegroundColor Green
}

Write-Host "ComfyUI-aki-v3.2 检查/安装完成：$($cfg.ComfyDir)" -ForegroundColor Yellow
