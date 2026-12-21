# Settings of the Pacifica x RISEx PAPER test, dot-sourced by the *-PacRise.ps1 scripts.
# A pilot of its own: its own data folder and port, so the main engine (8765) and the
# coverage pilot (18765) are never touched. PAPER ONLY: public market data, no keys.
$env:NB_PILOT_DATA = if ($env:NB_PACRISE_DATA) { $env:NB_PACRISE_DATA } else { Join-Path $env:USERPROFILE "nb-pacrise\data" }
$env:NB_PILOT_PORT = "18766"
# Pacifica is an extra perp DEX: the engine reads it only with this switch.
$env:NB_EXTRA_PERP_DEXES = "Pacifica"
$pacrisePy = "E:\NeutralBasis\.venv\Scripts\python.exe"   # same interpreter as Start-Pilot.ps1
