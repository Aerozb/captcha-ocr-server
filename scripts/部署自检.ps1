$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2.0

. (Join-Path $PSScriptRoot '公共-查找Python.ps1')

$root = [string](Resolve-Path (Join-Path $PSScriptRoot '..'))
$ocrServer = Join-Path $root 'ocr\exmail_captcha_ocr_server.py'

$runtime = Resolve-PythonRuntime -ProjectRoot $root
Assert-Python310OrNewer -Runtime $runtime
& $runtime.Command @($runtime.Args) -m py_compile $ocrServer
if ($LASTEXITCODE -ne 0) {
  throw 'OCR server Python syntax check failed.'
}
Write-Host 'Python syntax: OK'

$parseFailed = $false
foreach ($script in Get-ChildItem (Join-Path $root 'scripts') -Filter '*.ps1') {
  $tokens = $null
  $parseErrors = $null
  [System.Management.Automation.Language.Parser]::ParseFile(
    $script.FullName,
    [ref]$tokens,
    [ref]$parseErrors
  ) | Out-Null

  if ($parseErrors.Count -gt 0) {
    $parseFailed = $true
    foreach ($parseError in $parseErrors) {
      Write-Error "$($script.Name): $($parseError.Message)"
    }
  }
}
if ($parseFailed) {
  throw 'PowerShell syntax check failed.'
}
Write-Host 'PowerShell syntax: OK'

$git = Get-Command git -ErrorAction SilentlyContinue
if ($git -and (Test-Path -LiteralPath (Join-Path $root '.git'))) {
  $gitRoot = @(& $git.Source -C $root rev-parse --show-toplevel 2>$null)
  if ($LASTEXITCODE -ne 0 -or $gitRoot.Count -ne 1 -or
      [IO.Path]::GetFullPath([string]$gitRoot[0]).TrimEnd('\', '/') -ine [IO.Path]::GetFullPath($root).TrimEnd('\', '/')) {
    throw 'Git metadata does not identify this project as the repository root.'
  }
  foreach ($localFile in @('.local/example.txt', 'logs/ocr-server-example.log', '.venv/example.txt')) {
    & $git.Source -C $root check-ignore --quiet $localFile
    if ($LASTEXITCODE -ne 0) { throw "Local path is not ignored by Git: $localFile" }
  }
  Write-Host 'Git local-file ignore rule: OK'
} else {
  Write-Host 'No independent Git checkout or Git unavailable; skipped Git ignore-rule check.'
}

Write-Host 'Repository verification passed.'
