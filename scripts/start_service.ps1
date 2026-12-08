$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath (Split-Path $PSScriptRoot -Parent)
$port = if ($env:DOUBAO_PORT) { [int]$env:DOUBAO_PORT } else { 8765 }
$bindAddress = if ($env:DOUBAO_HOST) { $env:DOUBAO_HOST } else { '127.0.0.1' }
if ([Uri]::CheckHostName($bindAddress) -eq [UriHostNameType]::Unknown) { throw 'Invalid DOUBAO_HOST' }
if ($port -lt 1 -or $port -gt 65535) { throw 'Invalid DOUBAO_PORT' }
$browseHost = switch ($bindAddress) { '0.0.0.0' {'127.0.0.1'} '::' {'::1'} default {$bindAddress} }
$managerUrl = [UriBuilder]::new('http',$browseHost,$port).Uri.AbsoluteUri.TrimEnd('/')
$boundAddresses = [Net.Dns]::GetHostAddresses($bindAddress) | ForEach-Object { "LocalAddress = '$($_.IPAddressToString)'" }
$boundFilter = ($boundAddresses -join ' OR ')
$python = Join-Path (Get-Location) '.venv\Scripts\python.exe'
$listenerQuery = @{
    Namespace = 'root/StandardCimv2'
    ClassName = 'MSFT_NetTCPConnection'
    Filter = "LocalPort = $port AND State = 2 AND ($boundFilter)"
}

function Stop-PreviousService($ownerId) {
    $service = Get-Process -Id $ownerId -ErrorAction SilentlyContinue
    if (!$service) { return }
    $null = $service.Handle
    $process = Get-CimInstance Win32_Process -Filter "ProcessId = $ownerId"
    if (!$process -or $service.HasExited) { return }
    $parent = Get-CimInstance Win32_Process -Filter "ProcessId = $($process.ParentProcessId)"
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
    while ($ancestor -and $ancestor.CreationDate -le $child.CreationDate -and
           $ancestor.Name -in @('python.exe', 'pythonw.exe', 'uv.exe')) {
        $child = $ancestor
        $ancestor = Get-CimInstance Win32_Process -Filter "ProcessId = $($child.ParentProcessId)"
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
        $owners = @(Get-CimInstance @listenerQuery | Select-Object -ExpandProperty OwningProcess -Unique)
        if ($owners.Count -gt 1) { throw "Multiple services are listening on port $port. Startup stopped." }
        if ($owners.Count -eq 1) {
            Stop-PreviousService $owners[0]
        }
        if (Get-CimInstance @listenerQuery) { throw "Port $port is still in use. Startup stopped." }

        & .\setup.bat --startup
        if ($LASTEXITCODE -ne 0) { throw 'Environment setup failed.' }
        $server = Start-Process -FilePath $python -ArgumentList "-m uvicorn app:app --app-dir src --host $bindAddress --port $port" -NoNewWindow -PassThru
        $deadline = [DateTime]::UtcNow.AddSeconds(60)
        while (!$server.HasExited) {
            $bound = Get-CimInstance @listenerQuery
            if ($bound) {
                # Windows venv python.exe may launch a child interpreter.
                $owner = Get-CimInstance Win32_Process -Filter "ProcessId = $($bound[0].OwningProcess)"
                if ($owner -and ($owner.ProcessId -eq $server.Id -or $owner.ParentProcessId -eq $server.Id)) { break }
            }
            if ([DateTime]::UtcNow -ge $deadline) {
                & taskkill.exe /PID $server.Id /T /F | Out-Null
                throw "The new service did not listen on port $port within 60 seconds."
            }
            Start-Sleep -Milliseconds 200
        }
        if ($server.HasExited) { throw "Service exited during startup (code $($server.ExitCode))." }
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
