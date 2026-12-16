# PC3 PowerShell 自动化回归测试（覆盖 R3-01、R3-02、R3-03、R2-02）
# 可分别在 Windows PowerShell 5.1 (powershell.exe) 与 PowerShell 7 (pwsh) 中运行。
$ErrorActionPreference = "Stop"

$repoRoot = Split-Path -Parent $PSScriptRoot
$failures = 0

function Assert-True {
    param([bool]$Condition, [string]$Message)
    if (-not $Condition) {
        Write-Host "[FAIL] $Message" -ForegroundColor Red
        $script:failures++
    } else {
        Write-Host "[PASS] $Message" -ForegroundColor Green
    }
}

Write-Host "=== PowerShell Version: $($PSVersionTable.PSVersion) ===" -ForegroundColor Cyan

# 1. R3-01: 检查 UTF-8 BOM 与磁盘原文件 Parser.ParseFile 零语法错误
$psFiles = @(
    "deploy\windows\pc3.config.psd1.example",
    "scripts\pc3_common.ps1",
    "scripts\setup_comfyui_aki.ps1",
    "scripts\download_local_image_model.ps1",
    "scripts\doctor_pc3.ps1",
    "scripts\start_tela_serve.ps1",
    "scripts\start_comfyui_pc3.ps1",
    "scripts\switch_engine.ps1",
    "tests\test_pc3_scripts.ps1"
)
foreach ($rel in $psFiles) {
    $full = Join-Path $repoRoot $rel
    $raw = [System.IO.File]::ReadAllBytes($full)
    $hasBom = ($raw.Length -ge 3 -and $raw[0] -eq 0xEF -and $raw[1] -eq 0xBB -and $raw[2] -eq 0xBF)
    Assert-True $hasBom "R3-01 BOM check: $rel"

    $tokens = $null
    $parseErrors = $null
    $null = [System.Management.Automation.Language.Parser]::ParseFile($full, [ref]$tokens, [ref]$parseErrors)
    Assert-True ($parseErrors.Count -eq 0) "R3-01 ParseFile 0 errors: $rel (count=$($parseErrors.Count))"
}

# 加载公共脚本
. (Join-Path $repoRoot "scripts\pc3_common.ps1")

# 2. R3-02: UTC Ticks / DateTime / ISO 8601 跨版本往返一致性
$dtUtc = [datetime]::new(2026, 12, 17, 0, 15, 10, [System.DateTimeKind]::Utc).AddTicks(1234567)
$expectedTicks = [int64]$dtUtc.Ticks
$isoStr = $dtUtc.ToString("o")
$jsonRoundTrip = (@{ start_time_utc_ticks = $expectedTicks; start_time_utc = $isoStr } | ConvertTo-Json) | ConvertFrom-Json

Assert-True ((ConvertTo-UtcTicks $jsonRoundTrip.start_time_utc_ticks) -eq $expectedTicks) "R3-02 Int64 ticks roundtrip"
Assert-True ((ConvertTo-UtcTicks $jsonRoundTrip.start_time_utc) -eq $expectedTicks) "R3-02 ISO/DateTime roundtrip"
Assert-True ((ConvertTo-UtcTicks $dtUtc) -eq $expectedTicks) "R3-02 DateTime direct conversion"
Assert-True ($null -eq (ConvertTo-UtcTicks "not-a-date")) "R3-02 invalid date returns null"
Assert-True ($null -eq (ConvertTo-UtcTicks $true)) "R3-02 bool returns null"

# 3. R3-03: 含空格路径、其他目录同名文件、相对路径与不同端口 Tela
$fakeCfg = @{
    PythonExe   = "E:\workplcae\ComfyUI-aki-v3.2\python\python.exe"
    ComfyMainPy = "E:\workplcae\ComfyUI-aki-v3.2\ComfyUI\main.py"
    TelaExe     = "C:\Users\bibao\AppData\Local\tela\bin\tela.exe"
    TelaPort    = 8080
}
$spaceCfg = @{
    PythonExe   = "E:\My Apps\ComfyUI\python\python.exe"
    ComfyMainPy = "E:\My Apps\ComfyUI\ComfyUI\main.py"
    TelaExe     = "C:\Users\bibao\AppData\Local\tela\bin\tela.exe"
    TelaPort    = 8080
}

Assert-True (Test-CommandLineMatchesEngine -Config $fakeCfg -Engine "comfyui" -ExecutablePath $fakeCfg.PythonExe -CommandLine "`"$($fakeCfg.PythonExe)`" `"$($fakeCfg.ComfyMainPy)`" --listen 127.0.0.1 --port 8188") "R3-03 exact ComfyUI path matches"
Assert-True (Test-CommandLineMatchesEngine -Config $spaceCfg -Engine "comfyui" -ExecutablePath $spaceCfg.PythonExe -CommandLine "`"$($spaceCfg.PythonExe)`" -B `"$($spaceCfg.ComfyMainPy)`" --port 8188") "R3-03 spaced ComfyUI path matches"
Assert-True (-not (Test-CommandLineMatchesEngine -Config $fakeCfg -Engine "comfyui" -ExecutablePath $fakeCfg.PythonExe -CommandLine "`"$($fakeCfg.PythonExe)`" `"D:\Other App\main.py`" --port 8188")) "R3-03 spaced unrelated main.py rejected"
Assert-True (-not (Test-CommandLineMatchesEngine -Config $fakeCfg -Engine "comfyui" -ExecutablePath $fakeCfg.PythonExe -CommandLine "`"$($fakeCfg.PythonExe)`" main.py --port 8188")) "R3-03 relative main.py without trusted record rejected"
Assert-True (Test-CommandLineMatchesEngine -Config $fakeCfg -Engine "comfyui" -ExecutablePath $fakeCfg.PythonExe -CommandLine "`"$($fakeCfg.PythonExe)`" main.py --port 8188" -AllowRelativeWithTrustedRecord) "R3-03 relative main.py with trusted record accepted"
Assert-True (-not (Test-CommandLineMatchesEngine -Config $fakeCfg -Engine "tela" -ExecutablePath $fakeCfg.TelaExe -CommandLine "`"$($fakeCfg.TelaExe)`" serve --listen 127.0.0.1:8900")) "R3-03 unrelated Tela port 8900 rejected"
Assert-True (Test-CommandLineMatchesEngine -Config $fakeCfg -Engine "tela" -ExecutablePath $fakeCfg.TelaExe -CommandLine "`"$($fakeCfg.TelaExe)`" serve --listen 127.0.0.1:8080") "R3-03 matching Tela port 8080 accepted"

# 4. R2-02: /health JSON 状态矩阵
$matrix = @(
    @{ Json = '{"ready":true,"jobs_queued":0,"jobs_in_progress":1}'; Expected = "BUSY" },
    @{ Json = '{"ready":true,"jobs_queued":2,"jobs_in_progress":0}'; Expected = "BUSY" },
    @{ Json = '{"ready":false,"jobs_queued":0,"jobs_in_progress":0}'; Expected = "STARTING" },
    @{ Json = '{"ready":true,"jobs_queued":0,"jobs_in_progress":0}'; Expected = "READY" },
    @{ Json = '{"ready":true}'; Expected = "ERROR" },
    @{ Json = '{"ready":"true","jobs_queued":0,"jobs_in_progress":0}'; Expected = "ERROR" },
    @{ Json = '{"ready":true,"jobs_queued":-1,"jobs_in_progress":0}'; Expected = "ERROR" },
    @{ Json = '{"ready":true,"jobs_queued":true,"jobs_in_progress":0}'; Expected = "ERROR" }
)
foreach ($c in $matrix) {
    $res = Resolve-TelaHealthState -Health ($c.Json | ConvertFrom-Json)
    Assert-True ($res.State -eq $c.Expected) "R2-02 $($c.Json) -> $($c.Expected) (got $($res.State))"
}

if ($failures -gt 0) {
    Write-Host "`nTOTAL FAILURES: $failures" -ForegroundColor Red
    exit 1
}
Write-Host "`nALL POWERSHELL REGRESSION TESTS PASSED!" -ForegroundColor Green
exit 0
