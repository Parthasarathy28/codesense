/**
 * CodeSense - Preload Script
 *
 * Bridges the secure renderer context with main-process capabilities.
 * Exposes a minimal, typed API via contextBridge — nothing more.
 */

const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('codeSenseAPI', {
  /**
   * Request the list of available screen capture sources from the main process.
   * @returns {Promise<Array<{id: string, name: string}>>}
   */
  getSources: () => ipcRenderer.invoke('get-sources'),

  /**
   * Notify the main process that an insight was received (for logging/notifications).
   * @param {object} insight - { type: string, text: string }
   */
  notifyInsight: (insight) => ipcRenderer.send('insight-received', insight),

  /**
   * Read environment config injected at build time or from .env
   * These are set via Electron's process.env and forwarded here safely.
   */
  getConfig: () => ({
    wsUrlDev: 'ws://localhost:8080/stream',
    wsUrlProd: process.env.CLOUD_RUN_WS_URL || null,
    env: process.env.NODE_ENV || 'development',
  }),
});
