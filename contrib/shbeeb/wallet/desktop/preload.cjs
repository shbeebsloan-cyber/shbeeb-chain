// Tells the wallet page it runs in the desktop app (it then defaults to the public Shbeeb Coin server).
const { contextBridge } = require('electron');
contextBridge.exposeInMainWorld('shbeebDesktop', { platform: process.platform, version: '0.1.0' });
