# 登录、开机延迟及每十分钟健康检查；按本机路径选择任务登录方式。
$ErrorActionPreference = 'Stop'

$root = Resolve-Path (Join-Path $PSScriptRoot '..')
$startScript = Join-Path $root 'scripts\启动服务-后台.ps1'
$taskName = 'ExmailCaptchaOcrServer'

if (-not (Test-Path -LiteralPath $startScript)) {
  throw "Start script not found: $startScript"
}

$powershell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
if (-not (Test-Path -LiteralPath $powershell)) {
  $resolved = Get-Command powershell.exe -ErrorAction SilentlyContinue
  if (-not $resolved) {
    throw 'Could not locate powershell.exe.'
  }
  $powershell = $resolved.Source
}

$conhost = Join-Path $env:SystemRoot 'System32\conhost.exe'
$action = New-ScheduledTaskAction `
  -Execute $conhost `
  -Argument "--headless `"$powershell`" -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$startScript`"" `
  -WorkingDirectory $root

$logonTrigger = New-ScheduledTaskTrigger -AtLogOn
$bootTrigger = New-ScheduledTaskTrigger -AtStartup
$bootTrigger.Delay = 'PT30S'

$repeatTrigger = New-ScheduledTaskTrigger -Once `
  -At (Get-Date).Date.AddMinutes(1) `
  -RepetitionInterval (New-TimeSpan -Minutes 10)

$settings = New-ScheduledTaskSettingsSet `
  -StartWhenAvailable `
  -AllowStartIfOnBatteries `
  -DontStopIfGoingOnBatteries `
  -MultipleInstances IgnoreNew `
  -ExecutionTimeLimit ([TimeSpan]::Zero)

$rootPath = $root.ProviderPath
$onNetworkPath = $false
if ($rootPath -like '\*') {
  $onNetworkPath = $true
} elseif ($rootPath -match '^[A-Za-z]:') {
  $driveId = $rootPath.Substring(0, 2)
  $drive = Get-CimInstance Win32_LogicalDisk -Filter "DeviceID='$driveId'" -ErrorAction SilentlyContinue
  if ($drive -and $drive.DriveType -eq 4) { $onNetworkPath = $true }
}

$wantLogonType = if ($onNetworkPath) { 'Interactive' } else { 'S4U' }

$principal = New-ScheduledTaskPrincipal `
  -UserId "$env:USERDOMAIN\$env:USERNAME" `
  -LogonType $wantLogonType `
  -RunLevel Limited

Register-ScheduledTask `
  -TaskName $taskName `
  -Action $action `
  -Trigger @($logonTrigger, $bootTrigger, $repeatTrigger) `
  -Settings $settings `
  -Principal $principal `
  -Description 'Start the local captcha OCR service on 127.0.0.1:17898 for auto-login scripts.' `
  -Force | Out-Null

$registered = Get-ScheduledTask -TaskName $taskName
$logonType = $registered.Principal.LogonType
if ($logonType -ne $wantLogonType) {
  Write-Warning "LogonType 注册为 $logonType，与预期的 $wantLogonType 不一致。"
} elseif ($logonType -eq 'Interactive') {
  Write-Host "  note     : 仓库在网络盘上，已用 Interactive 注册；无人登录时不会启动（原因见脚本注释）。"
}

$repeat = $registered.Triggers |
  Where-Object { $_.Repetition -and $_.Repetition.Interval } |
  Select-Object -First 1
if (-not $repeat) {
  Write-Warning '自愈触发器没注册上(没有带重复间隔的触发器)：服务死掉后不会被自动拉回来。'
} elseif ($repeat.Repetition.Duration) {
  Write-Warning "自愈触发器带了持续时间 $($repeat.Repetition.Duration)，过期后就不再重复了；期望是无限重复(Duration 为空)。"
}


Write-Host "Startup task installed: $taskName"
Write-Host "  execute  : $conhost --headless $powershell"
Write-Host "  script   : $startScript"
Write-Host "  identity : $($registered.Principal.UserId)  LogonType=$logonType  RunLevel=$($registered.Principal.RunLevel)"
Write-Host '  triggers : 登录 / 开机+30s / 每 10 分钟自愈'
if ($repeat) {
  Write-Host "  self-heal: 重复间隔 $($repeat.Repetition.Interval)，无限期"
}
