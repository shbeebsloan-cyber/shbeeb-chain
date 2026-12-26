# Shbeeb GPU rental: rent out this computer's GPU (and CPU) on shbeebcoin.com/gpu-rental. Windows 10/11.
#   irm https://shbeebcoin.com/rig/setup.ps1 | iex
# Installs the miner and the rig dashboard into %USERPROFILE%\shbeeb-rig (a private Python environment), adds a
# "Shbeeb GPU rental" shortcut to the desktop, then starts the dashboard. Run it again to update.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$Site = if ($env:SHBEEB_SITE) { $env:SHBEEB_SITE } else { 'https://shbeebcoin.com' }
$Dir = Join-Path $env:USERPROFILE 'shbeeb-rig'
$py = Get-Command py -ErrorAction SilentlyContinue
if (-not $py) { $py = Get-Command python -ErrorAction SilentlyContinue }
if (-not $py -or ($py.Source -like '*WindowsApps*')) {
  Write-Host '==> Installing Python 3.12 (winget)'
  winget install -e --id Python.Python.3.12 --silent --accept-package-agreements --accept-source-agreements | Out-Null
  $env:Path = [Environment]::GetEnvironmentVariable('Path', 'User') + ';' + [Environment]::GetEnvironmentVariable('Path', 'Machine')
  $py = Get-Command py -ErrorAction SilentlyContinue
  if (-not $py) { throw 'Python could not be installed. Install it from python.org and run this again.' }
}
New-Item -ItemType Directory -Force -Path $Dir | Out-Null
Write-Host "==> Downloading the miner and the rig dashboard to $Dir"
foreach ($f in 'constraints.txt', 'shbeeb_rig.py', 'gpu_miner.py', 'shbeebhash.py', 'shbeebhash.cl') {
  Invoke-WebRequest -UseBasicParsing "$Site/rig/$f" -OutFile (Join-Path $Dir $f)
}
$V = Join-Path $Dir 'venv\Scripts\python.exe'
if (Test-Path $V) {   # made with a Python older than the add-ons need: make it again
  & $V -c 'import sys; sys.exit(sys.version_info < (3, 10))'
  if ($LASTEXITCODE) { Remove-Item -Recurse -Force (Join-Path $Dir 'venv') }
}
if (-not (Test-Path $V)) {
  Write-Host '==> Making a private Python environment'
  if ($py.Name -eq 'py.exe') { & $py.Source -3 -m venv (Join-Path $Dir 'venv') } else { & $py.Source -m venv (Join-Path $Dir 'venv') }
  & $V -c 'import sys; sys.exit(sys.version_info < (3, 10))'
  if ($LASTEXITCODE) { throw 'Python 3.10 or newer is needed. Install it from python.org and run this again.' }
}
Write-Host '==> Installing the GPU libraries (a few minutes the first time)'
$PINS = Join-Path $Dir 'constraints.txt'   # the add-on versions this miner is tested with
& $V -m pip install -q -c $PINS --upgrade pip
& $V -m pip install -q -c $PINS numpy
$nv = Get-Command nvidia-smi -ErrorAction SilentlyContinue
if ($nv) { & $V -m pip install -q -c $PINS "cupy-cuda12x[ctk]"; if ($LASTEXITCODE) { & $V -m pip install -q -c $PINS cupy-cuda12x }; if ($LASTEXITCODE) { & $V -m pip install -q -c $PINS pyopencl } }
else { & $V -m pip install -q -c $PINS pyopencl }
Write-Host '==> Checking the GPU (a short self-test)'
Push-Location $Dir; try { & $V gpu_miner.py --bench 5 2>&1 | Select-Object -Last 2 } catch { '   (no GPU found: the CPU can still be rented)' }; Pop-Location
$start = Join-Path $Dir 'start.cmd'
Set-Content -Path $start -Value "@echo off`r`n`"$V`" `"$Dir\shbeeb_rig.py`" %*`r`npause"
$desk = [Environment]::GetFolderPath('Desktop')
$s = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $desk 'Shbeeb GPU rental.lnk'))
$s.TargetPath = $start; $s.WorkingDirectory = $Dir; $s.Save()
Write-Host "==> Done. Start the dashboard any time from the 'Shbeeb GPU rental' desktop shortcut."
& $V (Join-Path $Dir 'shbeeb_rig.py')
