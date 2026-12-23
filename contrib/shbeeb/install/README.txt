Shbeeb Chain node + GPU miner
==============================
macOS:   open Terminal in this folder and run   ./install-mac.sh
Linux:   ./install-linux.sh   (add --low-memory on 1 GB servers)
Windows: right-click install-windows.ps1 > Run with PowerShell
         (or: powershell -ExecutionPolicy Bypass -File install-windows.ps1)

The installer runs the node in the background (it restarts at login), creates a wallet, and prints your
mining address and the exact command to start the GPU miner. It joins the Shbeeb main network (launched 7 Dec 2026); add --testnet (Mac/Linux) or -Testnet (Windows)
for the test network. It finds the network by itself through the seed node at 16.58.177.144.
Add a node to connect to with  --peer HOST:9733  (Mac/Linux)  or  -Peer HOST:9733  (Windows).
Remove the background service with --uninstall / -Uninstall; your wallet and blocks are kept.

Trainer: trainer/shbeeb_trainer.py earns SHBC by training the network's shared AI model (proof of training).
The node downloads the training text and models from other nodes by itself; no server or open port needed.
Training files can take tens of GB. The node stops downloading them while the disk has less than 10 GB free
(trainingminfreemb=10240). To cap them at a size of your own, add a line such as  trainingmaxmb=20000  (MiB) at
the end of shbeeb.conf and restart the node.
`shbeeb-cli listtrainingfiles` shows their disk use and why downloads are waiting, if they are.
GPU miner engines: NVIDIA (CuPy + cuBLAS), any OpenCL GPU (AMD, Intel, Apple), or PyTorch.
More: SHBEEB.md in the source.
