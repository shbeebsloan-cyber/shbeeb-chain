// Tells the wallet page it runs in the desktop app, and lets it ask for the SHBC keys of the node on this computer.
const { contextBridge, ipcRenderer } = require('electron');
contextBridge.exposeInMainWorld('shbeebDesktop', {
  platform: process.platform, version: '0.1.0',
  nodeWalletKey: (passphrase = null) => ipcRenderer.invoke('node-wallet-key', passphrase),
});
