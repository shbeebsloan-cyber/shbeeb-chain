Shbeeb Chain node + GPU miner
==============================
macOS:   open Terminal in this folder and run   ./install-mac.sh
Linux:   ./install-linux.sh   (add --low-memory on 1 GB servers)
Windows: right-click install-windows.ps1 > Run with PowerShell
         (or: powershell -ExecutionPolicy Bypass -File install-windows.ps1)

The installer runs the node in the background (it restarts at login), creates a wallet, and prints your
mining address and the exact command to start the GPU miner. It joins the test network by default.
Add a node to connect to with  --peer HOST:19733  (Mac)  or  -Peer HOST:19733  (Windows).
Remove the background service with --uninstall / -Uninstall; your wallet and blocks are kept.

Trainer: trainer/shbeeb_trainer.py earns SHBC by training the network's shared AI model (proof of training).
GPU miner engines: NVIDIA (CuPy + cuBLAS), any OpenCL GPU (AMD, Intel, Apple), or PyTorch.
More: SHBEEB.md in the source.
