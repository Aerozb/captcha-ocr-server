$ErrorActionPreference = 'Stop'

# 用共享的 公共-查找Python.ps1，不要在这里内联一份解析逻辑：共享版把项目
# .venv 排在第一候选并做 Python 3.10-3.12 版本校验，内联版两者都没有。内联的后果是
# 依赖装在 .venv、自启服务却用系统 Python，装了等于没装。已验证共享模块在
# -NoProfile -WindowStyle Hidden 的自启上下文下能正常 dot-source。
. (Join-Path $PSScriptRoot '公共-查找Python.ps1')

$root = Resolve-Path (Join-Path $PSScriptRoot '..')
$server = Join-Path $root 'ocr\exmail_captcha_ocr_server.py'
$logs = Join-Path $root 'logs'
New-Item -ItemType Directory -Path $logs -Force | Out-Null

# Append-only startup history so every boot leaves evidence, even after the
# RTC clock corrects itself post-NTP. Use this to diagnose "service missing at boot".
$history = Join-Path $logs 'startup-history.log'

# 上限 2000 行，超了就砍掉前一半。这个文件是排障用的(「开机那次到底起没起来」)，
# 不设上限的话早晚会大到没人愿意打开。砍一半而不是砍到刚好 2000 行：避免每写
# 一行就重写整个文件。
function Write-History($message) {
  $stamp = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
  Add-Content -LiteralPath $history -Value "[$stamp] $message"
  try {
    $lines = @(Get-Content -LiteralPath $history -ErrorAction Stop)
    if ($lines.Count -gt 2000) {
      $keep = $lines[[int]($lines.Count / 2)..($lines.Count - 1)]
      Set-Content -LiteralPath $history -Value $keep -Encoding UTF8
    }
  } catch {
  }
}

# Fast path: already running.
#
# 这里故意不写 history。自愈触发器每 10 分钟叫一次，服务活着时这条分支就是
# 绝大多数调用的归宿；每次都记的话一天 144 行「nothing to do」会把真正有用的
# 启动/失败记录冲得看不见 —— 而这个文件存在的唯一目的就是事后能看出「开机那次
# 到底起没起来」。所以：什么都没做就不留痕，真做了事(启动/失败/自愈)才记。
try {
  $health = Invoke-RestMethod 'http://127.0.0.1:17898/' -TimeoutSec 2
  if ($health.ok) {
    Write-Host 'OCR service is already running on http://127.0.0.1:17898/'
    return
  }
} catch {
}

# 服务尚未运行时才记录启动事件，便于区分首次启动和周期恢复。
Write-History "start-ocr-server (background) invoked (user=$env:USERNAME)"

try {
  $runtime = Resolve-PythonRuntime -ProjectRoot $root
  Assert-Python310OrNewer -Runtime $runtime
} catch {
  Write-History "FAILED to resolve Python: $($_.Exception.Message)"
  throw
}
$python = $runtime.Command
$pythonArgs = $runtime.Args
Write-History "using python: $(Format-PythonRuntime -Runtime $runtime) (source: $($runtime.Source))"

# Timestamped per-launch logs so a crashing boot launch is not overwritten by a
# later manual launch. Keeps forensic trail; prune old files below.
$stampForFile = (Get-Date).ToString('yyyyMMdd-HHmmss')
$log = Join-Path $logs "ocr-server-$stampForFile.log"
$err = Join-Path $logs "ocr-server-$stampForFile.err.log"

# Start-Process 配合 RedirectStandardOutput/RedirectStandardError 会让后台 Python
# 继承调用链中的管道句柄。管理菜单虽然已经收到“服务可访问”，仍会等待该句柄关闭，
# 表现为选项 [2] 一直停在成功消息后。通过 Win32_Process.Create 让 WMI 服务创建
# 独立进程，再由 cmd.exe 把输出写入文件，可彻底断开菜单与常驻 Python 的句柄关系。
function ConvertTo-CmdQuotedValue {
  param([Parameter(Mandatory = $true)][string]$Value)

  if ($Value.Contains('"')) {
    throw "后台启动参数包含不受支持的双引号：$Value"
  }
  return '"' + $Value + '"'
}

$pythonCommandParts = New-Object System.Collections.Generic.List[string]
$pythonCommandParts.Add((ConvertTo-CmdQuotedValue -Value $python))
foreach ($argument in @($pythonArgs) + @([string]$server)) {
  $pythonCommandParts.Add((ConvertTo-CmdQuotedValue -Value ([string]$argument)))
}
$pythonCommand = $pythonCommandParts -join ' '
$commandLine = '"{0}" /d /s /c "{1} 1>>"{2}" 2>>"{3}""' -f `
  $env:ComSpec, $pythonCommand, $log, $err

try {
  $startup = New-CimInstance `
    -ClassName Win32_ProcessStartup `
    -Namespace 'root/cimv2' `
    -ClientOnly `
    -Property @{ ShowWindow = [uint16]0 }
  $launchResult = Invoke-CimMethod `
    -ClassName Win32_Process `
    -Namespace 'root/cimv2' `
    -MethodName Create `
    -Arguments @{
      CommandLine = $commandLine
      CurrentDirectory = [string]$root
      ProcessStartupInformation = $startup
    }
} catch {
  Write-History "FAILED to create detached process: $($_.Exception.Message)"
  throw "创建 OCR 后台进程失败：$($_.Exception.Message)"
}

if ([int]$launchResult.ReturnValue -ne 0 -or [int]$launchResult.ProcessId -le 0) {
  Write-History "FAILED Win32_Process.Create return=$($launchResult.ReturnValue) pid=$($launchResult.ProcessId)"
  throw "创建 OCR 后台进程失败，Win32_Process.Create 返回码：$($launchResult.ReturnValue)"
}

$launcherPid = [int]$launchResult.ProcessId
Write-History "launched detached command pid=$launcherPid; stdout=$([System.IO.Path]::GetFileName($log)) stderr=$([System.IO.Path]::GetFileName($err))"

# Model loading takes a few seconds. Poll the health endpoint so the history
# records whether the service actually became reachable, and whether the
# detached cmd/Python process survived startup.
$ready = $false
$launcherExited = $false
for ($i = 0; $i -lt 30; $i++) {
  Start-Sleep -Milliseconds 1000
  $launcherProcess = Get-Process -Id $launcherPid -ErrorAction SilentlyContinue
  if ($null -eq $launcherProcess) {
    $launcherExited = $true
    $errText = ''
    try { $errText = (Get-Content -LiteralPath $err -Raw -ErrorAction SilentlyContinue) } catch {}
    Write-History "detached command EXITED early after ~$($i + 1)s; stderr: $($errText.Trim())"
    break
  }
  try {
    $h = Invoke-RestMethod 'http://127.0.0.1:17898/' -TimeoutSec 2
    if ($h.ok) {
      $ready = $true
      Write-History "OCR service READY after ~$($i + 1)s (launcher-pid=$launcherPid)"
      break
    }
  } catch {
  }
}

if (-not $ready -and -not $launcherExited) {
  Write-History "OCR service not reachable within 30s but detached command pid=$launcherPid is still running"
}
# Prune startup logs older than 7 days to bound disk usage.
#
# 这台机器的 RTC 开机是 2022 年、NTP 校时后才跳到当年，所以「文件名里的时间戳」
# 和「LastWriteTime」都会说谎，单用任何一个都出过反向错误：
#
#   按 LastWriteTime 剪 → 误删活着的服务的日志。实测: 当前实例的日志名叫
#     ocr-server-20220507-132539，它的 .err.log 一直是 0 字节没被写过，
#     mtime 就停在 2022 —— 判成「4 年前的旧文件」，可进程正拿着这个句柄在跑。
#
#   按文件名时间戳剪 → 更糟。开机那次(时钟还是 2022)产生的日志名就是 2022，
#     10 分钟后自愈触发器一跑就会把它删掉，而那个服务正常运行着。
#
# 所以三道保险，任一条成立就留着：
#   1. 本次启动自己的两个文件，绝不动。
#   2. 文件被进程占着(打不开写句柄)，说明有实例正在写它。cmd 的 >> 重定向会
#      一直持有句柄到进程退出，这一条能兜住所有「时钟说谎但进程还活着」的情况。
#   3. 名字时间戳和 mtime 里较新的那个还没过期。两个都指向 7 天前才算真旧。
# 解析不出时间戳的文件一律留着 —— 宁可占点磁盘，不可误删证据。
function Test-FileLocked {
  param([string] $Path)
  try {
    $fs = [IO.File]::Open($Path, 'Open', 'Write', 'None')
    $fs.Close()
    $fs.Dispose()
    return $false
  } catch {
    return $true
  }
}

$裁剪线 = (Get-Date).AddDays(-7)
$本次文件 = @([IO.Path]::GetFileName($log), [IO.Path]::GetFileName($err))
Get-ChildItem -LiteralPath $logs -Filter 'ocr-server-*.log' -ErrorAction SilentlyContinue |
  Where-Object {
    if ($本次文件 -contains $_.Name) { return $false }
    if (Test-FileLocked -Path $_.FullName) { return $false }
    if ($_.Name -notmatch '^ocr-server-(\d{8}-\d{6})') { return $false }
    $名字时间 = [datetime]::MinValue
    if (-not [datetime]::TryParseExact(
          $matches[1], 'yyyyMMdd-HHmmss', $null, 'None', [ref] $名字时间)) {
      return $false
    }
    $较新 = if ($名字时间 -gt $_.LastWriteTime) { $名字时间 } else { $_.LastWriteTime }
    return $较新 -lt $裁剪线
  } |
  Remove-Item -Force -ErrorAction SilentlyContinue

if ($ready) {
  Write-Host "OCR service started and reachable. Log: $log"
} else {
  Write-Host "OCR service launch attempted. See history: $history and log: $log"
}
