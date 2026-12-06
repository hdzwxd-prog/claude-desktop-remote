# Remove Claude Desktop Remote for the current user.
#   powershell -ExecutionPolicy Bypass -File scripts\uninstall.ps1 [-KeepData]
# -KeepData keeps %USERPROFILE%\.claude-remote (password hash, logins, logs). Uploaded files in
# %USERPROFILE%\ClaudeRemoteUploads are never touched.
param([switch]$KeepData)
$dst = Join-Path $env:USERPROFILE ".claude-remote"
$pub = 8788
try { $pub = (Get-Content -Raw "$dst\config.json" | ConvertFrom-Json).public_port } catch {}
Unregister-ScheduledTask -TaskName "ClaudeDesktopRemote" -Confirm:$false -ErrorAction SilentlyContinue
Get-CimInstance Win32_Process | Where-Object {
    ($_.Name -match '^pythonw?\.exe$' -and $_.CommandLine -like "*$dst\*") -or
    ($_.Name -eq 'ssh.exe' -and $_.CommandLine -match ":127\.0\.0\.1:$pub(\s|$)")
} | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
if (-not $KeepData) { Remove-Item -Recurse -Force $dst -ErrorAction SilentlyContinue }
Write-Host "Removed" $(if ($KeepData) { "(data kept in $dst)" } else { "" })
