/**
 * CodeSense - Electron Main Process
 *
 * Creates a frameless, always-on-top, transparent overlay window that
 * floats in the bottom-right corner of the screen. The window is
 * click-through so it never interrupts the developer's workflow.
 */

const { app, BrowserWindow, ipcMain, screen, desktopCapturer } = require('electron');
const path = require('path');

// Overlay window dimensions
const OVERLAY_WIDTH = 400;
const OVERLAY_HEIGHT = 120;
const OVERLAY_MARGIN = 20; // px from screen edge

let overlayWindow = null;

/**
 * Creates the floating overlay window.
 * - Frameless and transparent so it blends into the desktop
 * - Always on top so it's visible over any app
 * - Click-through (ignoreMouseEvents) so focus never leaves the editor
 */
function createOverlayWindow() {
  const { width, height } = screen.getPrimaryDisplay().workAreaSize;

  overlayWindow = new BrowserWindow({
    width: OVERLAY_WIDTH,
    height: OVERLAY_HEIGHT,
    x: width - OVERLAY_WIDTH - OVERLAY_MARGIN,
    y: height - OVERLAY_HEIGHT - OVERLAY_MARGIN,
    frame: false,           // No window chrome
    transparent: true,      // Transparent background
    alwaysOnTop: true,      // Always visible above other windows
    skipTaskbar: true,      // Don't show in taskbar
    resizable: false,
    focusable: false,       // Never steal focus from editor
    hasShadow: false,
    type: 'panel',          // macOS: panel windows float above full-screen apps
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      // Allow the renderer to access desktopCapturer via preload
    },
  });

  // Make the window click-through at the OS level
  overlayWindow.setIgnoreMouseEvents(true, { forward: true });

  overlayWindow.loadFile(path.join(__dirname, 'index.html'));

  // On macOS, ensure the window stays above full-screen apps
  overlayWindow.setAlwaysOnTop(true, 'screen-saver');

  overlayWindow.on('closed', () => {
    overlayWindow = null;
  });

  // Open DevTools in development for debugging (comment out for production)
  // overlayWindow.webContents.openDevTools({ mode: 'detach' });
}

/**
 * IPC handler: renderer requests available screen sources for capture.
 * We pass these back so capture.js can select the primary display.
 */
ipcMain.handle('get-sources', async () => {
  const sources = await desktopCapturer.getSources({
    types: ['screen'],
    thumbnailSize: { width: 0, height: 0 }, // No thumbnail needed, saves memory
  });
  // Return only id and name — renderer will pick the primary screen
  return sources.map((s) => ({ id: s.id, name: s.name }));
});

/**
 * IPC handler: renderer signals that an insight was received from the backend.
 * We log it for debugging and could trigger native notifications here.
 */
ipcMain.on('insight-received', (_event, { type, text }) => {
  const preview = text.substring(0, 50);
  console.log(`[CodeSense] ${type}: ${preview}${text.length > 50 ? '...' : ''}`);
});

// App lifecycle
app.whenReady().then(() => {
  createOverlayWindow();

  app.on('activate', () => {
    // macOS: re-create window if dock icon is clicked and no windows are open
    if (BrowserWindow.getAllWindows().length === 0) {
      createOverlayWindow();
    }
  });
});

app.on('window-all-closed', () => {
  // On macOS, apps typically stay open even with no windows
  if (process.platform !== 'darwin') {
    app.quit();
  }
});

// Prevent the app from being garbage-collected on macOS
app.on('before-quit', () => {
  if (overlayWindow) {
    overlayWindow.destroy();
  }
});
