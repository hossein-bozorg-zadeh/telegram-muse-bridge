# pishi-bale.ps1 — Windows sender/receiver (PowerShell) 🐱
# Usage:
#   .\pishi-bale.ps1                          menu (1 send drag-drop, 2 receive)
#   .\pishi-bale.ps1 send file.pdf            asks destination: 1 Bale 2 Telegram 3 both
#   .\pishi-bale.ps1 send --to telegram file.pdf
#   .\pishi-bale.ps1 receive                  receiver -> %USERPROFILE%\Downloads\pishi
#   .\pishi-bale.ps1 decrypt "ENC2:..."       decrypt mandatory mirror message
# Drag files onto pishi-bale.bat, or into this terminal, also works.
# Requires Python 3 (python.org / Microsoft Store). Token is asked once and
# stored in %APPDATA%\pishi-bale (never inside this script).
$ErrorActionPreference = "Stop"
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}
$env:PYTHONUTF8 = "1"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$core = Join-Path $here "pishi_bale.py"
if (-not (Test-Path $core)) { Write-Error "pishi_bale.py not found next to this script"; exit 1 }
$py = $null
foreach ($cand in @("py", "python", "python3")) {
    if (Get-Command $cand -ErrorAction SilentlyContinue) { $py = $cand; break }
}
if (-not $py) {
    Write-Host "Python 3 is required: install it from https://www.python.org/downloads/ (tick 'Add python.exe to PATH'), then run again." -ForegroundColor Yellow
    exit 1
}
if ($py -eq "py") { & py -3 $core @args } else { & $py $core @args }
exit $LASTEXITCODE
