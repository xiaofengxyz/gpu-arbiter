# PC3 Windows 运维脚本共享函数库（兼容 Windows PowerShell 5.1）
# 提供统一配置加载、进程归属强校验、精确 HTTP/JSON 状态探测与共存就绪检查。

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
    if ($cfg.TelaExe) {
        $cfg.TelaExe = [Environment]::ExpandEnvironmentVariables([string]$cfg.TelaExe)
    }

    # 解析 Tela 监听端口，供进程与端口归属校验使用。
    $telaPort = 8080
    if ($cfg.TelaListenAddr -match ':(\d+)$') {
        $telaPort = [int]$Matches[1]
    }
    $cfg["TelaPort"] = $telaPort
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

# ==================== 进程归属记录与强校验（R2-01） ====================

function Get-Pc3RuntimeStatePath {
    $dir = Join-Path $env:LOCALAPPDATA "gpu-arbiter"
    if (-not (Test-Path -LiteralPath $dir)) {
        New-Item -ItemType Directory -Force -Path $dir | Out-Null
    }
    return (Join-Path $dir "pc3_runtime.json")
}

function Read-Pc3RuntimeState {
    $path = Get-Pc3RuntimeStatePath
    if (-not (Test-Path -LiteralPath $path)) {
        return @{}
    }
    try {
        $raw = Get-Content -LiteralPath $path -Raw -Encoding UTF8
        if (-not $raw.Trim()) { return @{} }
        $obj = $raw | ConvertFrom-Json
        $map = @{}
        foreach ($p in $obj.PSObject.Properties) {
            $map[$p.Name] = $p.Value
        }
        return $map
    } catch {
        return @{}
    }
}

function ConvertTo-UtcTicks {
    <#
    .SYNOPSIS
        将 Int64 Ticks、DateTime（PowerShell 7 反序列化结果）或 ISO 8601 字符串统一转为 UTC Int64 Ticks。
        无法可靠解析时返回 $null，由调用方拒绝操作（R3-02）。
    #>
    param($Value)

    if ($null -eq $Value -or $Value -is [bool]) {
        return $null
    }
    if ($Value -is [int64] -or $Value -is [int] -or $Value -is [uint64] -or $Value -is [uint32]) {
        $ticks = [int64]$Value
        if ($ticks -gt 0) { return $ticks }
        return $null
    }
    if ($Value -is [datetime]) {
        return [int64]$Value.ToUniversalTime().Ticks
    }
    if ($Value -is [string]) {
        $s = $Value.Trim()
        if (-not $s) { return $null }
        $parsedLong = [int64]0
        if ([int64]::TryParse($s, [ref]$parsedLong) -and $parsedLong -gt 0) {
            return $parsedLong
        }
        $parsedDt = [datetime]::MinValue
        $styles = [System.Globalization.DateTimeStyles]::RoundtripKind
        if ([datetime]::TryParse($s, [System.Globalization.CultureInfo]::InvariantCulture, $styles, [ref]$parsedDt)) {
            return [int64]$parsedDt.ToUniversalTime().Ticks
        }
    }
    return $null
}

function Save-Pc3ProcessRecord {
    <#
    .SYNOPSIS
        记录由脚本启动的引擎 PID、UTC Ticks 启动时间、可执行路径和配置端口，供安全停服核对。
    #>
    param(
        [Parameter(Mandatory = $true)][ValidateSet("comfyui", "tela")][string]$Engine,
        [Parameter(Mandatory = $true)][int]$ProcessId,
        [Parameter(Mandatory = $true)][string]$ExecutablePath,
        [Parameter(Mandatory = $true)][int]$Port
    )

    $proc = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    $startUtc = ""
    $startTicks = [int64]0
    if ($proc) {
        try {
            $dtUtc = $proc.StartTime.ToUniversalTime()
            $startUtc = $dtUtc.ToString("o")
            $startTicks = [int64]$dtUtc.Ticks
        } catch {}
    }

    $state = Read-Pc3RuntimeState
    $state[$Engine] = @{
        pid                  = $ProcessId
        start_time_utc_ticks = $startTicks
        start_time_utc       = $startUtc
        executable_path      = $ExecutablePath
        port                 = $Port
    }
    $path = Get-Pc3RuntimeStatePath
    $json = $state | ConvertTo-Json -Depth 5
    Set-Content -LiteralPath $path -Value $json -Encoding UTF8
}

function Remove-Pc3ProcessRecord {
    param(
        [Parameter(Mandatory = $true)][ValidateSet("comfyui", "tela")][string]$Engine
    )
    $state = Read-Pc3RuntimeState
    if ($state.ContainsKey($Engine)) {
        $state.Remove($Engine)
        $path = Get-Pc3RuntimeStatePath
        $json = $state | ConvertTo-Json -Depth 5
        Set-Content -LiteralPath $path -Value $json -Encoding UTF8
    }
}

function Get-ListeningPidsByPort {
    <#
    .SYNOPSIS
        查询正在监听指定 TCP 本地端口的进程 PID 列表。
    #>
    param(
        [Parameter(Mandatory = $true)][int]$Port
    )

    $pids = @()
    try {
        $conns = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction Stop)
        $pids = @($conns | Select-Object -ExpandProperty OwningProcess -Unique | Where-Object { $_ -gt 0 })
        return $pids
    } catch {
        # 回退使用 netstat -ano 解析监听端口
        $lines = @(netstat -ano -p TCP 2>$null)
        foreach ($line in $lines) {
            if ($line -match "^\s*TCP\s+\S+:(\d+)\s+\S+\s+LISTENING\s+(\d+)\s*$") {
                if ([int]$Matches[1] -eq $Port) {
                    $pidVal = [int]$Matches[2]
                    if ($pidVal -gt 0 -and ($pids -notcontains $pidVal)) {
                        $pids += $pidVal
                    }
                }
            }
        }
        return $pids
    }
}

function Split-WindowsCommandLine {
    <#
    .SYNOPSIS
        按 Windows 参数规则拆分命令行字符串，正确保留双引号内含空格的路径（R3-03）。
    #>
    param([string]$CommandLine)

    $tokens = New-Object System.Collections.Generic.List[string]
    if (-not $CommandLine) { return @() }

    $current = New-Object System.Text.StringBuilder
    $inQuotes = $false
    $len = $CommandLine.Length
    for ($i = 0; $i -lt $len; $i++) {
        $ch = $CommandLine[$i]
        if ($ch -eq '"') {
            $inQuotes = -not $inQuotes
        } elseif ([char]::IsWhiteSpace($ch) -and -not $inQuotes) {
            if ($current.Length -gt 0) {
                $tokens.Add($current.ToString())
                $null = $current.Clear()
            }
        } else {
            $null = $current.Append($ch)
        }
    }
    if ($current.Length -gt 0) {
        $tokens.Add($current.ToString())
    }
    return $tokens.ToArray()
}

function Get-PythonScriptArgument {
    <#
    .SYNOPSIS
        从已分词的 Python 命令行中提取主脚本路径；若为 -m/-c 执行则返回 $null。
    #>
    param([string[]]$Tokens)

    if (-not $Tokens -or $Tokens.Count -lt 2) { return $null }
    $i = 1
    while ($i -lt $Tokens.Count) {
        $arg = $Tokens[$i]
        if ($arg -eq "--") {
            if ($i + 1 -lt $Tokens.Count) { return $Tokens[$i + 1] }
            return $null
        }
        if ($arg -eq "-m" -or $arg -eq "-c") {
            return $null
        }
        if ($arg -eq "-W" -or $arg -eq "-X" -or $arg -eq "--check-hash-based-pycs") {
            $i += 2
            continue
        }
        if ($arg.StartsWith("-")) {
            $i += 1
            continue
        }
        return $arg
    }
    return $null
}

function Test-CommandLineMatchesEngine {
    <#
    .SYNOPSIS
        纯函数：核对可执行路径与命令行是否严格匹配目标引擎实例（便于单元测试与跨版本验证）。
    #>
    param(
        [Parameter(Mandatory = $true)][hashtable]$Config,
        [Parameter(Mandatory = $true)][ValidateSet("comfyui", "tela")][string]$Engine,
        [Parameter(Mandatory = $true)][string]$ExecutablePath,
        [Parameter(Mandatory = $true)][string]$CommandLine,
        [switch]$AllowRelativeWithTrustedRecord
    )

    if (-not $ExecutablePath -or -not $CommandLine) {
        return $false
    }

    $tokens = @(Split-WindowsCommandLine -CommandLine $CommandLine)
    if ($tokens.Count -lt 2) {
        return $false
    }

    if ($Engine -eq "comfyui") {
        $expectedExe = [System.IO.Path]::GetFullPath($Config.PythonExe)
        $actualExe = [System.IO.Path]::GetFullPath($ExecutablePath)
        if ($actualExe -ine $expectedExe) {
            return $false
        }
        $scriptArg = Get-PythonScriptArgument -Tokens $tokens
        if (-not $scriptArg) {
            return $false
        }
        if ([System.IO.Path]::IsPathRooted($scriptArg)) {
            $expectedMain = [System.IO.Path]::GetFullPath($Config.ComfyMainPy)
            $actualMain = [System.IO.Path]::GetFullPath($scriptArg)
            return ($actualMain -ieq $expectedMain)
        }
        # 相对路径（如 main.py）仅在存在已核验的可信运行记录时才放行，否则判为不可确认。
        if ($AllowRelativeWithTrustedRecord) {
            $leaf = [System.IO.Path]::GetFileName($scriptArg)
            return ($leaf -ieq "main.py")
        }
        return $false
    }

    if ($Engine -eq "tela") {
        $expectedExe = [System.IO.Path]::GetFullPath($Config.TelaExe)
        $actualExe = [System.IO.Path]::GetFullPath($ExecutablePath)
        if ($actualExe -ine $expectedExe) {
            return $false
        }
        $hasServe = $false
        $listenVal = $null
        for ($i = 1; $i -lt $tokens.Count; $i++) {
            if ($tokens[$i] -ieq "serve") { $hasServe = $true }
            if ($tokens[$i] -ieq "--listen" -and ($i + 1) -lt $tokens.Count) {
                $listenVal = $tokens[$i + 1]
            } elseif ($tokens[$i] -like "--listen=*") {
                $listenVal = $tokens[$i].Substring(9)
            }
        }
        if (-not $hasServe) {
            return $false
        }
        if ($listenVal -and ($listenVal -notmatch ":$($Config.TelaPort)$")) {
            return $false
        }
        return $true
    }

    return $false
}

function Test-ProcessMatchesEngine {
    <#
    .SYNOPSIS
        核对指定 PID 的可执行文件全路径与命令行是否严格属于配置中的目标引擎实例。
    #>
    param(
        [Parameter(Mandatory = $true)][hashtable]$Config,
        [Parameter(Mandatory = $true)][ValidateSet("comfyui", "tela")][string]$Engine,
        [Parameter(Mandatory = $true)][int]$ProcessId,
        [switch]$AllowRelativeWithTrustedRecord
    )

    $cim = Get-CimInstance -ClassName Win32_Process -Filter "ProcessId = $ProcessId" -ErrorAction SilentlyContinue
    if (-not $cim -or -not $cim.ExecutablePath -or -not $cim.CommandLine) {
        return $false
    }

    return (Test-CommandLineMatchesEngine `
        -Config $Config `
        -Engine $Engine `
        -ExecutablePath ([string]$cim.ExecutablePath) `
        -CommandLine ([string]$cim.CommandLine) `
        -AllowRelativeWithTrustedRecord:$AllowRelativeWithTrustedRecord)
}

function Resolve-OwnedEngineProcess {
    <#
    .SYNOPSIS
        结合监听端口、进程全路径与运行时记录（UTC Ticks），唯一确定目标引擎实例归属。
        返回 Status: NONE | OWNED | AMBIGUOUS。遇到 PID 复用、非本配置实例或多候选时返回 AMBIGUOUS。
    #>
    param(
        [Parameter(Mandatory = $true)][hashtable]$Config,
        [Parameter(Mandatory = $true)][ValidateSet("comfyui", "tela")][string]$Engine
    )

    $port = if ($Engine -eq "comfyui") { [int]$Config.ComfyPort } else { [int]$Config.TelaPort }
    $listeningPids = @(Get-ListeningPidsByPort -Port $port)

    $state = Read-Pc3RuntimeState
    $record = if ($state.ContainsKey($Engine)) { $state[$Engine] } else { $null }
    $recordPid = 0
    $recordAliveAndMatched = $false

    if ($record -and $record.pid) {
        $recordPid = [int]$record.pid
        $proc = Get-Process -Id $recordPid -ErrorAction SilentlyContinue
        if ($proc) {
            $actualTicks = $null
            try { $actualTicks = [int64]$proc.StartTime.ToUniversalTime().Ticks } catch {}
            $rawRecordTime = $null
            if ($record.PSObject.Properties.Name -contains "start_time_utc_ticks" -and $record.start_time_utc_ticks) {
                $rawRecordTime = $record.start_time_utc_ticks
            } elseif ($record.PSObject.Properties.Name -contains "start_time_utc") {
                $rawRecordTime = $record.start_time_utc
            }
            $expectedTicks = ConvertTo-UtcTicks $rawRecordTime

            if ($null -eq $actualTicks -or $null -eq $expectedTicks -or $actualTicks -ne $expectedTicks) {
                return @{
                    Status = "AMBIGUOUS"
                    Pid    = 0
                    Reason = "检测到 $Engine 状态记录 PID=$recordPid 启动时间不匹配或无法解析（疑似 PID 复用），已中止操作"
                }
            }
            if (Test-ProcessMatchesEngine -Config $Config -Engine $Engine -ProcessId $recordPid -AllowRelativeWithTrustedRecord) {
                $recordAliveAndMatched = $true
            } else {
                return @{
                    Status = "AMBIGUOUS"
                    Pid    = 0
                    Reason = "状态记录 PID=$recordPid 与目标 $Engine 可执行文件或参数不匹配，已中止操作"
                }
            }
        }
    }

    if ($listeningPids.Count -gt 1) {
        return @{
            Status = "AMBIGUOUS"
            Pid    = 0
            Reason = "端口 $port 存在多个监听进程 ($($listeningPids -join ', '))，无法唯一确认 $Engine 归属"
        }
    }

    if ($listeningPids.Count -eq 1) {
        $lpid = [int]$listeningPids[0]
        $trustedRecordForListener = ($recordAliveAndMatched -and $recordPid -eq $lpid)
        if (-not (Test-ProcessMatchesEngine -Config $Config -Engine $Engine -ProcessId $lpid -AllowRelativeWithTrustedRecord:$trustedRecordForListener)) {
            return @{
                Status = "AMBIGUOUS"
                Pid    = 0
                Reason = "端口 $port 正被非本配置 $Engine 进程（或无法确认路径的实例）占用 (PID=$lpid)，拒绝操作"
            }
        }
        if ($recordAliveAndMatched -and $recordPid -ne $lpid) {
            return @{
                Status = "AMBIGUOUS"
                Pid    = 0
                Reason = "$Engine 状态记录 PID=$recordPid 与监听端口 $port 的 PID=$lpid 冲突，拒绝操作"
            }
        }
        return @{ Status = "OWNED"; Pid = $lpid; Reason = "verified_by_port_and_path" }
    }

    if ($recordAliveAndMatched) {
        return @{ Status = "OWNED"; Pid = $recordPid; Reason = "verified_by_runtime_record_starting" }
    }

    return @{ Status = "NONE"; Pid = 0; Reason = "not_running" }
}

# ==================== 精确状态与健康检查（R2-02 & R2-03） ====================

function Test-NonNegativeInteger {
    param($Value)
    if ($null -eq $Value) { return $false }
    if ($Value -is [bool]) { return $false }
    if ($Value -is [int] -or $Value -is [long] -or $Value -is [uint32] -or $Value -is [uint64]) {
        return ($Value -ge 0)
    }
    return $false
}

function Resolve-TelaHealthState {
    <#
    .SYNOPSIS
        按 Tela v0.5.21 真实 /health JSON 结构（ready, jobs_queued, jobs_in_progress）严格判定状态。
    #>
    param($Health)

    if ($null -eq $Health -or $Health -is [string] -or $Health -is [ValueType]) {
        return @{ State = "ERROR"; Queued = -1; InProgress = -1; Reason = "invalid_json_object" }
    }

    $props = $Health.PSObject.Properties.Name
    if (($props -notcontains "ready") -or ($props -notcontains "jobs_queued") -or ($props -notcontains "jobs_in_progress")) {
        return @{ State = "ERROR"; Queued = -1; InProgress = -1; Reason = "missing_required_fields" }
    }

    if (-not ($Health.ready -is [bool])) {
        return @{ State = "ERROR"; Queued = -1; InProgress = -1; Reason = "ready_not_bool" }
    }
    if (-not (Test-NonNegativeInteger $Health.jobs_queued) -or -not (Test-NonNegativeInteger $Health.jobs_in_progress)) {
        return @{ State = "ERROR"; Queued = -1; InProgress = -1; Reason = "job_counts_not_non_negative_int" }
    }

    $queued = [int]$Health.jobs_queued
    $inProgress = [int]$Health.jobs_in_progress

    if ($queued -gt 0 -or $inProgress -gt 0) {
        return @{ State = "BUSY"; Queued = $queued; InProgress = $inProgress; Reason = "active_jobs" }
    }
    if ($Health.ready -eq $true) {
        return @{ State = "READY"; Queued = 0; InProgress = 0; Reason = "ok" }
    }
    return @{ State = "STARTING"; Queued = 0; InProgress = 0; Reason = "not_ready_yet" }
}

function Get-ComfyEndpointStatus {
    <#
    .SYNOPSIS
        查询 ComfyUI 就绪状态与队列任务数，区分 STOPPED / STARTING / READY / BUSY / ERROR。
        仅当进程不存在且端口未监听时返回 STOPPED；超时、500 或归属冲突一律返回 ERROR。
    #>
    param(
        [Parameter(Mandatory = $true)][hashtable]$Config
    )

    $procInfo = Resolve-OwnedEngineProcess -Config $Config -Engine "comfyui"
    if ($procInfo.Status -eq "AMBIGUOUS") {
        return @{ State = "ERROR"; Running = -1; Pending = -1; Reason = $procInfo.Reason }
    }
    if ($procInfo.Status -eq "NONE") {
        return @{ State = "STOPPED"; Running = 0; Pending = 0; Reason = "process_and_port_inactive" }
    }

    try {
        $null = Invoke-RestMethod -Uri "$($Config.ComfyUrl)/system_stats" -Method Get -TimeoutSec 2 -ErrorAction Stop
    } catch {
        if ($procInfo.Reason -eq "verified_by_runtime_record_starting") {
            return @{ State = "STARTING"; Running = 0; Pending = 0; Reason = "process_starting" }
        }
        return @{ State = "ERROR"; Running = -1; Pending = -1; Reason = "system_stats_failed: $($_.Exception.Message)" }
    }

    try {
        $queue = Invoke-RestMethod -Uri "$($Config.ComfyUrl)/queue" -Method Get -TimeoutSec 3 -ErrorAction Stop
        if ($null -eq $queue -or ($queue.PSObject.Properties.Name -notcontains "queue_running") -or ($queue.PSObject.Properties.Name -notcontains "queue_pending")) {
            return @{ State = "ERROR"; Running = -1; Pending = -1; Reason = "queue_schema_invalid" }
        }
        $running = @($queue.queue_running).Count
        $pending = @($queue.queue_pending).Count
        if ($running -gt 0 -or $pending -gt 0) {
            return @{ State = "BUSY"; Running = $running; Pending = $pending; Reason = "queue_non_empty" }
        }
        return @{ State = "READY"; Running = 0; Pending = 0; Reason = "ok" }
    } catch {
        return @{ State = "ERROR"; Running = -1; Pending = -1; Reason = "queue_failed: $($_.Exception.Message)" }
    }
}

function Get-TelaEndpointStatus {
    <#
    .SYNOPSIS
        查询 Tela 就绪状态，严格按进程归属与 JSON 字段区分 STOPPED / STARTING / READY / BUSY / ERROR。
    #>
    param(
        [Parameter(Mandatory = $true)][hashtable]$Config
    )

    $procInfo = Resolve-OwnedEngineProcess -Config $Config -Engine "tela"
    if ($procInfo.Status -eq "AMBIGUOUS") {
        return @{ State = "ERROR"; Queued = -1; InProgress = -1; Reason = $procInfo.Reason }
    }
    if ($procInfo.Status -eq "NONE") {
        return @{ State = "STOPPED"; Queued = 0; InProgress = 0; Reason = "process_and_port_inactive" }
    }

    try {
        $health = Invoke-RestMethod -Uri "$($Config.TelaUrl)/health" -Method Get -TimeoutSec 3 -ErrorAction Stop
    } catch {
        if ($procInfo.Reason -eq "verified_by_runtime_record_starting") {
            return @{ State = "STARTING"; Queued = 0; InProgress = 0; Reason = "process_starting" }
        }
        return @{ State = "ERROR"; Queued = -1; InProgress = -1; Reason = "health_failed: $($_.Exception.Message)" }
    }

    return (Resolve-TelaHealthState -Health $health)
}

function Test-ComfyCoexistenceReady {
    <#
    .SYNOPSIS
        验证共存模式下当前运行中的 ComfyUI 进程已加载 TelaVideoRender、TelaFreeVRAM 薄节点，
        且通过 GET /tela_vram_handoff/state 证实独立 Hook 已成功包装执行器（R3-05）。
    #>
    param(
        [Parameter(Mandatory = $true)][hashtable]$Config
    )

    try {
        $objRender = Invoke-RestMethod -Uri "$($Config.ComfyUrl)/object_info/TelaVideoRender" -Method Get -TimeoutSec 5 -ErrorAction Stop
        $objFree = Invoke-RestMethod -Uri "$($Config.ComfyUrl)/object_info/TelaFreeVRAM" -Method Get -TimeoutSec 5 -ErrorAction Stop
        if (-not $objRender.TelaVideoRender -or -not $objFree.TelaFreeVRAM) {
            return @{ Ok = $false; Reason = "/object_info 缺少 TelaVideoRender 或 TelaFreeVRAM 节点定义" }
        }
    } catch {
        return @{ Ok = $false; Reason = "校验 Tela 薄节点失败: $($_.Exception.Message)" }
    }

    try {
        $hookState = Invoke-RestMethod -Uri "$($Config.ComfyUrl)/tela_vram_handoff/state" -Method Get -TimeoutSec 5 -ErrorAction Stop
        if ($null -eq $hookState -or ($hookState.installed -ne $true) -or (-not $hookState.target)) {
            return @{ Ok = $false; Reason = "/tela_vram_handoff/state 未确认 Hook 已包装执行器" }
        }
        return @{ Ok = $true; Reason = "ok (target=$($hookState.target), version=$($hookState.version))" }
    } catch {
        return @{ Ok = $false; Reason = "当前运行中的 ComfyUI 进程未加载新版 tela_vram_handoff Hook (/tela_vram_handoff/state 不可用): $($_.Exception.Message)" }
    }
}
