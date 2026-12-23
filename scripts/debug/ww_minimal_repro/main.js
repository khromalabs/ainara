const { app, BrowserWindow, ipcMain } = require('electron');
const path = require('path');
let win;
app.whenReady().then(() => {
    win = new BrowserWindow({
        width: 500, height: 300,
        webPreferences: { nodeIntegration: true, contextIsolation: false }
    });
    win.loadFile(path.join(__dirname, 'index.html'));
});
