#Requires -Version 5.1
[CmdletBinding()]
param(
    [switch]$InstallTask,
    [switch]$UninstallTask,
    [switch]$Once,
    [switch]$Loop,
    [int]$DockerWaitSeconds = 300,
    [int]$HealthWaitSeconds = 180,
    [int]$RestartCooldownMinutes = 20,
    [int]$ProgressStaleChecksRequired = 2,
    [int]$LoopIntervalSeconds = 300,
    [int]$RepeatMinutes = 5
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = "Stop"

$Script:Root = Split-Path -Parent $PSScriptRoot
$Script:LogDir = Join-Path $Script:Root "logs"
$Script:LogPath = Join-Path $Script:LogDir "self_heal.log"
$Script:StatePath = Join-Path $Script:LogDir "self_heal_state.json"
$Script:LastPath = Join-Path $Script:LogDir "self_heal_last.json"
$Script:TaskName = "SelfHeal"
$Script:TaskPath = "\Musicstream\"
$Script:ProgressStaleChecksRequired = [Math]::Max(2, $ProgressStaleChecksRequired)

$Script:Services = @(
    @{ Name = "postgres"; Container = "musicstream-postgres" },
    @{ Name = "daemon";   Container = "musicstream-daemon"   }
)

function Initialize-LogDir {
    if (-not (Test-Path -LiteralPath $Script:LogDir)) {
        New-Item -ItemType Directory -Path $Script:LogDir -Force | Out-Null
    }
}

function Write-Log {
    param(
        [Parameter(Mandatory = $true)][string]$Level,
        [Parameter(Mandatory = $true)][string]$Message
    )

    Initialize-LogDir
    $line = "{0} [{1}] {2}" -f (Get-Date).ToString("yyyy-MM-dd HH:mm:ss"), $Level.ToUpperInvariant(), $Message
    Add-Content -LiteralPath $Script:LogPath -Value $line
    Write-Host $line
}

function Invoke-External {
    param(
        [Parameter(Mandatory = $true)][string]$File,
        [string[]]$Arguments = @(),
        [switch]$NoThrow
    )

    $oldErrorActionPreference = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $output = & $File @Arguments 2>&1
        $exitCode = $LASTEXITCODE
        if ($null -eq $exitCode) {
            $exitCode = 0
        }
    } finally {
        $ErrorActionPreference = $oldErrorActionPreference
    }

    $text = ($output | ForEach-Object { $_.ToString() }) -join "`n"
    if ($exitCode -ne 0 -and -not $NoThrow) {
        throw ("{0} {1} failed with exit {2}: {3}" -f $File, ($Arguments -join " "), $exitCode, $text)
    }

    [pscustomobject]@{
        ExitCode = $exitCode
        Output = $text
    }
}

function Invoke-Docker {
    param(
        [Parameter(Mandatory = $true)][string[]]$Arguments,
        [switch]$NoThrow
    )

    if ($NoThrow) {
        return Invoke-External -File "docker" -Arguments $Arguments -NoThrow
    }
    return Invoke-External -File "docker" -Arguments $Arguments
}

function Invoke-Compose {
    param(
        [Parameter(Mandatory = $true)][string[]]$Arguments,
        [switch]$NoThrow
    )

    Push-Location $Script:Root
    try {
        $composeArgs = @("compose") + $Arguments
        if ($NoThrow) {
            return Invoke-Docker -Arguments $composeArgs -NoThrow
        }
        return Invoke-Docker -Arguments $composeArgs
    } finally {
        Pop-Location
    }
}

function Wait-DockerReady {
    param([int]$TimeoutSeconds)

    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    $startedDockerDesktop = $false

    while ((Get-Date) -lt $deadline) {
        $result = Invoke-Docker -Arguments @("info") -NoThrow
        if ($result.ExitCode -eq 0) {
            Write-Log "info" "Docker engine is ready."
            return
        }

        if (-not $startedDockerDesktop) {
            $dockerDesktop = Join-Path $env:ProgramFiles "Docker\Docker\Docker Desktop.exe"
            if (Test-Path -LiteralPath $dockerDesktop) {
                Write-Log "info" "Docker engine is not ready; starting Docker Desktop."
                Start-Process -FilePath $dockerDesktop -WindowStyle Hidden
                $startedDockerDesktop = $true
            } else {
                Write-Log "warn" "Docker engine is not ready and Docker Desktop executable was not found."
                $startedDockerDesktop = $true
            }
        }

        Start-Sleep -Seconds 5
    }

    throw "Docker engine did not become ready within $TimeoutSeconds seconds."
}

function Start-ComposeStack {
    Write-Log "info" "Starting musicstream Compose project."
    $result = Invoke-Compose -Arguments @("up", "-d") -NoThrow
    if ($result.ExitCode -eq 0) {
        return
    }
    throw ("docker compose up failed: {0}" -f $result.Output)
}

function Get-ContainerState {
    param([Parameter(Mandatory = $true)][string]$Container)

    $format = "{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}"
    $result = Invoke-Docker -Arguments @("inspect", "--format", $format, $Container) -NoThrow
    if ($result.ExitCode -ne 0 -or [string]::IsNullOrWhiteSpace($result.Output)) {
        return [pscustomobject]@{ Status = "missing"; Health = "missing" }
    }

    $parts = $result.Output.Trim() -split "\|", 2
    $health = "none"
    if ($parts.Count -gt 1) {
        $health = $parts[1]
    }

    [pscustomobject]@{
        Status = $parts[0]
        Health = $health
    }
}

function Read-State {
    if (-not (Test-Path -LiteralPath $Script:StatePath)) {
        return @{}
    }

    try {
        $json = Get-Content -LiteralPath $Script:StatePath -Raw
        if ([string]::IsNullOrWhiteSpace($json)) {
            return @{}
        }
        $parsed = ConvertFrom-Json -InputObject $json
        $state = @{}
        if ($null -eq $parsed) {
            return $state
        }
        foreach ($property in $parsed.PSObject.Properties) {
            $state[$property.Name] = [string]$property.Value
        }
        return $state
    } catch {
        return @{}
    }
}

function Write-State {
    param([hashtable]$State)

    Initialize-LogDir
    $State | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $Script:StatePath -Encoding UTF8
}

function Test-CooldownReady {
    param(
        [Parameter(Mandatory = $true)][string]$Key,
        [int]$Minutes
    )

    $state = Read-State
    if (-not $state.ContainsKey($Key)) {
        return $true
    }

    try {
        $last = [datetime]::Parse($state[$Key])
        return ((Get-Date) - $last).TotalMinutes -ge $Minutes
    } catch {
        return $true
    }
}

function Mark-Action {
    param([Parameter(Mandatory = $true)][string]$Key)

    $state = Read-State
    $state[$Key] = (Get-Date).ToString("o")
    Write-State -State $state
}

function Restart-ContainerWithCooldown {
    param(
        [Parameter(Mandatory = $true)][string]$Container,
        [Parameter(Mandatory = $true)][string]$Reason
    )

    $key = "restart:${Container}:${Reason}"
    if (-not (Test-CooldownReady -Key $key -Minutes $RestartCooldownMinutes)) {
        Write-Log "warn" "Skipping restart of $Container for $Reason; cooldown is active."
        return
    }

    Write-Log "warn" "Restarting $Container because $Reason."
    $result = Invoke-Docker -Arguments @("restart", $Container) -NoThrow
    if ($result.ExitCode -eq 0) {
        Mark-Action -Key $key
        return
    }

    Write-Log "error" ("docker restart {0} failed: {1}" -f $Container, $result.Output)
}


function Repair-Containers {
    foreach ($service in $Script:Services) {
        $name = [string]$service.Name
        $container = [string]$service.Container
        $state = Get-ContainerState -Container $container

        if ($state.Status -in @("missing", "created", "exited", "dead")) {
            Write-Log "warn" "Container $container is $($state.Status); running docker compose up -d $name."
            $result = Invoke-Compose -Arguments @("up", "-d", $name) -NoThrow
            if ($result.ExitCode -ne 0) {
                Write-Log "error" ("docker compose up -d {0} failed: {1}" -f $name, $result.Output)
            }
            continue
        }

        if ($state.Health -eq "unhealthy") {
            Restart-ContainerWithCooldown -Container $container -Reason "unhealthy"
        }
    }
}

function Test-HttpOk {
    param([Parameter(Mandatory = $true)][string]$Uri)

    try {
        Invoke-WebRequest -Uri $Uri -TimeoutSec 10 -UseBasicParsing | Out-Null
        return $true
    } catch {
        return $false
    }
}

function Get-JsonPropertyValue {
    param(
        $Object,
        [Parameter(Mandatory = $true)][string]$Name
    )

    if ($null -eq $Object) {
        return $null
    }
    $property = $Object.PSObject.Properties[$Name]
    if ($null -eq $property) {
        return $null
    }
    return $property.Value
}

function Convert-ToNullableBool {
    param($Value)

    if ($null -eq $Value) {
        return $null
    }
    return [bool]$Value
}

function Get-DeepHealthSnapshot {
    $uri = "http://127.0.0.1:9079/health/deep"
    $statusCode = 0
    $content = ""
    $inspection = Invoke-Docker -Arguments @(
        "inspect",
        "--format",
        "{{range .Config.Env}}{{println .}}{{end}}",
        "musicstream-daemon"
    ) -NoThrow
    if ($inspection.ExitCode -ne 0) {
        Write-Log "warn" "Could not read daemon auth configuration for deep health."
        return [pscustomobject]@{
            reachable = $true
            status_code = 0
            status = "auth_unavailable"
            db = $null
            scheduler_running = $null
            last_run_started_at = $null
            last_run_age_seconds = $null
            last_run_fresh = $null
            download_liveness = $null
            error = "daemon auth configuration unavailable"
        }
    }

    $token = $null
    foreach ($line in ($inspection.Output -split "`r?`n")) {
        if ($line.StartsWith("DAEMON_API_TOKEN=")) {
            $token = $line.Substring("DAEMON_API_TOKEN=".Length)
            break
        }
    }
    if ([string]::IsNullOrWhiteSpace($token)) {
        Write-Log "warn" "DAEMON_API_TOKEN is unavailable; deep health was not queried."
        return [pscustomobject]@{
            reachable = $true
            status_code = 0
            status = "auth_unavailable"
            db = $null
            scheduler_running = $null
            last_run_started_at = $null
            last_run_age_seconds = $null
            last_run_fresh = $null
            download_liveness = $null
            error = "daemon auth token unavailable"
        }
    }

    try {
        $response = Invoke-WebRequest -Uri $uri -Headers @{
            Authorization = "Bearer $token"
        } -TimeoutSec 10 -UseBasicParsing
        $statusCode = [int]$response.StatusCode
        $content = [string]$response.Content
    } catch {
        $response = $_.Exception.Response
        if (-not [string]::IsNullOrWhiteSpace($_.ErrorDetails.Message)) {
            $content = [string]$_.ErrorDetails.Message
        }
        if ($null -eq $response) {
            Write-Log "warn" ("Deep health request failed: {0}" -f $_.Exception.Message)
            return [pscustomobject]@{
                reachable = $false
                status_code = 0
                status = "unreachable"
                db = $null
                scheduler_running = $null
                last_run_started_at = $null
                last_run_age_seconds = $null
                last_run_fresh = $null
                download_liveness = $null
                error = $_.Exception.Message
            }
        }

        try {
            $statusCode = [int]$response.StatusCode
            $stream = $response.GetResponseStream()
            if ([string]::IsNullOrWhiteSpace($content) -and $null -ne $stream) {
                $reader = New-Object System.IO.StreamReader($stream)
                try {
                    $content = $reader.ReadToEnd()
                } finally {
                    $reader.Dispose()
                }
            }
        } catch {
            Write-Log "warn" ("Could not read deep health error body: {0}" -f $_.Exception.Message)
        }
    }

    $payload = $null
    if (-not [string]::IsNullOrWhiteSpace($content)) {
        try {
            $payload = ConvertFrom-Json -InputObject $content
        } catch {
            Write-Log "warn" ("Deep health returned non-JSON response: {0}" -f ($content -replace "\s+", " ").Trim())
        }
    }

    if ($null -eq $payload) {
        return [pscustomobject]@{
            reachable = $true
            status_code = $statusCode
            status = "unknown"
            db = $null
            scheduler_running = $null
            last_run_started_at = $null
            last_run_age_seconds = $null
            last_run_fresh = $null
            download_liveness = $null
            error = "unparseable deep health response"
        }
    }

    $ageValue = Get-JsonPropertyValue -Object $payload -Name "last_run_age_seconds"
    $age = $null
    if ($null -ne $ageValue) {
        $age = [int64]$ageValue
    }

    [pscustomobject]@{
        reachable = $true
        status_code = $statusCode
        status = [string](Get-JsonPropertyValue -Object $payload -Name "status")
        db = Convert-ToNullableBool (Get-JsonPropertyValue -Object $payload -Name "db")
        scheduler_running = Convert-ToNullableBool (Get-JsonPropertyValue -Object $payload -Name "scheduler_running")
        last_run_started_at = Get-JsonPropertyValue -Object $payload -Name "last_run_started_at"
        last_run_age_seconds = $age
        last_run_fresh = Convert-ToNullableBool (Get-JsonPropertyValue -Object $payload -Name "last_run_fresh")
        download_liveness = Get-JsonPropertyValue -Object $payload -Name "download_liveness"
        error = ""
    }
}

function Wait-ServiceHealth {
    param([int]$TimeoutSeconds)

    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        $bad = @()
        foreach ($service in $Script:Services) {
            $state = Get-ContainerState -Container ([string]$service.Container)
            if ($state.Status -ne "running") {
                $bad += ("{0}:{1}" -f $service.Container, $state.Status)
                continue
            }
            if ($state.Health -eq "unhealthy") {
                $bad += ("{0}:unhealthy" -f $service.Container)
            }
        }

        if ($bad.Count -eq 0 -and
            (Test-HttpOk -Uri "http://127.0.0.1:9079/health")) {
            Write-Log "info" "Musicstream health checks are passing."
            return $true
        }

        Start-Sleep -Seconds 5
    }

    Write-Log "warn" "Timed out waiting for full health; leaving watchdog state for the next scheduled pass."
    return $false
}

function Get-ProgressSnapshot {
    $sql = @"
WITH counts AS (
    SELECT
        COUNT(*) AS total,
        COUNT(*) FILTER (WHERE status = 'downloaded') AS downloaded,
        COUNT(*) FILTER (WHERE status = 'pending') AS pending,
        COUNT(*) FILTER (WHERE status = 'downloading') AS downloading,
        COUNT(*) FILTER (
            WHERE status = 'downloading'
              AND COALESCE(heartbeat_at, updated_at) < now() - interval '30 minutes'
              AND file_path IS NULL
        ) AS stale_downloading
    FROM tracks
),
attempts AS (
    SELECT
        COUNT(*) FILTER (WHERE success AND attempted_at >= now() - interval '1 hour') AS success_1h,
        COUNT(*) FILTER (WHERE success AND attempted_at >= now() - interval '24 hours') AS success_24h,
        MAX(attempted_at) FILTER (WHERE success) AS last_success_at,
        MAX(attempted_at) AS last_attempt_at
    FROM download_attempts
)
SELECT
    total,
    downloaded,
    pending,
    downloading,
    stale_downloading,
    success_1h,
    success_24h,
    COALESCE(last_success_at::text, ''),
    COALESCE(last_attempt_at::text, '')
FROM counts, attempts;
"@

    $result = Invoke-Docker -Arguments @(
        "exec", "musicstream-postgres",
        "psql", "-U", "musicstream", "-d", "musicstream",
        "-X", "-A", "-t", "-F", "|", "-c", $sql
    ) -NoThrow

    if ($result.ExitCode -ne 0 -or [string]::IsNullOrWhiteSpace($result.Output)) {
        Write-Log "warn" ("Could not read progress snapshot: {0}" -f $result.Output)
        return $null
    }

    $parts = $result.Output.Trim() -split "\|"
    if ($parts.Count -lt 9) {
        Write-Log "warn" ("Unexpected progress snapshot format: {0}" -f $result.Output)
        return $null
    }

    [pscustomobject]@{
        total = [int]$parts[0]
        downloaded = [int]$parts[1]
        pending = [int]$parts[2]
        downloading = [int]$parts[3]
        stale_downloading = [int]$parts[4]
        success_1h = [int]$parts[5]
        success_24h = [int]$parts[6]
        last_success_at = $parts[7]
        last_attempt_at = $parts[8]
    }
}

function Repair-StaleDownloads {
    param(
        [Parameter(Mandatory = $true)]$Snapshot,
        $DeepHealth
    )

    Write-Log "info" ("Progress: total={0} downloaded={1} pending={2} downloading={3} stale_downloading={4} success_1h={5} success_24h={6}" -f `
        $Snapshot.total, $Snapshot.downloaded, $Snapshot.pending, $Snapshot.downloading, $Snapshot.stale_downloading, $Snapshot.success_1h, $Snapshot.success_24h)

    $liveness = Get-JsonPropertyValue -Object $DeepHealth -Name "download_liveness"
    $disabled = Convert-ToNullableBool (Get-JsonPropertyValue -Object $liveness -Name "downloads_disabled")
    $eligiblePending = Get-JsonPropertyValue -Object $liveness -Name "eligible_pending"
    $pastStartupGrace = Convert-ToNullableBool (Get-JsonPropertyValue -Object $liveness -Name "past_startup_grace")
    $progressFresh = Convert-ToNullableBool (Get-JsonPropertyValue -Object $liveness -Name "progress_fresh")
    $eligible = $null -ne $liveness -and $disabled -eq $false -and
        $null -ne $eligiblePending -and [int]$eligiblePending -gt 0 -and $pastStartupGrace -eq $true

    $state = Read-State
    if (-not $eligible -or $progressFresh -ne $false) {
        if ($state.ContainsKey("download_progress_stale_checks")) {
            $state.Remove("download_progress_stale_checks")
            Write-State -State $state
        }
        return
    }

    $checks = 0
    if ($state.ContainsKey("download_progress_stale_checks")) {
        [void][int]::TryParse($state["download_progress_stale_checks"], [ref]$checks)
    }
    $checks += 1
    $state["download_progress_stale_checks"] = [string]$checks
    Write-State -State $state
    if ($checks -lt $Script:ProgressStaleChecksRequired) {
        Write-Log "warn" ("Download progress is stale ({0}/{1} consecutive checks); waiting before daemon recovery." -f `
            $checks, $Script:ProgressStaleChecksRequired)
        return
    }

    Write-Log "warn" "Eligible download queue has sustained stale progress; restarting only musicstream-daemon."
    Restart-ContainerWithCooldown -Container "musicstream-daemon" -Reason "stalled-download-progress"
    $state = Read-State
    $state["download_progress_stale_checks"] = "0"
    Write-State -State $state
}

function Repair-DaemonDeepHealth {
    param($DeepHealth)

    if ($null -eq $DeepHealth) {
        return
    }

    if (-not $DeepHealth.reachable) {
        Write-Log "warn" "Deep health is temporarily unreachable; deferring automatic restart."
        return
    }

    $reasons = @()
    if ($DeepHealth.scheduler_running -eq $false) {
        $reasons += "scheduler-not-running"
    }

    if ($reasons.Count -eq 0) {
        if ($DeepHealth.status -eq "ok") {
            Write-Log "info" "Deep health: scheduler running and latest daemon run is fresh."
        } else {
            Write-Log "warn" ("Deep health degraded without restart signal: status={0} db={1} last_run_fresh={2}" -f `
                $DeepHealth.status, $DeepHealth.db, $DeepHealth.last_run_fresh)
        }
        return
    }

    Write-Log "warn" ("Deep health degraded: status={0} scheduler_running={1}; repair={2}" -f `
        $DeepHealth.status, $DeepHealth.scheduler_running, ($reasons -join "+"))
    Restart-ContainerWithCooldown -Container "musicstream-daemon" -Reason ($reasons -join "+")
}

function Write-LastSummary {
    param(
        [string]$Status,
        $Snapshot,
        $DeepHealth,
        [string]$ErrorMessage = ""
    )

    Initialize-LogDir
    [pscustomobject]@{
        checked_at = (Get-Date).ToString("o")
        status = $Status
        snapshot = $Snapshot
        deep_health = $DeepHealth
        error = $ErrorMessage
    } | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $Script:LastPath -Encoding UTF8
}

function Invoke-SelfHeal {
    $snapshot = $null
    $deepHealth = $null

    try {
        Write-Log "info" "Self-heal pass started."
        Wait-DockerReady -TimeoutSeconds $DockerWaitSeconds
        Start-ComposeStack
        Repair-Containers
        $healthy = Wait-ServiceHealth -TimeoutSeconds $HealthWaitSeconds
        $deepHealth = Get-DeepHealthSnapshot
        Repair-DaemonDeepHealth -DeepHealth $deepHealth
        $snapshot = Get-ProgressSnapshot
        if ($null -ne $snapshot) {
            Repair-StaleDownloads -Snapshot $snapshot -DeepHealth $deepHealth
        }
        $status = "degraded"
        if ($healthy -and $null -ne $deepHealth -and $deepHealth.status -eq "ok") {
            $status = "ok"
        }
        Write-LastSummary -Status $status -Snapshot $snapshot -DeepHealth $deepHealth
        Write-Log "info" "Self-heal pass completed."
        return 0
    } catch {
        $message = $_.Exception.Message
        Write-Log "error" $message
        Write-LastSummary -Status "error" -Snapshot $snapshot -DeepHealth $deepHealth -ErrorMessage $message
        return 1
    }
}

function Invoke-SelfHealLoop {
    $mutex = New-Object System.Threading.Mutex($false, "MusicstreamSelfHealLoop")
    $ownsMutex = $false

    try {
        $ownsMutex = $mutex.WaitOne(0)
        if (-not $ownsMutex) {
            Write-Log "warn" "Self-heal loop is already running; exiting duplicate launcher."
            return 0
        }

        Write-Log "info" "Self-heal loop started with ${LoopIntervalSeconds}s interval."
        while ($true) {
            [void](Invoke-SelfHeal)
            Start-Sleep -Seconds $LoopIntervalSeconds
        }
    } finally {
        if ($ownsMutex) {
            $mutex.ReleaseMutex()
        }
        $mutex.Dispose()
    }
}

function Get-PowerShellExecutable {
    $pwsh = Get-Command "pwsh.exe" -ErrorAction SilentlyContinue
    if ($null -ne $pwsh) {
        return $pwsh.Source
    }
    $powershell = Get-Command "powershell.exe" -ErrorAction Stop
    return $powershell.Source
}

function Install-StartupFallback {
    $startup = [Environment]::GetFolderPath("Startup")
    if ([string]::IsNullOrWhiteSpace($startup)) {
        throw "Could not resolve the current user's Startup folder."
    }

    $startupWrapper = Join-Path $Script:Root "scripts\Musicstream_Startup.bat"
    $loopWrapper = Join-Path $Script:Root "scripts\Musicstream_SelfHeal_Loop.cmd"

    Copy-Item -LiteralPath $startupWrapper -Destination (Join-Path $startup "Musicstream_Startup.bat") -Force
    Copy-Item -LiteralPath $loopWrapper -Destination (Join-Path $startup "Musicstream_SelfHeal_Loop.cmd") -Force
    Write-Log "info" "Installed Startup-folder self-heal wrappers in $startup."
}

function Register-SelfHealTask {
    $scriptPath = $PSCommandPath
    if ([string]::IsNullOrWhiteSpace($scriptPath)) {
        throw "Cannot register scheduled task because PSCommandPath is empty."
    }

    $psExe = Get-PowerShellExecutable
    $actionArgs = "-NoProfile -ExecutionPolicy Bypass -File `"$scriptPath`" -Once"
    $action = New-ScheduledTaskAction -Execute $psExe -Argument $actionArgs -WorkingDirectory $Script:Root
    $repeatTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes $RepeatMinutes) -RepetitionDuration (New-TimeSpan -Days 3650)
    $logonTrigger = New-ScheduledTaskTrigger -AtLogOn
    $startupTrigger = New-ScheduledTaskTrigger -AtStartup
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
    $description = "Starts and repairs the Musicstream Docker Compose stack."

    try {
        Register-ScheduledTask -TaskName $Script:TaskName -TaskPath $Script:TaskPath -Action $action -Trigger @($startupTrigger, $logonTrigger, $repeatTrigger) -Settings $settings -Description $description -Force | Out-Null
        Write-Log "info" "Registered scheduled task $($Script:TaskPath)$($Script:TaskName) with startup, logon, and $RepeatMinutes-minute triggers."
        return
    } catch {
        Write-Log "warn" ("Startup trigger registration failed; retrying with logon and repeating triggers only: {0}" -f $_.Exception.Message)
    }

    try {
        Register-ScheduledTask -TaskName $Script:TaskName -TaskPath $Script:TaskPath -Action $action -Trigger @($logonTrigger, $repeatTrigger) -Settings $settings -Description $description -Force | Out-Null
        Write-Log "info" "Registered scheduled task $($Script:TaskPath)$($Script:TaskName) with logon and $RepeatMinutes-minute triggers."
        return
    } catch {
        Write-Log "warn" ("Scheduled task registration is unavailable; installing Startup-folder fallback: {0}" -f $_.Exception.Message)
    }

    Install-StartupFallback
}

function Unregister-SelfHealTask {
    Unregister-ScheduledTask -TaskName $Script:TaskName -TaskPath $Script:TaskPath -Confirm:$false -ErrorAction Stop
    Write-Log "info" "Unregistered scheduled task $($Script:TaskPath)$($Script:TaskName)."
}

if ($UninstallTask) {
    Unregister-SelfHealTask
    exit 0
}

if ($InstallTask) {
    Register-SelfHealTask
    exit (Invoke-SelfHeal)
}

if ($Loop) {
    exit (Invoke-SelfHealLoop)
}

exit (Invoke-SelfHeal)
