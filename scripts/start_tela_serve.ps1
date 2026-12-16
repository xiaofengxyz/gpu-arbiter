# PC3 标准 tela serve 启动脚本（RTX 4060 sm_89，离线模式 + 进程归属记录 + 严格就绪轮询）
param(
    [switch]$Background,
    [string]$ConfigPath = ""
)

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "pc3_common.ps1")

$cfg = Get-Pc3Config -ConfigPath $ConfigPath
Assert-Pc3Paths -Config $cfg -RequireTela
Show-Pc3Resources -Config $cfg

if (-not (Test-Path -LiteralPath $cfg.SpillDir)) {
    New-Item -ItemType Directory -Force -Path $cfg.SpillDir | Out-Null
}

# 防止在端口已被占用或实例已存在时重复拉起。
$existing = Resolve-OwnedEngineProcess -Config $cfg -Engine "tela"
if ($existing.Status -eq "AMBIGUOUS") {
    Write-Error "[tela] $($existing.Reason)"
    exit 1
}
if ($existing.Status -eq "OWNED") {
    Write-Error "[tela] 目标实例已在运行 (PID=$($existing.Pid))，拒绝重复启动。"
    exit 1
}

$env:TELA_OFFLINE = [string]$cfg.TelaOffline
$env:TELA_MODELS = $cfg.ModelsDir
$env:TELA_SPILL_DIR = $cfg.SpillDir

$argsList = @(
    "serve",
    "--listen", $cfg.TelaListenAddr,
    "--models", $cfg.ModelsDir,
    "--checkpoint", $cfg.TelaCheckpoint,
    "--quant", "dit=$($cfg.TelaDitQuant)",
    "--quant", "text=$($cfg.TelaTextQuant)",
    "--quant", "vae-video-enc=$($cfg.TelaVaeEncQuant)",
    "--quant", "vae-video-dec=$($cfg.TelaVaeDecQuant)",
    "--sampler", $cfg.TelaSampler,
    "--steps", [string]$cfg.TelaSteps,
    "--vram-budget", $cfg.TelaVramBudget,
    "--ram-budget", $cfg.TelaRamBudget,
    "--spill-dir", $cfg.SpillDir,
    "--spark", "off",
    "--step-cache", "off"
)

if (-not $Background) {
    Write-Host "[tela] 前台启动 tela serve ($($cfg.TelaListenAddr))..." -ForegroundColor Cyan
    & $cfg.TelaExe @argsList
    exit $LASTEXITCODE
}

Write-Host "[tela] 后台启动 tela serve ($($cfg.TelaListenAddr))..." -ForegroundColor Cyan
$proc = Start-Process -FilePath $cfg.TelaExe -ArgumentList $argsList -PassThru -WindowStyle Minimized
Save-Pc3ProcessRecord -Engine "tela" -ProcessId $proc.Id -ExecutablePath $cfg.TelaExe -Port ([int]$cfg.TelaPort)

$deadline = (Get-Date).AddSeconds([int]$cfg.ReadyTimeoutSec)
while ((Get-Date) -lt $deadline) {
    if ($proc.HasExited) {
        Remove-Pc3ProcessRecord -Engine "tela"
        Write-Error "[tela] 进程提前退出，退出码：$($proc.ExitCode)"
        exit 1
    }
    $st = Get-TelaEndpointStatus -Config $cfg
    if ($st.State -eq "READY") {
        Write-Host "[tela] 就绪 (PID=$($proc.Id), State=READY)" -ForegroundColor Green
        exit 0
    }
    Start-Sleep -Seconds 1
}

Write-Error "[tela] 在 $($cfg.ReadyTimeoutSec)s 内未达到 READY (ready=true, jobs=0) 状态 ($($cfg.TelaUrl)/health)"
exit 1
