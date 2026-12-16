# PC3 标准 ComfyUI 启动脚本（使用整合包内置 Python，仅监听 127.0.0.1:8188）
param(
    [switch]$Background,
    [string]$ConfigPath = ""
)

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "pc3_common.ps1")

$cfg = Get-Pc3Config -ConfigPath $ConfigPath
Assert-Pc3Paths -Config $cfg
Show-Pc3Resources -Config $cfg

$argsList = @(
    "main.py",
    "--listen", $cfg.ComfyListenHost,
    "--port", [string]$cfg.ComfyPort
)

if (-not $Background) {
    Write-Host "[comfyui] 前台启动 ComfyUI ($($cfg.ComfyUrl))..." -ForegroundColor Cyan
    Push-Location -LiteralPath $cfg.ComfyDir
    try {
        & $cfg.PythonExe @argsList
        exit $LASTEXITCODE
    } finally {
        Pop-Location
    }
}

Write-Host "[comfyui] 后台启动 ComfyUI ($($cfg.ComfyUrl))..." -ForegroundColor Cyan
$proc = Start-Process -FilePath $cfg.PythonExe -ArgumentList $argsList -WorkingDirectory $cfg.ComfyDir -PassThru -WindowStyle Minimized

$deadline = (Get-Date).AddSeconds([int]$cfg.ReadyTimeoutSec)
while ((Get-Date) -lt $deadline) {
    if ($proc.HasExited) {
        Write-Error "[comfyui] 进程提前退出，退出码：$($proc.ExitCode)"
        exit 1
    }
    $st = Get-ComfyEndpointStatus -ComfyUrl $cfg.ComfyUrl
    if ($st.State -eq "READY" -or $st.State -eq "BUSY") {
        Write-Host "[comfyui] 接口已就绪 (PID=$($proc.Id), State=$($st.State))" -ForegroundColor Green
        # 校验 Tela 薄节点是否已加载。
        try {
            $objInfo = Invoke-RestMethod -Uri "$($cfg.ComfyUrl)/object_info/TelaVideoRender" -Method Get -TimeoutSec 5
            $freeInfo = Invoke-RestMethod -Uri "$($cfg.ComfyUrl)/object_info/TelaFreeVRAM" -Method Get -TimeoutSec 5
            if ($objInfo.TelaVideoRender -and $freeInfo.TelaFreeVRAM) {
                Write-Host "[comfyui] 已确认加载 TelaVideoRender 与 TelaFreeVRAM 薄节点" -ForegroundColor Green
            } else {
                Write-Warning "[comfyui] /object_info 未返回完整的 Tela 薄节点定义"
            }
        } catch {
            Write-Warning "[comfyui] 校验 Tela 薄节点失败：$($_.Exception.Message)"
        }
        exit 0
    }
    Start-Sleep -Seconds 1
}

Write-Error "[comfyui] 在 $($cfg.ReadyTimeoutSec)s 内未就绪 ($($cfg.ComfyUrl)/system_stats)"
exit 1
