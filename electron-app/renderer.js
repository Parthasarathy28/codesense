/**
 * CodeSense - Renderer Process (Overlay UI Logic)
 *
 * Orchestrates the floating insight card:
 *  - Generates a unique session ID
 *  - Starts screen capture via capture.js
 *  - Renders insight cards with slide-in animations
 *  - Auto-dismisses cards after 8 seconds
 *  - Updates the "watching" status dot
 */

'use strict';

import { startCapture, stopCapture } from './capture.js';

// ─── Session ID ───────────────────────────────────────────────────────────────

/**
 * Generate a simple unique session identifier.
 * Format: cs-<timestamp>-<random hex>
 */
function generateSessionId() {
  const ts = Date.now().toString(36);
  const rand = Math.random().toString(16).substring(2, 8);
  return `cs-${ts}-${rand}`;
}

const SESSION_ID = generateSessionId();
console.log(`[renderer] Session: ${SESSION_ID}`);

// ─── DOM References ───────────────────────────────────────────────────────────

const statusDot = document.getElementById('status-dot');
const insightCard = document.getElementById('insight-card');
const insightType = document.getElementById('insight-type');
const insightText = document.getElementById('insight-text');
const insightCaption = document.getElementById('insight-caption');

// ─── Insight Display ──────────────────────────────────────────────────────────

let dismissTimer = null;

// Maps insight type tags to CSS classes for colour coding
const TYPE_CLASSES = {
  BUG:         'type-bug',
  SECURITY:    'type-security',
  PERFORMANCE: 'type-performance',
  SUGGESTION:  'type-suggestion',
};

/**
 * Show an insight card with a slide-in animation.
 * Automatically dismisses after 8 seconds.
 *
 * @param {{ type: string, text: string, session_id: string }} insight
 */
function showInsight(insight) {
  // Parse the [TYPE] prefix emitted by the agent
  const match = insight.text.match(/^\[(\w+)\]\s*/);
  const tag = match ? match[1].toUpperCase() : 'INFO';
  const body = match ? insight.text.slice(match[0].length) : insight.text;

  // Clear any previous dismiss timer
  if (dismissTimer) {
    clearTimeout(dismissTimer);
    dismissTimer = null;
  }

  // Update DOM content
  insightType.textContent = tag;
  insightText.textContent = body;

  // Remove all previous type colour classes and apply the new one
  insightCard.classList.remove(...Object.values(TYPE_CLASSES));
  insightCard.classList.add(TYPE_CLASSES[tag] || 'type-suggestion');

  // Trigger slide-in: remove the class, force reflow, re-add
  insightCard.classList.remove('slide-in', 'visible');
  void insightCard.offsetWidth; // force reflow
  insightCard.classList.add('slide-in', 'visible');

  // Optionally show a TTS caption (voice output placeholder)
  if (insightCaption) {
    insightCaption.textContent = body;
    insightCaption.classList.add('visible');
  }

  // Auto-dismiss after 8 seconds
  dismissTimer = setTimeout(dismissInsight, 8000);
}

/** Slide the card out and hide it */
function dismissInsight() {
  insightCard.classList.remove('visible');
  insightCard.classList.add('slide-out');
  if (insightCaption) insightCaption.classList.remove('visible');
  setTimeout(() => {
    insightCard.classList.remove('slide-out');
  }, 400); // matches CSS transition duration
}

// ─── Status Dot ───────────────────────────────────────────────────────────────

function setStatus(status) {
  statusDot.classList.remove('connected', 'disconnected');
  statusDot.classList.add(status);
  statusDot.title = status === 'connected' ? 'CodeSense is watching' : 'CodeSense disconnected';
}

// ─── Boot ─────────────────────────────────────────────────────────────────────

setStatus('disconnected');

// Small delay to let the DOM settle before starting capture
window.addEventListener('DOMContentLoaded', async () => {
  await startCapture(
    SESSION_ID,
    (insight) => showInsight(insight),   // called when backend sends an insight
    (status) => setStatus(status),        // called on ws connect/disconnect
  );
});

// Graceful shutdown when the window is closed
window.addEventListener('beforeunload', () => {
  stopCapture();
});
