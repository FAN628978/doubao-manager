$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath (Split-Path $PSScriptRoot -Parent)
$port = if ($env:DOUBAO_PORT) { [int]$env:DOUBAO_PORT } else { 8765 }
$bindAddress = if ($env:DOUBAO_HOST) { $env:DOUBAO_HOST } else { '127.0.0.1' }
if ([Uri]::CheckHostName($bindAddress) -eq [UriHostNameType]::Unknown) { throw 'Invalid DOUBAO_HOST' }
if ($port -lt 1 -or $port -gt 65535) { throw 'Invalid DOUBAO_PORT' }
$browseHost = switch ($bindAddress) { '0.0.0.0' {'127.0.0.1'} '::' {'::1'} default {$bindAddress} }
$managerUrl = [UriBuilder]::new('http',$browseHost,$port).Uri.AbsoluteUri.TrimEnd('/')
$healthUrl = "$managerUrl/api/health"
$boundAddresses = [Net.Dns]::GetHostAddresses($bindAddress) | ForEach-Object { "LocalAddress = '$($_.IPAddressToString)'" }
$boundAddressValues = [Net.Dns]::GetHostAddresses($bindAddress) | ForEach-Object { $_.IPAddressToString }
$boundFilter = ($boundAddresses -join ' OR ')
$python = Join-Path (Get-Location) '.venv\Scripts\python.exe'
$listenerQuery = @{
    Namespace = 'root/StandardCimv2'
    ClassName = 'MSFT_NetTCPConnection'
    Filter = "LocalPort = $port AND State = 2 AND ($boundFilter)"
}

function Get-ServiceHealth {
    try {
        return Invoke-RestMethod $healthUrl -TimeoutSec 2 -MaximumRedirection 0 -ErrorAction Stop
    } catch {
        return $null
    }
}

function Test-ManagedServiceHealth($health) {
    return $null -ne $health -and $health.ok -eq $true -and $health.service -eq 'doubao-account-desk'
}

function Get-ListeningOwners {
    try {
        return @(Get-CimInstance @listenerQuery -ErrorAction Stop | Select-Object -ExpandProperty OwningProcess -Unique)
    } catch {
        if ($_.Exception -isnot [Microsoft.Management.Infrastructure.CimException]) { throw }
        Write-Warning 'Unable to read WMI port information. Falling back to netstat.'
    }

    $owners = @()
    foreach ($line in @(netstat.exe -ano -p tcp 2>$null)) {
        if ($line -match '^\s*TCP\s+(\S+):(\d+)\s+\S+\s+(\S+)\s+(\d+)\s*$') {
            $localAddress = $matches[1].TrimStart('[').TrimEnd(']')
            $localPort = [int]$matches[2]
            $state = $matches[3]
            $ownerId = [int]$matches[4]
            $addressMatches = $localAddress -in $boundAddressValues -or
                ($bindAddress -eq '0.0.0.0' -and $localAddress -eq '0.0.0.0') -or
                ($bindAddress -eq '::' -and $localAddress -eq '::')
            if ($localPort -eq $port -and $addressMatches -and $state -eq 'LISTENING') {
                $owners += $ownerId
            }
        }
    }
    return @($owners | Sort-Object -Unique)
}

function Get-StartupLogTail($path) {
    if (!(Test-Path -LiteralPath $path)) { return '' }
    try { return ((Get-Content -LiteralPath $path -Tail 20 -ErrorAction Stop) -join [Environment]::NewLine) } catch { return '' }
}

function Stop-PreviousService($ownerId) {
    $service = Get-Process -Id $ownerId -ErrorAction SilentlyContinue
    if (!$service) { return }
    try {
        $process = Get-CimInstance Win32_Process -Filter "ProcessId = $ownerId" -ErrorAction Stop
    } catch {
        if ($_.Exception -isnot [Microsoft.Management.Infrastructure.CimException]) { throw }
        $health = Get-ServiceHealth
        if (!(Test-ManagedServiceHealth $health)) {
            throw "Unable to verify the owner of port $port because WMI access is unavailable."
        }
        Write-Host "Stopping previous Doubao Account Desk (PID $ownerId)..."
        if (!$service.HasExited) { $service.Kill() }
        if (!$service.WaitForExit(10000)) { throw "Previous service PID $ownerId did not exit." }
        return
    }
    if (!$process -or $service.HasExited) { return }
    try {
        $parent = Get-CimInstance Win32_Process -Filter "ProcessId = $($process.ParentProcessId)" -ErrorAction Stop
    } catch {
        if ($_.Exception -isnot [Microsoft.Management.Infrastructure.CimException]) { throw }
        $health = Get-ServiceHealth
        if (!(Test-ManagedServiceHealth $health)) {
            throw "Unable to verify the owner of port $port because WMI access is unavailable."
        }
        Write-Host "Stopping previous Doubao Account Desk (PID $ownerId)..."
        if (!$service.HasExited) { $service.Kill() }
        if (!$service.WaitForExit(10000)) { throw "Previous service PID $ownerId did not exit." }
        return
    }
    $localUvicorn = $process.CommandLine -match '\s-m\s+uvicorn\s+app:app\s+--app-dir\s+src\s+--host\s+\S+\s+--port\s+\d+\s*$' -and
        $python -in ($process.ExecutablePath, $parent.ExecutablePath)
    if (!$localUvicorn) {
        # An older checkout or portable release may use a different interpreter.
        $health = $null
        if ($process.Name -match '^(pythonw?|uvicorn|Doubao-Account-Desk-Windows-x64)\.exe$') {
            try { $health = Invoke-RestMethod "$managerUrl/api/health" -TimeoutSec 3 -MaximumRedirection 0 } catch {}
        }
        if ($health.service -ne 'doubao-account-desk' -or !$health.ok) {
            throw "Port $port belongs to another service (PID $ownerId). Startup stopped."
        }
    }

    # Older double-click launchers pause after Python exits. Close only a
    # dedicated cmd /c start.bat ancestor, never an interactive terminal.
    $ancestor = $parent
    $child = $process
    try {
        while ($ancestor -and $ancestor.CreationDate -le $child.CreationDate -and
               $ancestor.Name -in @('python.exe', 'pythonw.exe', 'uv.exe')) {
            $child = $ancestor
            $ancestor = Get-CimInstance Win32_Process -Filter "ProcessId = $($child.ParentProcessId)" -ErrorAction Stop
        }
    } catch {
        if ($_.Exception -isnot [Microsoft.Management.Infrastructure.CimException]) { throw }
        $ancestor = $null
    }
    $oldWindow = $null
    if ($ancestor -and $ancestor.CreationDate -le $child.CreationDate -and $ancestor.Name -eq 'cmd.exe' -and
        $ancestor.CommandLine -match '\s/c\s+"{0,2}[A-Z]:\\[^"&|<>]*\\start\.bat"?\s*"?\s*$') {
        $oldWindow = Get-Process -Id $ancestor.ProcessId -ErrorAction SilentlyContinue
        if ($oldWindow) { $null = $oldWindow.Handle }
    }

    Write-Host "Stopping previous Doubao Account Desk (PID $ownerId)..."
    if (!$service.HasExited) { $service.Kill() }
    if (!$service.WaitForExit(10000)) { throw "Previous service PID $ownerId did not exit." }
    if ($oldWindow -and !$oldWindow.HasExited) { $oldWindow.Kill() }
}

# Serialize double-clicks until the new process owns the listening socket.
$gate = [Threading.Mutex]::new($false, "Local\DoubaoAccountDesk-Start-$port")
try {
    try { $null = $gate.WaitOne() } catch [Threading.AbandonedMutexException] {}
    try {
        $owners = @(Get-ListeningOwners)
        if ($owners.Count -gt 1) { throw "Multiple services are listening on port $port. Startup stopped." }
        if ($owners.Count -eq 1) {
            Stop-PreviousService $owners[0]
        }
        if (Get-ListeningOwners) { throw "Port $port is still in use. Startup stopped." }

        & .\setup.bat --startup
        if ($LASTEXITCODE -ne 0) { throw 'Environment setup failed.' }
        $logRoot = Join-Path ([IO.Path]::GetTempPath()) 'doubao-account-desk'
        New-Item -ItemType Directory -Force -Path $logRoot | Out-Null
        $logStamp = Get-Date -Format 'yyyyMMdd-HHmmssfff'
        $stdoutLog = Join-Path $logRoot "uvicorn-$port-$logStamp.out.log"
        $stderrLog = Join-Path $logRoot "uvicorn-$port-$logStamp.error.log"
        $server = Start-Process -FilePath $python -ArgumentList "-m uvicorn app:app --app-dir src --host $bindAddress --port $port" -NoNewWindow -RedirectStandardOutput $stdoutLog -RedirectStandardError $stderrLog -PassThru
        $deadline = [DateTime]::UtcNow.AddSeconds(60)
        while ($true) {
            $health = Get-ServiceHealth
            if (Test-ManagedServiceHealth $health) { break }
            if ($server.HasExited) {
                $details = Get-StartupLogTail $stderrLog
                if (!$details) { $details = Get-StartupLogTail $stdoutLog }
                if ($details) { throw "Service exited during startup (code $($server.ExitCode)).`n$details" }
                throw "Service exited during startup (code $($server.ExitCode))."
            }
            if ([DateTime]::UtcNow -ge $deadline) {
                & taskkill.exe /PID $server.Id /T /F | Out-Null
                throw "The new service did not listen on port $port within 60 seconds."
            }
            Start-Sleep -Milliseconds 200
        }
        Write-Host "Doubao Account Desk: $managerUrl"
        Start-Process $managerUrl
    } finally {
        $gate.ReleaseMutex()
    }
} finally {
    $gate.Dispose()
}
$server.WaitForExit()
exit $server.ExitCode
