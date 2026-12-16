# PC3 标准 ComfyUI 启动脚本（使用整合包内置 Python，仅监听 127.0.0.1:8188）
param(
    [switch]$Background,
    [switch]$RequireTelaNodes,
    [string]$ConfigPath = ""
)

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "pc3_common.ps1")

$cfg = Get-Pc3Config -ConfigPath $ConfigPath
Assert-Pc3Paths -Config $cfg
Show-Pc3Resources -Config $cfg

$existing = Resolve-OwnedEngineProcess -Config $cfg -Engine "comfyui"
if ($existing.Status -eq "AMBIGUOUS") {
    Write-Error "[comfyui] $($existing.Reason)"
    exit 1
}
if ($existing.Status -eq "OWNED") {
    Write-Error "[comfyui] 目标实例已在运行 (PID=$($existing.Pid))，拒绝重复启动。"
    exit 1
}

if (-not $Background) {
    Write-Host "[comfyui] 前台启动 ComfyUI ($($cfg.ComfyUrl))..." -ForegroundColor Cyan
    Push-Location -LiteralPath $cfg.ComfyDir
    try {
        & $cfg.PythonExe $cfg.ComfyMainPy --listen $cfg.ComfyListenHost --port ([string]$cfg.ComfyPort)
        exit $LASTEXITCODE
    } finally {
        Pop-Location
    }
}

# 后台启动传入带引号的绝对脚本路径，供进程归属校验精确比对（R3-03）。
$argsList = @(
    "`"$($cfg.ComfyMainPy)`"",
    "--listen", $cfg.ComfyListenHost,
    "--port", [string]$cfg.ComfyPort
)

Write-Host "[comfyui] 后台启动 ComfyUI ($($cfg.ComfyUrl))..." -ForegroundColor Cyan
$proc = Start-Process -FilePath $cfg.PythonExe -ArgumentList $argsList -WorkingDirectory $cfg.ComfyDir -PassThru -WindowStyle Minimized
Save-Pc3ProcessRecord -Engine "comfyui" -ProcessId $proc.Id -ExecutablePath $cfg.PythonExe -Port ([int]$cfg.ComfyPort)

$deadline = (Get-Date).AddSeconds([int]$cfg.ReadyTimeoutSec)
while ((Get-Date) -lt $deadline) {
    if ($proc.HasExited) {
        Remove-Pc3ProcessRecord -Engine "comfyui"
        Write-Error "[comfyui] 进程提前退出，退出码：$($proc.ExitCode)"
        exit 1
    }
    $st = Get-ComfyEndpointStatus -Config $cfg
    if ($st.State -eq "READY" -or $st.State -eq "BUSY") {
        Write-Host "[comfyui] 接口已就绪 (PID=$($proc.Id), State=$($st.State))" -ForegroundColor Green
        $coex = Test-ComfyCoexistenceReady -Config $cfg
        if ($coex.Ok) {
            Write-Host "[comfyui] 已确认加载 TelaVideoRender、TelaFreeVRAM 薄节点与 tela_vram_handoff Hook" -ForegroundColor Green
            exit 0
        }
        if ($RequireTelaNodes) {
            Write-Error "[comfyui] 共存模式就绪校验失败：$($coex.Reason)"
            exit 1
        }
        Write-Warning "[comfyui] 提示：$($coex.Reason)"
        exit 0
    }
    Start-Sleep -Seconds 1
}

Write-Error "[comfyui] 在 $($cfg.ReadyTimeoutSec)s 内未就绪 ($($cfg.ComfyUrl)/system_stats & /queue)"
exit 1
