# 启停计划任务（需管理员 PowerShell）
#   powershell -ExecutionPolicy Bypass -File tools\task_ctl.ps1 -Action stop|start|restart
param(
    [ValidateSet("stop", "start", "restart")]
    [string]$Action = "restart",
    [string]$TaskName = "DouyinOnlineMonitor"
)

$ErrorActionPreference = "Continue"

if ($Action -in @("stop", "restart")) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 1
    Get-CimInstance Win32_Process -Filter "name='pythonw.exe'" |
        Where-Object { $_.CommandLine -like "*douyin_monitor.py*" } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Seconds 1
}

if ($Action -in @("start", "restart")) {
    Start-ScheduledTask -TaskName $TaskName
    Start-Sleep -Seconds 3
}

Get-ScheduledTask -TaskName $TaskName | Select-Object TaskName, State | Format-List | Out-String | Write-Output
Get-NetTCPConnection -State Listen -LocalPort 18990 -ErrorAction SilentlyContinue |
    Select-Object LocalAddress, LocalPort, OwningProcess | Format-Table -AutoSize | Out-String | Write-Output
