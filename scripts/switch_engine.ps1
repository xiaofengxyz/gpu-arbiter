# PC3 Windows 引擎切换脚本，与 Linux switch_engine.sh 语义对齐：
# 支持 comfyui | tela | both | free | status，提供队列繁忙保护与非零失败退出码。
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

function Stop-EngineProcess {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][scriptblock]$Matcher
    )

    $procs = @(Get-CimInstance -ClassName Win32_Process | Where-Object $Matcher)
    if ($procs.Count -eq 0) {
        Write-Host "[switch] $Name phase=stop state=STOPPED (already inactive)"
        return
    }
    foreach ($p in $procs) {
        try {
            Stop-Process -Id $p.ProcessId -Force -ErrorAction Stop
            Write-Host "[switch] $Name phase=stop terminated PID=$($p.ProcessId)"
        } catch {
            throw "[switch] ERROR: $Name phase=stop failed for PID=$($p.ProcessId): $($_.Exception.Message)"
        }
    }
}

function Invoke-FreeTela {
    param([switch]$RequireUp)
    $st = Get-TelaEndpointStatus -TelaUrl $cfg.TelaUrl
    if ($st.State -eq "STOPPED" -and -not $RequireUp) {
        Write-Host "[switch] tela phase=free skipped (STOPPED)"
        return
    }
    try {
        $null = Invoke-RestMethod -Uri "$($cfg.TelaUrl)/free" -Method Post -TimeoutSec 5
        Write-Host "[switch] tela phase=free VRAM freed ($($cfg.TelaUrl)/free)" -ForegroundColor Green
    } catch {
        throw "[switch] ERROR: tela phase=free POST $($cfg.TelaUrl)/free failed: $($_.Exception.Message)"
    }
}

function Invoke-FreeComfy {
    param([switch]$RequireUp)
    $st = Get-ComfyEndpointStatus -ComfyUrl $cfg.ComfyUrl
    if ($st.State -eq "STOPPED" -and -not $RequireUp) {
        Write-Host "[switch] comfyui phase=free skipped (STOPPED)"
        return
    }
    try {
        $body = '{"unload_models":true,"free_memory":true}'
        $null = Invoke-RestMethod -Uri "$($cfg.ComfyUrl)/free" -Method Post -ContentType "application/json" -Body $body -TimeoutSec 5
        Write-Host "[switch] comfyui phase=free VRAM freed ($($cfg.ComfyUrl)/free)" -ForegroundColor Green
    } catch {
        throw "[switch] ERROR: comfyui phase=free POST $($cfg.ComfyUrl)/free failed: $($_.Exception.Message)"
    }
}

function Assert-EnginesIdle {
    param([switch]$CheckComfy, [switch]$CheckTela)
    if ($Force) { return }

    if ($CheckComfy) {
        $cst = Get-ComfyEndpointStatus -ComfyUrl $cfg.ComfyUrl
        if ($cst.State -eq "BUSY") {
            throw "[switch] ERROR: ComfyUI 队列繁忙 (running=$($cst.Running), pending=$($cst.Pending))，已中止切换以保护在途任务（如需强制请加 -Force）"
        }
        if ($cst.State -eq "ERROR") {
            throw "[switch] ERROR: ComfyUI 状态异常，无法确认队列是否空闲，已中止切换"
        }
    }
    if ($CheckTela) {
        $tst = Get-TelaEndpointStatus -TelaUrl $cfg.TelaUrl
        if ($tst.State -eq "BUSY") {
            throw "[switch] ERROR: tela-serve 处于 BUSY 状态，已中止切换"
        }
    }
}

function Show-Status {
    $cst = Get-ComfyEndpointStatus -ComfyUrl $cfg.ComfyUrl
    $tst = Get-TelaEndpointStatus -TelaUrl $cfg.TelaUrl
    Write-Host "=== Engine readiness (PC3) ===" -ForegroundColor Cyan
    if ($cst.State -eq "BUSY") {
        Write-Host ("  ComfyUI ({0}): BUSY (running={1}, pending={2})" -f $cfg.ComfyUrl, $cst.Running, $cst.Pending)
    } else {
        Write-Host ("  ComfyUI ({0}): {1}" -f $cfg.ComfyUrl, $cst.State)
    }
    Write-Host ("  tela    ({0}): {1}" -f $cfg.TelaUrl, $tst.State)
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
            Stop-EngineProcess -Name "tela-serve" -Matcher { $_.Name -eq "tela.exe" -and $_.CommandLine -like "*serve*" }
            $cst = Get-ComfyEndpointStatus -ComfyUrl $cfg.ComfyUrl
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
            Stop-EngineProcess -Name "ComfyUI" -Matcher { $_.Name -eq "python.exe" -and $_.CommandLine -like "*main.py*" }
            $tst = Get-TelaEndpointStatus -TelaUrl $cfg.TelaUrl
            if ($tst.State -eq "STOPPED") {
                & (Join-Path $PSScriptRoot "start_tela_serve.ps1") -Background -ConfigPath $cfg._ConfigPath
                if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
            }
            Show-Status
        }
        "both" {
            Assert-Pc3Paths -Config $cfg -RequireTela
            $tst = Get-TelaEndpointStatus -TelaUrl $cfg.TelaUrl
            if ($tst.State -eq "STOPPED") {
                & (Join-Path $PSScriptRoot "start_tela_serve.ps1") -Background -ConfigPath $cfg._ConfigPath
                if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
            }
            Assert-EnginesIdle -CheckComfy -CheckTela
            Invoke-FreeTela -RequireUp
            $cst = Get-ComfyEndpointStatus -ComfyUrl $cfg.ComfyUrl
            if ($cst.State -eq "STOPPED") {
                & (Join-Path $PSScriptRoot "start_comfyui_pc3.ps1") -Background -ConfigPath $cfg._ConfigPath
                if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
            }
            Show-Status
        }
        "free" {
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
