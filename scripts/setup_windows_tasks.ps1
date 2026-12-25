<#
.SYNOPSIS
  在 Windows 任务计划程序中注册/移除「X 选题雷达」定时任务：
  1. X-Radar-Daily-Briefing：每天 08:00 抓取过去 24 小时并生成中文简报、同步 Space、推送通知
  2. X-Radar-Hourly-Patrol ：每小时巡检官方+研究员 40 个账号，有重大新发布立刻推送，无则静默

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\scripts\setup_windows_tasks.ps1
  powershell -ExecutionPolicy Bypass -File .\scripts\setup_windows_tasks.ps1 -Remove
#>
param(
  [switch]$Remove,
  [string]$PythonPath = (Get-Command python -ErrorAction SilentlyContinue).Source
)

$ErrorActionPreference = "Stop"
$ProjectDir = Split-Path -Parent $PSScriptRoot
$RadarPy = Join-Path $ProjectDir "radar.py"
$DailyTask = "X-Radar-Daily-Briefing"
$PatrolTask = "X-Radar-Hourly-Patrol"

if ($Remove) {
  foreach ($t in @($DailyTask, $PatrolTask)) {
    if (Get-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue) {
      Unregister-ScheduledTask -TaskName $t -Confirm:$false
      Write-Host "已删除定时任务: $t"
    } else {
      Write-Host "未找到定时任务: $t"
    }
  }
  exit 0
}

if (-not $PythonPath) {
  Write-Error "未找到 python 可执行文件，请通过 -PythonPath 指定完整路径。"
}

$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable

# 1. 每天早上 08:00 生成中文简报
$DailyAction = New-ScheduledTaskAction -Execute $PythonPath -Argument "`"$RadarPy`" run 24" -WorkingDirectory $ProjectDir
$DailyTrigger = New-ScheduledTaskTrigger -Daily -At 08:00
Register-ScheduledTask -TaskName $DailyTask -Action $DailyAction -Trigger $DailyTrigger -Settings $Settings -Force | Out-Null
Write-Host "已注册每日早报任务: $DailyTask（每天 08:00）"

# 2. 每小时巡检官方+研究员账号
$PatrolAction = New-ScheduledTaskAction -Execute $PythonPath -Argument "`"$RadarPy`" patrol" -WorkingDirectory $ProjectDir
$PatrolTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).Date.AddHours((Get-Date).Hour + 1) -RepetitionInterval (New-TimeSpan -Hours 1)
Register-ScheduledTask -TaskName $PatrolTask -Action $PatrolAction -Trigger $PatrolTrigger -Settings $Settings -Force | Out-Null
Write-Host "已注册每小时巡检任务: $PatrolTask（每 1 小时一次）"

Write-Host "`n查看状态：Get-ScheduledTask -TaskName 'X-Radar-*'"
Write-Host "卸载命令：powershell -ExecutionPolicy Bypass -File .\scripts\setup_windows_tasks.ps1 -Remove"
