# 注册 Windows 计划任务：开机启动抖音在线监控（需管理员 PowerShell）
#   powershell -ExecutionPolicy Bypass -File tools\install_task.ps1
param(
    [string]$TaskName = "DouyinOnlineMonitor",
    [string]$Pythonw = "",
    [string]$UserId = $env:USERNAME
)

$ErrorActionPreference = "Stop"
$script = Join-Path (Split-Path $PSScriptRoot -Parent) "douyin_monitor.py"
if (-not (Test-Path $script)) { throw "找不到 $script" }

if (-not $Pythonw) {
    $cmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
    if ($cmd) { $Pythonw = $cmd.Source }
    else { $Pythonw = Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\pythonw.exe" }
}
if (-not (Test-Path $Pythonw)) { throw "找不到 pythonw.exe，请用 -Pythonw 指定完整路径" }

$dir = Split-Path $script -Parent
$arg = '"' + $script + '" run'

# 清理旧实例
Get-CimInstance Win32_Process -Filter "name='pythonw.exe'" |
    Where-Object { $_.CommandLine -like "*douyin_monitor.py*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
$old = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($old) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 1
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
}

# 开机触发（AtStartup，不需要等登录）+ 当前用户 S4U（不存密码）
$action = New-ScheduledTaskAction -Execute $Pythonw -Argument $arg -WorkingDirectory $dir
$trigger = New-ScheduledTaskTrigger -AtStartup
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -StartWhenAvailable `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId $UserId -LogonType S4U -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
    -Description "Douyin online monitor (dashboard 127.0.0.1:18990 / password protected)" -Force | Out-Null

Start-ScheduledTask -TaskName $TaskName
Start-Sleep -Seconds 3

Get-ScheduledTask -TaskName $TaskName | Select-Object TaskName, State | Format-Table -AutoSize
Get-ScheduledTaskInfo -TaskName $TaskName | Select-Object LastRunTime, LastTaskResult | Format-List
