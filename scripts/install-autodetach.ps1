# Register a SYSTEM scheduled task: whenever this user's Remote Desktop session disconnects,
# move it to the physical console (tscon <id> /dest:console) so the desktop keeps rendering and
# Claude Remote's App mode (UI Automation) keeps working. Self-elevates (one UAC "Yes").
#   powershell -ExecutionPolicy Bypass -File install-autodetach.ps1 [-Remove]
param([switch]$Remove)
$Name = 'ClaudeRemote-RdpAutoDetach'
$me = [Security.Principal.WindowsIdentity]::GetCurrent()
if (-not ([Security.Principal.WindowsPrincipal]$me).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
  $a = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', "`"$PSCommandPath`"")
  if ($Remove) { $a += '-Remove' }
  Start-Process powershell -Verb RunAs -ArgumentList $a -Wait
  exit
}
$log = Join-Path $env:ProgramData 'ClaudeRemote-AutoDetach.log'
if ($Remove) { Unregister-ScheduledTask -TaskName $Name -Confirm:$false; "removed" | Out-File $log -Append; exit }

$user = $me.Name                       # DOMAIN\user
$short = $user.Split('\')[-1]
# v3: plain cmd + query + tscon, run as SYSTEM. v1 (SYSTEM) and v2 (user, elevated) both used
# `powershell -EncodedCommand`; launched by Task Scheduler it hung 30 s and exited -1 before running
# a single line (works fine interactively) -- most likely endpoint security blocking that pattern.
# A disconnected session has no SESSIONNAME, so after dropping connected lines and the header,
# token 2 of `query user <me>` is its id. No script file (nothing user-writable runs as SYSTEM).
$q = "query user $short 2^>nul ^| findstr /v /i `"rdp-tcp console`""
$body = "echo %date% %time% fired>>`"$log`" & (for /f `"skip=1 tokens=2`" %i in ('$q') do tscon %i /dest:console>>`"$log`" 2>&1) & echo %date% %time% done>>`"$log`""
$arg = "/d /s /c `"$body`""   # /s: cmd strips only the outer quote pair, keeps the inner ones
$act = New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\cmd.exe" -Argument $arg
$cls = Get-CimClass -Namespace Root/Microsoft/Windows/TaskScheduler -ClassName MSFT_TaskSessionStateChangeTrigger
$trg = New-CimInstance -CimClass $cls -ClientOnly -Property @{ StateChange = 4; UserId = $user; Delay = 'PT2S'; Enabled = $true }  # 4 = RemoteDisconnect
$pr = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
$st = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $Name -Action $act -Trigger $trg -Principal $pr -Settings $st -Force | Out-Null
"$(Get-Date -f s) registered v3 for $user" | Out-File $log -Append -Encoding ascii
# dry run now: the session is connected, so nothing matches and only fired/done get logged
Start-ScheduledTask -TaskName $Name; Start-Sleep 5
"$(Get-Date -f s) dry run: $((Get-ScheduledTaskInfo -TaskName $Name).LastTaskResult)" | Out-File $log -Append -Encoding ascii
