# PC3 Windows 运维脚本共享函数库（兼容 Windows PowerShell 5.1）
# 提供统一配置加载、关键路径强校验、系统资源自检以及引擎 HTTP 状态探测。

Set-StrictMode -Version Latest

function Get-Pc3Config {
    <#
    .SYNOPSIS
        加载 PC3 本地配置，优先读取 deploy/windows/pc3.config.psd1，否则回退至模板文件。
    #>
    param(
        [string]$ConfigPath = ""
    )

    $repoRoot = Split-Path -Parent $PSScriptRoot
    if (-not $ConfigPath) {
        $localCfg = Join-Path $repoRoot "deploy\windows\pc3.config.psd1"
        $exampleCfg = Join-Path $repoRoot "deploy\windows\pc3.config.psd1.example"
        if (Test-Path -LiteralPath $localCfg) {
            $ConfigPath = $localCfg
        } elseif (Test-Path -LiteralPath $exampleCfg) {
            $ConfigPath = $exampleCfg
        } else {
            throw "未找到 PC3 配置文件：$localCfg 或 $exampleCfg"
        }
    }

    if (-not (Test-Path -LiteralPath $ConfigPath)) {
        throw "指定的配置文件不存在：$ConfigPath"
    }

    $cfg = Import-PowerShellDataFile -Path $ConfigPath
    # 展开环境变量占位符（例如 %LOCALAPPDATA%）。
    if ($cfg.TelaExe) {
        $cfg.TelaExe = [Environment]::ExpandEnvironmentVariables([string]$cfg.TelaExe)
    }
    $cfg["_ConfigPath"] = $ConfigPath
    $cfg["_RepoRoot"] = $repoRoot
    $cfg["ComfyUrl"] = "http://$($cfg.ComfyListenHost):$($cfg.ComfyPort)"
    $cfg["TelaUrl"] = "http://$($cfg.TelaListenAddr)"
    return $cfg
}

function Assert-Pc3Paths {
    <#
    .SYNOPSIS
        启动前强制校验外接 E 盘、内置 Python、main.py 与模型目录，缺失时直接报错，绝不回退旧目录。
    #>
    param(
        [Parameter(Mandatory = $true)][hashtable]$Config,
        [switch]$RequireTela
    )

    $driveRoot = [System.IO.Path]::GetPathRoot($Config.ComfyPackageRoot)
    if (-not (Test-Path -LiteralPath $driveRoot)) {
        throw "外接盘 $driveRoot 未挂载，请连接移动 SSD 后重试（禁止自动回退到 D 盘旧目录）。"
    }

    $required = @(
        @{ Name = "整合包根目录"; Path = $Config.ComfyPackageRoot },
        @{ Name = "内置 Python"; Path = $Config.PythonExe },
        @{ Name = "ComfyUI 目录"; Path = $Config.ComfyDir },
        @{ Name = "ComfyUI main.py"; Path = $Config.ComfyMainPy },
        @{ Name = "共享模型目录"; Path = $Config.ModelsDir }
    )
    if ($RequireTela) {
        $required += @{ Name = "Tela 可执行文件"; Path = $Config.TelaExe }
    }

    foreach ($item in $required) {
        if (-not (Test-Path -LiteralPath $item.Path)) {
            throw "关键路径缺失 [$($item.Name)]: $($item.Path)"
        }
    }
}

function Show-Pc3Resources {
    <#
    .SYNOPSIS
        输出当前可用系统内存与 C/D/E 三盘剩余空间，并在资源紧张时给出提醒。
    #>
    param(
        [Parameter(Mandatory = $true)][hashtable]$Config
    )

    try {
        $os = Get-CimInstance -ClassName Win32_OperatingSystem
        $freeRamGB = [math]::Round($os.FreePhysicalMemory / 1MB, 2)
        $totalRamGB = [math]::Round($os.TotalVisibleMemorySize / 1MB, 2)
        Write-Host ("[resource] 系统内存: 空闲 {0} GiB / 总计 {1} GiB (Tela 预算 {2})" -f $freeRamGB, $totalRamGB, $Config.TelaRamBudget)
        if ($freeRamGB -lt [double]$Config.MinFreeRamGB) {
            Write-Warning ("当前空闲内存 ({0} GiB) 低于建议阈值 ({1} GiB)，请关闭占用内存的其他应用或使用低内存预算。" -f $freeRamGB, $Config.MinFreeRamGB)
        }
    } catch {
        Write-Warning "无法读取系统内存信息：$($_.Exception.Message)"
    }

    foreach ($driveName in @("C", "D", "E")) {
        $drive = Get-PSDrive -Name $driveName -ErrorAction SilentlyContinue
        if ($drive) {
            $freeGB = [math]::Round($drive.Free / 1GB, 2)
            Write-Host ("[resource] {0} 盘剩余空间: {1} GiB" -f $driveName, $freeGB)
            if ($freeGB -lt [double]$Config.MinFreeDiskGB) {
                Write-Warning ("{0} 盘剩余空间偏低 ({1} GiB < {2} GiB)" -f $driveName, $freeGB, $Config.MinFreeDiskGB)
            }
        } else {
            Write-Warning ("{0} 盘未检测到或未挂载" -f $driveName)
        }
    }
}

function Get-ComfyEndpointStatus {
    <#
    .SYNOPSIS
        查询 ComfyUI 就绪状态与队列任务数，返回 STOPPED / STARTING / READY / BUSY / ERROR。
    #>
    param(
        [Parameter(Mandatory = $true)][string]$ComfyUrl
    )

    try {
        $null = Invoke-RestMethod -Uri "$ComfyUrl/system_stats" -Method Get -TimeoutSec 2
    } catch {
        return @{ State = "STOPPED"; Running = 0; Pending = 0 }
    }

    try {
        $queue = Invoke-RestMethod -Uri "$ComfyUrl/queue" -Method Get -TimeoutSec 3
        $running = @($queue.queue_running).Count
        $pending = @($queue.queue_pending).Count
        if ($running -gt 0 -or $pending -gt 0) {
            return @{ State = "BUSY"; Running = $running; Pending = $pending }
        }
        return @{ State = "READY"; Running = 0; Pending = 0 }
    } catch {
        return @{ State = "ERROR"; Running = -1; Pending = -1 }
    }
}

function Get-TelaEndpointStatus {
    <#
    .SYNOPSIS
        严格按 JSON 布尔字段解析 Tela /health 状态，返回 STOPPED / STARTING / READY / BUSY / ERROR。
    #>
    param(
        [Parameter(Mandatory = $true)][string]$TelaUrl
    )

    try {
        $health = Invoke-RestMethod -Uri "$TelaUrl/health" -Method Get -TimeoutSec 2
    } catch {
        return @{ State = "STOPPED"; Raw = $null }
    }

    if ($null -eq $health) {
        return @{ State = "ERROR"; Raw = $null }
    }

    $isBusy = $false
    foreach ($field in @("busy", "active_jobs", "in_flight", "running")) {
        if ($health.PSObject.Properties.Name -contains $field) {
            if ([bool]$health.$field) { $isBusy = $true }
        }
    }
    if ($isBusy) {
        return @{ State = "BUSY"; Raw = $health }
    }
    if ($health.PSObject.Properties.Name -contains "ready") {
        if ($health.ready -eq $true) {
            return @{ State = "READY"; Raw = $health }
        }
        if ($health.ready -eq $false) {
            return @{ State = "STARTING"; Raw = $health }
        }
    }
    return @{ State = "ERROR"; Raw = $health }
}
