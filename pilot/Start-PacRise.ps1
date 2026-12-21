# Start the Pacifica x RISEx PAPER test (port 18766). PAPER ONLY.
$ErrorActionPreference = "Stop"
. "$PSScriptRoot\PacRise-Env.ps1"
& "$PSScriptRoot\Start-Pilot.ps1"
"Panel: http://127.0.0.1:18766  (first start only: run Configure-PacRise.ps1 once the panel answers)"
