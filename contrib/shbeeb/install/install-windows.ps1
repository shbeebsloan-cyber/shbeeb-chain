# Shbeeb Chain one-step installer for Windows 10/11 (x64). No admin needed.
#   powershell -ExecutionPolicy Bypass -File install-windows.ps1
#   ... -Peer 1.2.3.4:19733      also connect to this node (repeatable: -Peer a,b)
#   ... -Mainnet                 main network (after launch)
#   ... -Uninstall               stop and remove the logon task (keeps your wallet and data)
param([string[]]$Peer = @(), [switch]$Mainnet, [switch]$Uninstall)
$ErrorActionPreference = 'Stop'
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
$Home_ = Join-Path $env:USERPROFILE 'shbeeb-node'
$Data = Join-Path $env:LOCALAPPDATA 'Shbeeb'
$Task = 'ShbeebChainNode'
$Net = if ($Mainnet) { 'main' } else { 'testnet4' }
$NetFlag = if ($Mainnet) { @() } else { @('-testnet4') }

function Stop-Node { Get-Process shbeebd -ErrorAction SilentlyContinue | Stop-Process -Force; Start-Sleep 3 }
if ($Uninstall) {
  Unregister-ScheduledTask -TaskName $Task -Confirm:$false -ErrorAction SilentlyContinue; Stop-Node
  "Node task removed. Wallets and blocks are still in $Data"; exit 0
}

"==> Installing to $Home_"
foreach ($d in 'bin','miner','logs') { New-Item -ItemType Directory -Force (Join-Path $Home_ $d) | Out-Null }
New-Item -ItemType Directory -Force $Data | Out-Null
Stop-Node
Copy-Item (Join-Path $Here 'bin\*') (Join-Path $Home_ 'bin') -Force
Copy-Item (Join-Path $Here 'miner\*') (Join-Path $Home_ 'miner') -Force
Get-ChildItem $Home_ -Recurse | Unblock-File   # downloaded zips are marked as from the internet

$Conf = Join-Path $Data 'shbeeb.conf'
if (-not (Test-Path $Conf)) {
  $lines = @(); if (-not $Mainnet) { $lines += 'testnet4=1' }
  $lines += 'server=1', "[$Net]", 'listen=1'
  Set-Content -Path $Conf -Value $lines -Encoding ascii
  "==> Wrote $Conf"
}
$existing = Get-Content $Conf
foreach ($p in $Peer) { if ($existing -notcontains "addnode=$p") { Add-Content -Path $Conf -Value "addnode=$p" -Encoding ascii } }

$Exe = Join-Path $Home_ 'bin\shbeebd.exe'
$Action = New-ScheduledTaskAction -Execute $Exe
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit 0 -RestartCount 99 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName $Task -Action $Action -Trigger $Trigger -Settings $Settings -Force | Out-Null
Start-ScheduledTask -TaskName $Task
"==> Node started (starts again at every logon)"

$Cli = Join-Path $Home_ 'bin\shbeeb-cli.exe'
function cli { & $Cli @NetFlag @args }
for ($i = 0; $i -lt 60; $i++) { cli getblockcount 2>$null | Out-Null; if ($LASTEXITCODE -eq 0) { break }; Start-Sleep 1 }
if ((cli listwallets | Out-String) -notmatch '"') { cli loadwallet main 2>$null | Out-Null; if ($LASTEXITCODE -ne 0) { cli createwallet main | Out-Null } }
$Addr = cli getnewaddress mining
$py = (Get-Command python -ErrorAction SilentlyContinue).Source
""
"Node: $(cli getblockcount) blocks, $(cli getconnectioncount) peers"
"Your mining address: $Addr"
""
"To mine on your GPU (needs Python 3.10+ from python.org):"
"  NVIDIA:     python -m pip install numpy cupy-cuda12x"
"  AMD/Intel:  python -m pip install numpy pyopencl"
"  python `"$Home_\miner\gpu_miner.py`" $(if (-not $Mainnet) {'--testnet4 '})--address $Addr"
"Check your balance:  `"$Cli`" $NetFlag getbalance"
