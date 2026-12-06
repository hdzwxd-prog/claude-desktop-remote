# Install Claude Desktop Remote for the current Windows user. No admin needed. Safe to re-run.
#
#   powershell -ExecutionPolicy Bypass -File scripts\install.ps1 [-RelayHost my-relay] [-RelayPort 18787]
#              [-Python C:\path\to\pythonw.exe] [-Port 8787] [-PublicPort 8788] [-SetPassword] [-NoStart]
#
# - copies src\* to %USERPROFILE%\.claude-remote
# - writes config.json (relay = an ssh alias from ~/.ssh/config that reaches your relay server)
# - asks for the web password the first time (or with -SetPassword); only a scrypt hash is stored
# - registers the scheduled task "ClaudeDesktopRemote": at logon, then every 5 minutes as a watchdog
#   (a second supervisor exits at once, so repeats are harmless)
param(
    [string]$RelayHost = "",
    [int]$RelayPort = 18787,
    [string]$Python = "",
    [int]$Port = 8787,
    [int]$PublicPort = 8788,
    [switch]$SetPassword,
    [switch]$NoStart
)
$ErrorActionPreference = "Stop"
$Task = "ClaudeDesktopRemote"
$dst = Join-Path $env:USERPROFILE ".claude-remote"
$src = Join-Path (Split-Path $PSScriptRoot -Parent) "src"

# Python 3.9+: prefer pythonw.exe (no console window)
if (-not $Python) {
    $py = (Get-Command python.exe -ErrorAction SilentlyContinue).Source
    if (-not $py -or $py -like "*WindowsApps*") { throw "Python 3.9+ not found on PATH; pass -Python C:\...\pythonw.exe" }
    $Python = Join-Path (Split-Path $py) "pythonw.exe"
}
if (-not (Test-Path $Python)) { throw "Not found: $Python" }
$pyc = $Python -replace 'pythonw\.exe$', 'python.exe'
& $pyc -c "import sys; assert sys.version_info >= (3, 9), sys.version" | Out-Null
if ($LASTEXITCODE -ne 0) { throw "Python 3.9+ required" }

# stop a running copy before overwriting its files
Get-CimInstance Win32_Process | Where-Object { $_.Name -match '^pythonw?\.exe$' -and $_.CommandLine -like "*$dst\*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

New-Item -ItemType Directory -Force $dst | Out-Null
Copy-Item "$src\*" $dst -Force
$cfg = [ordered]@{ port = $Port; public_port = $PublicPort; relay = $null }
if ($RelayHost) { $cfg.relay = [ordered]@{ host = $RelayHost; remote_port = $RelayPort } }
$cfg | ConvertTo-Json | Set-Content -Encoding utf8 "$dst\config.json"
Write-Host "Installed to $dst"

if ($SetPassword -or -not (Test-Path "$dst\web_auth.json")) {
    $s1 = Read-Host "Web password (used only for the public page)" -AsSecureString
    $s2 = Read-Host "Repeat" -AsSecureString
    $p1 = [Runtime.InteropServices.Marshal]::PtrToStringBSTR([Runtime.InteropServices.Marshal]::SecureStringToBSTR($s1))
    $p2 = [Runtime.InteropServices.Marshal]::PtrToStringBSTR([Runtime.InteropServices.Marshal]::SecureStringToBSTR($s2))
    if ($p1 -ne $p2) { throw "Passwords differ" }
    if ($p1.Length -lt 12) { throw "Use at least 12 characters: this page can run commands on your PC" }
    $p1 | & $pyc "$dst\claude_remote.py" --set-password
    if ($LASTEXITCODE -ne 0) { throw "Setting the password failed" }
    $p1 = $p2 = $null
}

$act = New-ScheduledTaskAction -Execute $Python -Argument "`"$dst\supervisor.py`"" -WorkingDirectory $dst
$t1 = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$t2 = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
$st = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
$pr = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $Task -Action $act -Trigger @($t1, $t2) -Settings $st -Principal $pr -Force | Out-Null
Write-Host "Scheduled task '$Task' registered (at logon + every 5 min)"

if (-not $NoStart) {
    Start-ScheduledTask -TaskName $Task
    $ok = $false
    foreach ($i in 1..20) {
        Start-Sleep 1
        try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 3 "http://127.0.0.1:$Port/" | Out-Null; $ok = $true; break } catch {}
    }
    if ($ok) { Write-Host "Running: open http://127.0.0.1:$Port/ on this PC" }
    else { Write-Warning "Not answering yet; see $dst\supervisor.log and $dst\claude_remote.log" }
}
