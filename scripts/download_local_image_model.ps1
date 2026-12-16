# 下载 8GB 显存友好且可商用的 SDXL Lightning 生图模型到 PC3 共享模型目录
# 复用 deploy/windows/pc3.config.psd1，校验外接盘与模型目录存在性，不再硬编码 D 盘旧路径。
param(
    [string]$ConfigPath = ""
)

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "pc3_common.ps1")

$cfg = Get-Pc3Config -ConfigPath $ConfigPath
Assert-Pc3Paths -Config $cfg

$TargetDir = Join-Path $cfg.ModelsDir "checkpoints"
if (-not (Test-Path -LiteralPath $TargetDir)) {
    New-Item -ItemType Directory -Path $TargetDir -Force | Out-Null
}

$FileName = "juggernautXL_v9Rdphoto2Lightning.safetensors"
$TargetFile = Join-Path $TargetDir $FileName
$Url = "https://hf-mirror.com/RunDiffusion/Juggernaut-XL-Lightning/resolve/main/Juggernaut_RunDiffusionPhoto2_Lightning_4Steps.safetensors"

Write-Host "正在下载 SDXL Lightning 模型..." -ForegroundColor Cyan
Write-Host "目标路径: $TargetFile" -ForegroundColor Gray
curl.exe -fL --ssl-no-revoke -C - --retry 5 -o $TargetFile $Url
if ($LASTEXITCODE -ne 0) {
    Write-Error "下载失败，退出码：$LASTEXITCODE"
    exit $LASTEXITCODE
}
Write-Host "下载完成！ComfyUI 将自动识别 $FileName。" -ForegroundColor Green
