# One-time: start the Pacifica x RISEx workspace ($1000 paper collateral each, funding +
# convergence) after the owner's RISEx taker fee. Starts a NEW paper period: run it once.
$ErrorActionPreference = "Stop"
. "$PSScriptRoot\PacRise-Env.ps1"
$root = Split-Path $PSScriptRoot -Parent
Push-Location $root
try { & $pacrisePy -X utf8 -m pilot.pilot_api configure-pacrise } finally { Pop-Location }
