# PC3 Windows 引擎切换脚本，与 Linux switch_engine.sh 语义对齐：
# 支持 comfyui | tela | both | free | status，具备严格进程归属验证、队列空闲保护与非零退出码。
param(
    [Parameter(Position = 0)]
    [ValidateSet("comfyui", "tela", "both", "free", "status")]
    [string]$Mode = "status",
    [switch]$Force,
    [string]$ConfigPath = ""
)

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "pc3_common.ps1")

$cfg = Get-Pc3Config -ConfigPath $ConfigPath

function Stop-OwnedEngine {
    <#
    .SYNOPSIS
        仅在唯一确认目标进程归属后执行优雅停服，超时再强杀；-Force 绝不绕过身份校验（R2-01）。
    #>
    param(
        [Parameter(Mandatory = $true)][ValidateSet("comfyui", "tela")][string]$Engine
    )

    $info = Resolve-OwnedEngineProcess -Config $cfg -Engine $Engine
    if ($info.Status -eq "NONE") {
        Write-Host "[switch] $Engine phase=stop state=STOPPED (already inactive)"
        Remove-Pc3ProcessRecord -Engine $Engine
        return
    }
    if ($info.Status -eq "AMBIGUOUS") {
        throw "[switch] ERROR: $Engine phase=stop aborted ($($info.Reason))"
    }

    $targetPid = [int]$info.Pid
    $proc = Get-Process -Id $targetPid -ErrorAction SilentlyContinue
    if (-not $proc) {
        Remove-Pc3ProcessRecord -Engine $Engine
        return
    }

    # 先请求正常退出，等待最多 10 秒。
    Write-Host "[switch] $Engine phase=stop requesting graceful exit for PID=$targetPid..."
    try { $null = $proc.CloseMainWindow() } catch {}
    $exited = $false
    try { $exited = $proc.WaitForExit(10000) } catch {}

    if (-not $exited) {
        # 超时前再次复核进程身份，确认未被复用后才强制终止。
        $recheck = Resolve-OwnedEngineProcess -Config $cfg -Engine $Engine
        if ($recheck.Status -ne "OWNED" -or [int]$recheck.Pid -ne $targetPid) {
            throw "[switch] ERROR: $Engine phase=stop recheck failed before force kill ($($recheck.Reason))"
        }
        Stop-Process -Id $targetPid -Force -ErrorAction Stop
        Write-Host "[switch] $Engine phase=stop force-stopped verified PID=$targetPid"
    } else {
        Write-Host "[switch] $Engine phase=stop gracefully exited PID=$targetPid"
    }
    Remove-Pc3ProcessRecord -Engine $Engine
}

function Invoke-FreeTela {
    param([switch]$RequireUp)
    $st = Get-TelaEndpointStatus -Config $cfg
    if ($st.State -eq "STOPPED" -and -not $RequireUp) {
        Write-Host "[switch] tela phase=free skipped (STOPPED)"
        return
    }
    if ($st.State -ne "READY") {
        throw "[switch] ERROR: tela phase=free blocked because state=$($st.State) ($($st.Reason))"
    }
    try {
        $null = Invoke-RestMethod -Uri "$($cfg.TelaUrl)/free" -Method Post -TimeoutSec 5 -ErrorAction Stop
        Write-Host "[switch] tela phase=free VRAM freed ($($cfg.TelaUrl)/free)" -ForegroundColor Green
    } catch {
        throw "[switch] ERROR: tela phase=free POST $($cfg.TelaUrl)/free failed: $($_.Exception.Message)"
    }
}

function Invoke-FreeComfy {
    param([switch]$RequireUp)
    $st = Get-ComfyEndpointStatus -Config $cfg
    if ($st.State -eq "STOPPED" -and -not $RequireUp) {
        Write-Host "[switch] comfyui phase=free skipped (STOPPED)"
        return
    }
    if ($st.State -ne "READY") {
        throw "[switch] ERROR: comfyui phase=free blocked because state=$($st.State) ($($st.Reason))"
    }
    try {
        $body = '{"unload_models":true,"free_memory":true}'
        $null = Invoke-RestMethod -Uri "$($cfg.ComfyUrl)/free" -Method Post -ContentType "application/json" -Body $body -TimeoutSec 5 -ErrorAction Stop
        # ComfyUI /free 返回 200 仅表示工作线程收到标志，短轮询确认队列恢复且接口正常。
        Start-Sleep -Milliseconds 500
        $after = Get-ComfyEndpointStatus -Config $cfg
        if ($after.State -ne "READY") {
            throw "post-free status is $($after.State) ($($after.Reason))"
        }
        Write-Host "[switch] comfyui phase=free VRAM release confirmed ($($cfg.ComfyUrl)/free)" -ForegroundColor Green
    } catch {
        throw "[switch] ERROR: comfyui phase=free failed: $($_.Exception.Message)"
    }
}

function Assert-EnginesIdle {
    <#
    .SYNOPSIS
        白名单空闲检查：仅允许 STOPPED 或 READY 放行；ERROR/STARTING 始终中止，BUSY 仅允许 -Force 覆盖。
    #>
    param([switch]$CheckComfy, [switch]$CheckTela)

    if ($CheckComfy) {
        $cst = Get-ComfyEndpointStatus -Config $cfg
        if ($cst.State -eq "ERROR" -or $cst.State -eq "STARTING") {
            throw "[switch] ERROR: ComfyUI 当前状态为 $($cst.State) ($($cst.Reason))，无法确认空闲，已中止操作"
        }
        if ($cst.State -eq "BUSY" -and -not $Force) {
            throw "[switch] ERROR: ComfyUI 队列繁忙 (running=$($cst.Running), pending=$($cst.Pending))，已中止操作（如需强制请加 -Force）"
        }
    }
    if ($CheckTela) {
        $tst = Get-TelaEndpointStatus -Config $cfg
        if ($tst.State -eq "ERROR" -or $tst.State -eq "STARTING") {
            throw "[switch] ERROR: tela-serve 当前状态为 $($tst.State) ($($tst.Reason))，无法确认空闲，已中止操作"
        }
        if ($tst.State -eq "BUSY" -and -not $Force) {
            throw "[switch] ERROR: tela-serve 繁忙 (queued=$($tst.Queued), in_progress=$($tst.InProgress))，已中止操作（如需强制请加 -Force）"
        }
    }
}

function Show-Status {
    $cst = Get-ComfyEndpointStatus -Config $cfg
    $tst = Get-TelaEndpointStatus -Config $cfg
    Write-Host "=== Engine readiness (PC3) ===" -ForegroundColor Cyan
    if ($cst.State -eq "BUSY") {
        Write-Host ("  ComfyUI ({0}): BUSY (running={1}, pending={2})" -f $cfg.ComfyUrl, $cst.Running, $cst.Pending)
    } else {
        Write-Host ("  ComfyUI ({0}): {1}" -f $cfg.ComfyUrl, $cst.State)
    }
    if ($tst.State -eq "BUSY") {
        Write-Host ("  tela    ({0}): BUSY (queued={1}, in_progress={2})" -f $cfg.TelaUrl, $tst.Queued, $tst.InProgress)
    } else {
        Write-Host ("  tela    ({0}): {1}" -f $cfg.TelaUrl, $tst.State)
    }
    Write-Host "=== GPU memory ===" -ForegroundColor Cyan
    $nv = Get-Command nvidia-smi -ErrorAction SilentlyContinue
    if ($nv) {
        & $nv.Source --query-gpu=name,memory.used,memory.total,utilization.gpu --format=csv,noheader
    }
}

try {
    switch ($Mode) {
        "comfyui" {
            Assert-Pc3Paths -Config $cfg
            Assert-EnginesIdle -CheckComfy -CheckTela
            Invoke-FreeTela
            Stop-OwnedEngine -Engine "tela"
            $cst = Get-ComfyEndpointStatus -Config $cfg
            if ($cst.State -eq "STOPPED") {
                & (Join-Path $PSScriptRoot "start_comfyui_pc3.ps1") -Background -ConfigPath $cfg._ConfigPath
                if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
            }
            Show-Status
        }
        "tela" {
            Assert-Pc3Paths -Config $cfg -RequireTela
            Assert-EnginesIdle -CheckComfy -CheckTela
            Invoke-FreeComfy
            Stop-OwnedEngine -Engine "comfyui"
            $tst = Get-TelaEndpointStatus -Config $cfg
            if ($tst.State -eq "STOPPED") {
                & (Join-Path $PSScriptRoot "start_tela_serve.ps1") -Background -ConfigPath $cfg._ConfigPath
                if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
            }
            Show-Status
        }
        "both" {
            Assert-Pc3Paths -Config $cfg -RequireTela
            # R2-06: 先检查已运行服务是否空闲，有任务或异常绝不先行启动另一引擎。
            Assert-EnginesIdle -CheckComfy -CheckTela

            # 1. 按需启动 Tela -> 等待 READY -> 复查空闲后停放显存。
            $tst = Get-TelaEndpointStatus -Config $cfg
            if ($tst.State -eq "STOPPED") {
                & (Join-Path $PSScriptRoot "start_tela_serve.ps1") -Background -ConfigPath $cfg._ConfigPath
                if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
            }
            Assert-EnginesIdle -CheckComfy -CheckTela
            Invoke-FreeTela -RequireUp

            # 2. 按需启动 ComfyUI，并强制校验薄节点与独立 Hook（已运行时同样复核）。
            $cst = Get-ComfyEndpointStatus -Config $cfg
            if ($cst.State -eq "STOPPED") {
                & (Join-Path $PSScriptRoot "start_comfyui_pc3.ps1") -Background -RequireTelaNodes -ConfigPath $cfg._ConfigPath
                if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
            } else {
                $coex = Test-ComfyCoexistenceReady -Config $cfg
                if (-not $coex.Ok) {
                    throw "[switch] ERROR: 已运行的 ComfyUI 未通过共存就绪校验：$($coex.Reason)"
                }
            }
            Show-Status
        }
        "free" {
            # R2-08: 手动释放同样复用空闲保护，防止中断在途推理。
            Assert-EnginesIdle -CheckComfy -CheckTela
            Invoke-FreeTela
            Invoke-FreeComfy
            Show-Status
        }
        "status" {
            Show-Status
        }
    }
} catch {
    Write-Error $_.Exception.Message
    exit 1
}
