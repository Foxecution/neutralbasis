# Write the Pacifica x RISEx test's current evidence to its data folder (reports\).
$ErrorActionPreference = "Stop"
. "$PSScriptRoot\PacRise-Env.ps1"
$root = Split-Path $PSScriptRoot -Parent
Push-Location $root
try { & $pacrisePy -X utf8 -m pilot.pilot_api report } finally { Pop-Location }
