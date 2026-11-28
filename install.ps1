# RADIO//MCP installer for Windows (PowerShell). No admin rights needed.
#   powershell -ExecutionPolicy Bypass -File .\install.ps1              install / upgrade
#   powershell -ExecutionPolicy Bypass -File .\install.ps1 -Uninstall
param([switch]$Uninstall, [switch]$NoShortcut)
$ErrorActionPreference = "Stop"

$HomeDir = if ($env:RADIO_MCP_HOME) { $env:RADIO_MCP_HOME } else { Join-Path $env:USERPROFILE ".radio-mcp" }
$Venv    = Join-Path $HomeDir "venv"
$Scripts = Join-Path $Venv "Scripts"
$Src     = $PSScriptRoot
$Lnk     = Join-Path ([Environment]::GetFolderPath("Desktop")) "RADIO MCP.lnk"

function Remove-FromUserPath($dir) {
  $p = [Environment]::GetEnvironmentVariable("Path", "User")
  if ($p) { [Environment]::SetEnvironmentVariable("Path", (($p -split ";") | Where-Object { $_ -and $_ -ne $dir }) -join ";", "User") }
}

if ($Uninstall) {
  Remove-FromUserPath $Scripts
  if (Test-Path $Venv) { Remove-Item -Recurse -Force $Venv }
  if (Test-Path $Lnk) { Remove-Item -Force $Lnk }
  Write-Host "Removed the app. Settings and presets are kept in $HomeDir (delete it to remove them too)."
  exit 0
}

Write-Host "RADIO//MCP installer" -ForegroundColor Yellow

# Find Python 3.11+ (py launcher first, then python on PATH)
$Py = $null
foreach ($cand in @(@("py", "-3"), @("python"), @("python3"))) {
  try {
    & $cand[0] $cand[1..9] -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" 2>$null
    if ($LASTEXITCODE -eq 0) { $Py = $cand; break }
  } catch {}
}
if (-not $Py) {
  Write-Host "Python 3.11+ not found. Install it from https://www.python.org/downloads/ (tick 'Add python.exe to PATH') or: winget install Python.Python.3.13" -ForegroundColor Red
  exit 1
}
Write-Host ("  python   " + (& $Py[0] $Py[1..9] --version))

New-Item -ItemType Directory -Force -Path $HomeDir | Out-Null
if (-not (Test-Path (Join-Path $Scripts "python.exe"))) { & $Py[0] $Py[1..9] -m venv $Venv }
& (Join-Path $Scripts "python.exe") -m pip install --upgrade --quiet pip
& (Join-Path $Scripts "python.exe") -m pip install --upgrade --quiet $Src
$Exe = Join-Path $Scripts "radio-mcp.exe"
Write-Host ("  installed " + (& $Exe version) + "  ->  $Exe") -ForegroundColor Green

# Put radio-mcp on the user PATH (new terminals pick it up)
$UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
if (-not (($UserPath -split ";") -contains $Scripts)) {
  [Environment]::SetEnvironmentVariable("Path", (@($UserPath, $Scripts) | Where-Object { $_ }) -join ";", "User")
  Write-Host "  PATH     added $Scripts (open a new terminal to use 'radio-mcp')"
}

if (-not $NoShortcut) {
  $sh = (New-Object -ComObject WScript.Shell).CreateShortcut($Lnk)
  $sh.TargetPath = $Exe
  $sh.WorkingDirectory = $HomeDir
  $sh.Description = "Start RADIO//MCP"
  $sh.Save()
  Write-Host "  shortcut 'RADIO MCP' on your desktop"
}

& $Exe init | Out-Null
Write-Host ""
& $Exe doctor
Write-Host ""
Write-Host "Done. Start the radio with:  radio-mcp   (or the desktop shortcut)" -ForegroundColor Green
Write-Host "Then: radio-mcp connect  ·  radio-mcp dj  ·  radio-mcp help"
