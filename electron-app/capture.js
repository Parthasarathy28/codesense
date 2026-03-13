/**
 * CodeSense - Screen Capture + Frame Diff Engine
 *
 * Responsibilities:
 *  1. Obtain a screen capture MediaStream via Electron desktopCapturer
 *  2. Extract frames at 2fps using an offscreen <canvas>
 *  3. Frame-diff: sample 1000 random pixels; only forward frames that
 *     changed by >5% (avoids flooding the backend when screen is static)
 *  4. Encode changed frames as base64 JPEG (60% quality)
 *  5. Send frames over a WebSocket connection; auto-reconnect with
 *     exponential backoff when the connection drops
 *
 * This module runs entirely in the renderer process (no Node.js APIs needed).
 * It reads config and calls IPC helpers via window.codeSenseAPI (preload bridge).
 */

'use strict';

// ─── Constants ───────────────────────────────────────────────────────────────

const FRAMES_PER_SECOND = 2;
const FRAME_INTERVAL_MS = 1000 / FRAMES_PER_SECOND;

const JPEG_QUALITY = 0.6;         // 60% — good balance of detail vs bandwidth
const DIFF_THRESHOLD = 0.05;      // 5% pixel change to trigger a send
const DIFF_SAMPLE_COUNT = 1000;   // number of random pixels to compare

const WS_RECONNECT_BASE_MS = 1000;  // initial reconnect delay
const WS_RECONNECT_MAX_MS = 30000; // cap reconnect delay at 30s

// ─── Module State ─────────────────────────────────────────────────────────────

let ws = null;               // Active WebSocket instance
let wsConnected = false;     // True only when ws.readyState === OPEN
let reconnectDelay = WS_RECONNECT_BASE_MS;
let reconnectTimer = null;

let captureStream = null;    // MediaStream from desktopCapturer
let videoEl = null;          // Hidden <video> element that plays the stream
let captureCanvas = null;    // Offscreen canvas for frame extraction
let captureCtx = null;       // 2D context of captureCanvas

let prevPixelData = null;    // Uint8ClampedArray of the last sent frame
let captureInterval = null;  // setInterval handle for frame extraction

let sessionId = null;        // Unique session ID generated on start

// ─── Public API ───────────────────────────────────────────────────────────────

/**
 * Start capturing the screen and streaming to the backend.
 * Called once by renderer.js after the UI is ready.
 *
 * @param {string} sid - Session ID to tag every WebSocket message with
 * @param {function} onInsight - Callback invoked with insight objects from backend
 * @param {function} onStatusChange - Callback invoked with 'connected'|'disconnected'
 */
async function startCapture(sid, onInsight, onStatusChange) {
  sessionId = sid;

  // Set up offscreen canvas (dimensions set after stream is ready)
  captureCanvas = document.createElement('canvas');
  captureCtx = captureCanvas.getContext('2d');

  // Create hidden video element to render the capture stream
  videoEl = document.createElement('video');
  videoEl.muted = true;
  videoEl.style.display = 'none';
  document.body.appendChild(videoEl);

  // Connect to backend WebSocket
  connectWebSocket(onInsight, onStatusChange);

  // Get screen sources and start the media stream
  await initMediaStream();
}

/**
 * Stop all capture activity and close the WebSocket gracefully.
 */
function stopCapture() {
  if (captureInterval) {
    clearInterval(captureInterval);
    captureInterval = null;
  }
  if (captureStream) {
    captureStream.getTracks().forEach((t) => t.stop());
    captureStream = null;
  }
  if (ws) {
    ws.close(1000, 'User stopped capture');
    ws = null;
  }
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }
}

// ─── WebSocket ────────────────────────────────────────────────────────────────

/**
 * Open a WebSocket connection to the backend.
 * Uses dev URL in development, prod URL otherwise.
 */
function connectWebSocket(onInsight, onStatusChange) {
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }

  const config = window.codeSenseAPI.getConfig();
  const url =
    config.env === 'production' && config.wsUrlProd
      ? config.wsUrlProd
      : config.wsUrlDev;

  console.log(`[capture] Connecting to WebSocket: ${url}`);

  try {
    ws = new WebSocket(url);
  } catch (err) {
    console.error('[capture] WebSocket construction failed:', err);
    scheduleReconnect(onInsight, onStatusChange);
    return;
  }

  ws.onopen = () => {
    console.log('[capture] WebSocket connected');
    wsConnected = true;
    reconnectDelay = WS_RECONNECT_BASE_MS; // reset backoff on successful connect
    onStatusChange('connected');
  };

  ws.onmessage = (event) => {
    // Backend sends JSON insight objects: { type, text, session_id }
    try {
      const msg = JSON.parse(event.data);
      if (msg.text && msg.text.trim().length > 0) {
        console.log(`[capture] Insight [${msg.type}]: ${msg.text.substring(0, 50)}`);
        onInsight(msg);
        // Notify main process for native logging / future native notifications
        window.codeSenseAPI.notifyInsight({ type: msg.type, text: msg.text });
      }
    } catch (e) {
      console.warn('[capture] Could not parse server message:', event.data);
    }
  };

  ws.onerror = (err) => {
    console.warn('[capture] WebSocket error:', err.message || err);
  };

  ws.onclose = (event) => {
    wsConnected = false;
    onStatusChange('disconnected');
    console.log(`[capture] WebSocket closed (code=${event.code}). Reconnecting...`);
    scheduleReconnect(onInsight, onStatusChange);
  };
}

/** Exponential-backoff reconnect scheduler */
function scheduleReconnect(onInsight, onStatusChange) {
  if (reconnectTimer) return; // already scheduled
  console.log(`[capture] Reconnect in ${reconnectDelay}ms`);
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    connectWebSocket(onInsight, onStatusChange);
  }, reconnectDelay);
  // Double the delay, capped at max
  reconnectDelay = Math.min(reconnectDelay * 2, WS_RECONNECT_MAX_MS);
}

// ─── Media Stream ─────────────────────────────────────────────────────────────

/**
 * Request screen sources from main process, pick the primary display,
 * and start a getUserMedia stream to feed the hidden video element.
 */
async function initMediaStream() {
  const sources = await window.codeSenseAPI.getSources();

  // Prefer a source whose name indicates "screen" or "display" (primary screen)
  const primarySource =
    sources.find((s) => /screen\s*\d*$/i.test(s.name)) ||
    sources.find((s) => /entire screen/i.test(s.name)) ||
    sources[0];

  if (!primarySource) {
    console.error('[capture] No screen source found');
    return;
  }

  console.log(`[capture] Using source: ${primarySource.name} (${primarySource.id})`);

  try {
    captureStream = await navigator.mediaDevices.getUserMedia({
      audio: false,
      video: {
        mandatory: {
          chromeMediaSource: 'desktop',
          chromeMediaSourceId: primarySource.id,
          // Capture at a modest resolution to keep base64 payload small
          maxWidth: 1280,
          maxHeight: 720,
          maxFrameRate: FRAMES_PER_SECOND,
        },
      },
    });
  } catch (err) {
    console.error('[capture] getUserMedia failed:', err);
    return;
  }

  videoEl.srcObject = captureStream;
  await videoEl.play();

  // Set canvas to match the video track dimensions
  const track = captureStream.getVideoTracks()[0];
  const settings = track.getSettings();
  captureCanvas.width = settings.width || 1280;
  captureCanvas.height = settings.height || 720;

  console.log(`[capture] Canvas: ${captureCanvas.width}x${captureCanvas.height}`);

  // Start the periodic frame extraction loop
  captureInterval = setInterval(extractAndSendFrame, FRAME_INTERVAL_MS);
}

// ─── Frame Extraction + Diff ──────────────────────────────────────────────────

/**
 * Core capture tick: draw current video frame to canvas, compute pixel diff
 * against previous frame, and send if meaningful change detected.
 */
function extractAndSendFrame() {
  // Don't buffer frames if there's no connection — wait until reconnected
  if (!wsConnected || !videoEl || videoEl.readyState < 2) return;

  // Draw the current video frame onto the offscreen canvas
  captureCtx.drawImage(videoEl, 0, 0, captureCanvas.width, captureCanvas.height);

  // Get raw pixel data (RGBA, 4 bytes per pixel)
  let imageData;
  try {
    imageData = captureCtx.getImageData(0, 0, captureCanvas.width, captureCanvas.height);
  } catch (err) {
    // getImageData can throw if canvas is tainted
    console.warn('[capture] getImageData error:', err.message);
    return;
  }

  const currentPixels = imageData.data;

  // On the very first frame there is nothing to compare against — just store it
  if (!prevPixelData) {
    prevPixelData = new Uint8ClampedArray(currentPixels);
    sendFrame(); // always send the first frame to establish context
    return;
  }

  // Compute frame diff score over random pixel samples
  const diffScore = computeFrameDiff(currentPixels, prevPixelData, captureCanvas.width, captureCanvas.height);

  if (diffScore > DIFF_THRESHOLD) {
    prevPixelData = new Uint8ClampedArray(currentPixels);
    sendFrame();
  }
}

/**
 * Sample DIFF_SAMPLE_COUNT random pixels and compute the normalised mean
 * absolute difference across R, G, B channels.
 *
 * @returns {number} 0.0 (identical) – 1.0 (completely different)
 */
function computeFrameDiff(current, previous, width, height) {
  const totalPixels = width * height;
  let totalDiff = 0;

  for (let i = 0; i < DIFF_SAMPLE_COUNT; i++) {
    // Pick a random pixel index
    const pixelIdx = Math.floor(Math.random() * totalPixels) * 4; // *4 for RGBA
    const rDiff = Math.abs(current[pixelIdx]     - previous[pixelIdx]);
    const gDiff = Math.abs(current[pixelIdx + 1] - previous[pixelIdx + 1]);
    const bDiff = Math.abs(current[pixelIdx + 2] - previous[pixelIdx + 2]);
    // Average RGB diff for this pixel, normalised to [0,1]
    totalDiff += (rDiff + gDiff + bDiff) / (3 * 255);
  }

  return totalDiff / DIFF_SAMPLE_COUNT;
}

/**
 * Encode the current canvas content as a base64 JPEG and send it to
 * the backend over the active WebSocket connection.
 */
function sendFrame() {
  if (!wsConnected || !ws || ws.readyState !== WebSocket.OPEN) return;

  // toDataURL returns "data:image/jpeg;base64,<data>" — we strip the prefix
  const dataUrl = captureCanvas.toDataURL('image/jpeg', JPEG_QUALITY);
  const base64 = dataUrl.split(',')[1];

  const message = JSON.stringify({
    session_id: sessionId,
    frame: base64,
    timestamp: Date.now(),
    width: captureCanvas.width,
    height: captureCanvas.height,
  });

  try {
    ws.send(message);
  } catch (err) {
    console.warn('[capture] ws.send failed:', err.message);
  }
}

// Export for use in renderer.js (loaded as a module via <script type="module">)
export { startCapture, stopCapture };
