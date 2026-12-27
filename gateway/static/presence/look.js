/* ===========================================================================
   Presence look helpers: size, opacity, captions and on-screen placement.

   Pure functions only (no DOM, no canvas) so the renderer and the node test
   suite share one definition. Loaded before app.js; exposes window.PresenceLook
   in the page and module.exports under node.
   =========================================================================== */

(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  else root.PresenceLook = api;
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  const SCALE_MIN = 0.6;
  const SCALE_MAX = 1.6;
  //: Click-through sizes for the quick button: compact, default, large.
  const SCALE_STEPS = [0.8, 1, 1.25];
  const OPACITY_MIN = 0.3;
  const OPACITY_MAX = 1;
  const DEFAULTS = { scale: 1, opacity: 1, captions: true };

  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
  const round2 = (v) => Math.round(v * 100) / 100;

  function toNumber(value, lo, hi) {
    if (value === null || value === undefined || value === "" || typeof value === "boolean") return null;
    const n = typeof value === "number" ? value : Number(String(value).trim());
    if (!Number.isFinite(n)) return null;
    return round2(clamp(n, lo, hi));
  }

  function toCaptions(value) {
    if (typeof value === "boolean") return value;
    if (value === 0 || value === "0" || value === "off" || value === "false" || value === "no") return false;
    if (value === 1 || value === "1" || value === "on" || value === "true" || value === "yes") return true;
    return null;
  }

  /** Merge a partial look over a base, clamping numbers and keeping booleans honest. */
  function sanitizePrefs(raw, base) {
    const fallback = sanitizeDefaults(base);
    const out = { scale: fallback.scale, opacity: fallback.opacity, captions: fallback.captions };
    if (!raw || typeof raw !== "object") return out;
    const scale = toNumber(raw.scale, SCALE_MIN, SCALE_MAX);
    if (scale !== null) out.scale = scale;
    const opacity = toNumber(raw.opacity, OPACITY_MIN, OPACITY_MAX);
    if (opacity !== null) out.opacity = opacity;
    const captions = toCaptions(raw.captions);
    if (captions !== null) out.captions = captions;
    return out;
  }

  function sanitizeDefaults(base) {
    const out = { scale: DEFAULTS.scale, opacity: DEFAULTS.opacity, captions: DEFAULTS.captions };
    if (!base || typeof base !== "object") return out;
    const scale = toNumber(base.scale, SCALE_MIN, SCALE_MAX);
    if (scale !== null) out.scale = scale;
    const opacity = toNumber(base.opacity, OPACITY_MIN, OPACITY_MAX);
    if (opacity !== null) out.opacity = opacity;
    const captions = toCaptions(base.captions);
    if (captions !== null) out.captions = captions;
    return out;
  }

  /** Read look overrides from a page URL (?scale=1.2&opacity=0.8&captions=0). */
  function prefsFromQuery(params) {
    const out = {};
    if (!params || typeof params.get !== "function") return out;
    const scale = toNumber(params.get("scale"), SCALE_MIN, SCALE_MAX);
    if (scale !== null) out.scale = scale;
    const opacity = toNumber(params.get("opacity"), OPACITY_MIN, OPACITY_MAX);
    if (opacity !== null) out.opacity = opacity;
    const captions = toCaptions(params.get("captions"));
    if (captions !== null) out.captions = captions;
    return out;
  }

  /** Step the size through compact -> default -> large -> compact. */
  function cycleScale(current, direction) {
    const dir = direction === -1 ? -1 : 1;
    const value = toNumber(current, SCALE_MIN, SCALE_MAX);
    const now = value === null ? DEFAULTS.scale : value;
    let index = 0;
    let best = Infinity;
    for (let i = 0; i < SCALE_STEPS.length; i += 1) {
      const distance = Math.abs(SCALE_STEPS[i] - now);
      if (distance < best) {
        best = distance;
        index = i;
      }
    }
    return SCALE_STEPS[(index + dir + SCALE_STEPS.length) % SCALE_STEPS.length];
  }

  /**
   * Where the subtitle bubble goes so it never covers the character and never
   * leaves the viewport: above the character when there is room, below when the
   * character is docked at the top, clamped to stay on screen.
   */
  function bubblePlacement(charX, charY, charR, size, viewW, viewH, gap) {
    const pad = 8;
    const spacing = gap === undefined ? 12 : gap;
    const w = Math.max(0, Number(size && size[0]) || 0);
    const h = Math.max(0, Number(size && size[1]) || 0);
    const above = charY - charR * 1.9 - h - spacing;
    const below = charY + charR * 1.9 + spacing;
    const maxX = Math.max(pad, viewW - w - pad);
    const maxY = Math.max(pad, viewH - h - pad);
    let placement = "above";
    let y = above;
    if (above < pad) {
      if (below + h <= viewH - pad) {
        placement = "below";
        y = below;
      } else {
        // Neither side fits: take the roomier side and clamp inside the screen.
        const roomAbove = charY - charR * 1.9 - pad;
        const roomBelow = viewH - pad - (charY + charR * 1.9);
        placement = roomBelow >= roomAbove ? "below" : "above";
        y = placement === "below" ? Math.max(below, pad) : above;
      }
    }
    return {
      x: Math.round(clamp(charX - w / 2, pad, maxX)),
      y: Math.round(clamp(y, pad, maxY)),
      placement,
    };
  }

  /**
   * Button centres for the two quick controls, laid on the character's upper
   * shoulders. They stay inside the shell's hit circle (1.35 r) so the buttons
   * are clickable even while the overlay is click-through everywhere else.
   */
  function quickPositions(charX, charY, charR) {
    const reach = charR * 0.95;
    const half = Math.sqrt(Math.max(0, 1 - 0.5 * 0.5)); // cos(30deg)
    const dy = -charR * 0.42;
    return [
      { x: Math.round(charX - reach * half), y: Math.round(charY + dy) },
      { x: Math.round(charX + reach * half), y: Math.round(charY + dy) },
    ];
  }

  /** Largest button radius that still stays inside the shell's hit circle. */
  function quickHitRadius(charR) {
    return Math.max(0, charR * 1.35 - Math.hypot(charR * 0.95 * Math.sqrt(0.75), charR * 0.42));
  }

  return {
    DEFAULTS,
    SCALE_MIN,
    SCALE_MAX,
    SCALE_STEPS,
    OPACITY_MIN,
    OPACITY_MAX,
    sanitizePrefs,
    prefsFromQuery,
    cycleScale,
    bubblePlacement,
    quickPositions,
    quickHitRadius,
  };
});
