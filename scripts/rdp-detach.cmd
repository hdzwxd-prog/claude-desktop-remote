@echo off
rem Leave Remote Desktop WITHOUT disconnecting the desktop: move this session to the physical
rem console (tscon ... /dest:console). The desktop keeps rendering, so the Claude App stays
rem drivable by UI Automation (claude_remote UIA mode). One UAC "Yes" needed (admin token).
rem Side effect: the PC's own monitor shows this unlocked desktop until you reconnect.
powershell -NoProfile -Command "$s=(Get-Process -Id $PID).SessionId; Start-Process tscon.exe -Verb RunAs -WindowStyle Hidden -ArgumentList \"$s /dest:console\""
