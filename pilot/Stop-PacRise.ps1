# Stop the Pacifica x RISEx PAPER test only (its own data folder's PID).
$ErrorActionPreference = "Stop"
. "$PSScriptRoot\PacRise-Env.ps1"
& "$PSScriptRoot\Stop-Pilot.ps1"
