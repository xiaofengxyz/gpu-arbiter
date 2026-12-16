# PC3 本机部署健康自检脚本（环境、路径、模型、薄节点/Hook、内存磁盘与 Spill 残留）
param(
    [string]$ConfigPath = ""
)

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "pc3_common.ps1")

$cfg = Get-Pc3Config -ConfigPath $ConfigPath
$failed = $false

Write-Host "=== PC3 环境自检 (配置: $($cfg._ConfigPath)) ===" -ForegroundColor Cyan

# 1. 校验关键路径与外接 E 盘
try {
    Assert-Pc3Paths -Config $cfg -RequireTela
    Write-Host "[OK] 外接盘、整合包、内置 Python、模型目录与 Tela 二进制均就绪" -ForegroundColor Green
} catch {
    Write-Host "[FAIL] $($_.Exception.Message)" -ForegroundColor Red
    $failed = $true
}

# 2. 检查 PATH 中的核心 CLI 工具
Write-Host "`n=== CLI 工具检查 ===" -ForegroundColor Cyan
foreach ($cmdName in @("tela", "ffmpeg", "ffprobe")) {
    $cmd = Get-Command $cmdName -ErrorAction SilentlyContinue
    if ($cmd) {
        Write-Host ("[OK] {0,-8} -> {1}" -f $cmdName, $cmd.Source) -ForegroundColor Green
    } else {
        Write-Host ("[WARN] 未在 PATH 中找到 {0}（如刚配置用户 PATH，请新开终端）" -f $cmdName) -ForegroundColor Yellow
    }
}

# 3. 检查薄节点与独立显存交接 Hook
Write-Host "`n=== ComfyUI 自定义节点检查 ===" -ForegroundColor Cyan
$customNodes = Join-Path $cfg.ComfyDir "custom_nodes"
foreach ($nodeName in @("tela-comfyui", "tela_vram_handoff")) {
    $nodePath = Join-Path $customNodes $nodeName
    if (Test-Path -LiteralPath $nodePath) {
        Write-Host "[OK] 已安装 custom_nodes\$nodeName" -ForegroundColor Green
    } else {
        Write-Host "[WARN] 未检测到 custom_nodes\$nodeName" -ForegroundColor Yellow
    }
}

# 4. 检查系统内存与三盘空间 + Spill 目录残留
Write-Host "`n=== 内存、磁盘与 Spill 检查 ===" -ForegroundColor Cyan
Show-Pc3Resources -Config $cfg
if (Test-Path -LiteralPath $cfg.SpillDir) {
    $spillFiles = @(Get-ChildItem -LiteralPath $cfg.SpillDir -Recurse -File -ErrorAction SilentlyContinue)
    $spillBytes = ($spillFiles | Measure-Object -Property Length -Sum).Sum
    if ($null -eq $spillBytes) { $spillBytes = 0 }
    $spillGB = [math]::Round($spillBytes / 1GB, 2)
    Write-Host ("[spill] {0}: 文件数={1}, 占用={2} GiB" -f $cfg.SpillDir, $spillFiles.Count, $spillGB)
} else {
    Write-Host "[spill] 目录尚未创建: $($cfg.SpillDir)" -ForegroundColor Gray
}

# 5. 检查本地服务在线状态
Write-Host "`n=== 在线状态检查 ===" -ForegroundColor Cyan
$comfy = Get-ComfyEndpointStatus -Config $cfg
$tela = Get-TelaEndpointStatus -Config $cfg
Write-Host ("  ComfyUI ({0}): {1} (running={2}, pending={3})" -f $cfg.ComfyUrl, $comfy.State, $comfy.Running, $comfy.Pending)
Write-Host ("  tela    ({0}): {1} (queued={2}, in_progress={3})" -f $cfg.TelaUrl, $tela.State, $tela.Queued, $tela.InProgress)

if ($failed) {
    exit 1
}
exit 0
