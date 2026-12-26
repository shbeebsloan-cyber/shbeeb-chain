# Shbeeb Chain one-step installer for Windows 10/11 (x64). No admin needed; Windows asks once to let other
# nodes connect in through Windows Firewall (say No and the node still works, it just can't help others find the network).
#   powershell -ExecutionPolicy Bypass -File install-windows.ps1
#   ... -Peer 1.2.3.4:9733       also connect to this node (repeatable: -Peer a,b)
#   ... -Testnet                 the test network instead (main network is the default)
#   ... -Uninstall               stop and remove the logon task (keeps your wallet and data)
param([string[]]$Peer = @(), [switch]$Testnet, [switch]$Mainnet, [switch]$Uninstall)
$Mainnet = -not $Testnet   # -Mainnet is still accepted; main is the default
$ErrorActionPreference = 'Stop'
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
$Home_ = Join-Path $env:USERPROFILE 'shbeeb-node'
$Data = Join-Path $env:LOCALAPPDATA 'Shbeeb'
$Task = 'ShbeebChainNode'
$Net = if ($Mainnet) { 'main' } else { 'testnet4' }
[string[]]$NetFlag = if ($Mainnet) { @() } else { @('-testnet4') }

function Stop-Node {
  # Ask a running node to shut down cleanly (flushes the chain state), then force it if needed.
  $oldCli = Join-Path $Home_ 'bin\shbeeb-cli.exe'
  if ((Get-Process shbeebd -ErrorAction SilentlyContinue) -and (Test-Path $oldCli)) {
    $ErrorActionPreference = 'Continue'; & $oldCli @NetFlag stop 2>&1 | Out-Null; $ErrorActionPreference = 'Stop'
    for ($i = 0; $i -lt 60 -and (Get-Process shbeebd -ErrorAction SilentlyContinue); $i++) { Start-Sleep 1 }
  }
  Stop-ScheduledTask -TaskName $Task -ErrorAction SilentlyContinue
  Get-Process shbeebd -ErrorAction SilentlyContinue | Stop-Process -Force
  for ($i = 0; $i -lt 30 -and (Get-Process shbeebd -ErrorAction SilentlyContinue); $i++) { Start-Sleep 1 }
  Start-Sleep 2   # let Windows release the file lock
}
if ($Uninstall) {
  Unregister-ScheduledTask -TaskName $Task -Confirm:$false -ErrorAction SilentlyContinue; Stop-Node
  "Node task removed. Wallets and blocks are still in $Data"; exit 0
}

"==> Installing to $Home_"
foreach ($d in 'bin','miner','trainer','logs') { New-Item -ItemType Directory -Force (Join-Path $Home_ $d) | Out-Null }
New-Item -ItemType Directory -Force $Data | Out-Null
Stop-Node
Copy-Item (Join-Path $Here 'bin\*') (Join-Path $Home_ 'bin') -Force
Copy-Item (Join-Path $Here 'miner\*') (Join-Path $Home_ 'miner') -Force
if (Test-Path (Join-Path $Here 'trainer')) { Copy-Item (Join-Path $Here 'trainer\*') (Join-Path $Home_ 'trainer') -Force }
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
# Let other nodes connect in, so this node helps new ones find the network (every reachable node is a seed).
# The node also asks the router to open the port (PCP/NAT-PMP, on by default); Windows Firewall would still block it.
$Port = if ($Mainnet) { 9733 } else { 19733 }
$Rule = "Shbeeb node ($Net, TCP $Port)"
if (-not (Get-NetFirewallRule -DisplayName $Rule -ErrorAction SilentlyContinue)) {
  "==> Asking Windows to let other Shbeeb nodes connect in (TCP $Port); click Yes on the prompt"
  $cmd = "New-NetFirewallRule -DisplayName '$Rule' -Direction Inbound -Action Allow -Protocol TCP -LocalPort $Port -Program '$Exe' -Profile Any | Out-Null"
  try {
    Start-Process powershell -Verb RunAs -Wait -WindowStyle Hidden -ArgumentList '-NoProfile', '-Command', $cmd
  } catch { }
  if (Get-NetFirewallRule -DisplayName $Rule -ErrorAction SilentlyContinue) { "==> Firewall: other nodes can connect in on TCP $Port" }
  else { "==> Firewall not changed (the node still works; it just can't accept incoming connections)" }
}
$Action = New-ScheduledTaskAction -Execute $Exe
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name)
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit 0 -RestartCount 99 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName $Task -Action $Action -Trigger $Trigger -Settings $Settings -Force | Out-Null
Start-ScheduledTask -TaskName $Task
"==> Node started (starts again at every logon)"

$Cli = Join-Path $Home_ 'bin\shbeeb-cli.exe'
function Invoke-Shbeeb { & $Cli @NetFlag @args }
$ErrorActionPreference = 'Continue'   # the node takes a few seconds to start answering
for ($i = 0; $i -lt 90; $i++) { Invoke-Shbeeb getblockcount 2>&1 | Out-Null; if ($LASTEXITCODE -eq 0) { break }; Start-Sleep 1 }
# Use a loaded wallet, else load the first existing one, else create "main". Retry while the node finishes starting.
$Addr = $null
for ($i = 0; $i -lt 30 -and -not $Addr; $i++) {
  $loaded = Invoke-Shbeeb listwallets 2>$null | ConvertFrom-Json
  if ($LASTEXITCODE -eq 0 -and $loaded.Count -eq 0) {
    $onDisk = (Invoke-Shbeeb listwalletdir 2>$null | ConvertFrom-Json).wallets.name | Select-Object -First 1
    # load_on_startup: the node reopens the wallet by itself after restarts
    if ($onDisk) { Invoke-Shbeeb -named loadwallet "filename=$onDisk" load_on_startup=true 2>&1 | Out-Null }
    else { Invoke-Shbeeb -named createwallet wallet_name=main load_on_startup=true 2>&1 | Out-Null }
  }
  $Addr = Invoke-Shbeeb getnewaddress mining 2>$null
  if ($LASTEXITCODE -ne 0) { $Addr = $null; Start-Sleep 1 }
}
$py = (Get-Command python -ErrorAction SilentlyContinue).Source
""
"Node: $(Invoke-Shbeeb getblockcount) blocks, $(Invoke-Shbeeb getconnectioncount) peers"
"Your mining address: $Addr"
""
"To mine on your GPU (needs Python 3.10+ from python.org):"
"  NVIDIA:     python -m pip install -c `"$Home_\miner\constraints.txt`" numpy cupy-cuda12x"
"  AMD/Intel:  python -m pip install -c `"$Home_\miner\constraints.txt`" numpy pyopencl"
"  python `"$Home_\miner\gpu_miner.py`" $(if (-not $Mainnet) {'--testnet4 '})--address $Addr"
""
"To earn SHBC by training the network's AI model (needs about 11 SHBC: a 10 SHBC deposit you get back after good rounds, a 0.001 ticket and fees):"
"  python -m pip install -c `"$Home_\miner\constraints.txt`" numpy"
"  python `"$Home_\trainer\shbeeb_trainer.py`" $(if (-not $Mainnet) {'--testnet4'})"
"Check your balance:  `"$Cli`" $NetFlag getbalance"
