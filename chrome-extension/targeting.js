// Rose browser targeting engine (Phase C).
// Injected into pages by background.js via chrome.scripting.executeScript,
// and loadable in Node (module.exports) for the accuracy harness tests.
// Pure scoring/resolution works on plain descriptors so it can be tested
// without a browser; DOM collection/click/drag use the live document.
(function (global) {
  "use strict";

  var INTERACTIVE_SELECTOR = [
    "a[href]",
    "button",
    "input",
    "textarea",
    "select",
    "[role='button']",
    "[role='link']",
    "[role='textbox']",
    "[role='tab']",
    "[role='slider']",
    "[role='checkbox']",
    "[role='menuitem']",
    "[role='option']",
    "[contenteditable='true']",
    "[contenteditable='']",
    "[draggable='true']",
  ].join(",");

  function norm(s) {
    return String(s == null ? "" : s).replace(/\s+/g, " ").trim().toLowerCase();
  }

  // Stable-ish element fingerprint: survives re-render if the same control
  // comes back with the same identity fields; changes if a different control
  // takes the ref's place.
  function fingerprint(desc) {
    var parts = [
      desc.tag || "",
      desc.role || "",
      norm(desc.ariaLabel),
      norm(desc.text).slice(0, 60),
      norm(desc.placeholder),
      norm(desc.name),
      desc.type || "",
      norm(desc.href).slice(0, 80),
    ];
    var raw = parts.join("|");
    var hash = 5381;
    for (var i = 0; i < raw.length; i++) {
      hash = ((hash << 5) + hash + raw.charCodeAt(i)) >>> 0;
    }
    return "fp" + hash.toString(36);
  }

  // Score one candidate descriptor against a query.
  // Exact accessible-name matches beat partial text; hidden/disabled
  // candidates are excluded outright (score -1).
  function scoreCandidate(desc, query) {
    if (!desc || desc.visible === false || desc.enabled === false) return -1;
    var q = norm(query);
    if (!q) return -1;
    var fields = [
      { value: norm(desc.ariaLabel), exact: 100, starts: 70, includes: 45 },
      { value: norm(desc.text), exact: 96, starts: 66, includes: 42 },
      { value: norm(desc.placeholder), exact: 92, starts: 64, includes: 40 },
      { value: norm(desc.title), exact: 88, starts: 60, includes: 38 },
      { value: norm(desc.value), exact: 84, starts: 56, includes: 34 },
      { value: norm(desc.name), exact: 80, starts: 52, includes: 30 },
      { value: norm(desc.id), exact: 78, starts: 50, includes: 28 },
    ];
    var best = 0;
    for (var i = 0; i < fields.length; i++) {
      var f = fields[i];
      if (!f.value) continue;
      var s = 0;
      if (f.value === q) s = f.exact;
      else if (f.value.indexOf(q) === 0) s = f.starts;
      else if (f.value.indexOf(q) !== -1) s = f.includes;
      else {
        // Token overlap: "upload video" vs "upload videos now".
        var qTokens = q.split(" ").filter(Boolean);
        var hits = qTokens.filter(function (t) { return f.value.indexOf(t) !== -1; }).length;
        if (qTokens.length > 1 && hits === qTokens.length) s = 36;
        else if (qTokens.length > 1 && hits >= Math.ceil(qTokens.length / 2)) s = 18;
      }
      if (s > best) best = s;
    }
    if (best === 0) return 0;
    if (desc.inViewport) best += 3;
    if (desc.inModal) best += 8; // modal content sits above (and blocks) the page behind it
    return best;
  }

  // Resolve a query against descriptors.
  // Returns {status:"ok"|"ambiguous"|"not_found", best, candidates:[{desc,score}]}
  // Ambiguous = two exact-grade candidates too close to call; the caller must
  // ask / use a ref instead of guessing (guessing is how wrong clicks happen).
  function resolveTarget(query, descriptors) {
    var scored = [];
    (descriptors || []).forEach(function (desc, idx) {
      var score = scoreCandidate(desc, query);
      if (score > 0) scored.push({ desc: desc, score: score, index: idx });
    });
    scored.sort(function (a, b) { return b.score - a.score || a.index - b.index; });
    var top = scored.slice(0, 5);
    if (!top.length) return { status: "not_found", best: null, candidates: [] };
    if (top.length > 1) {
      var a = top[0], b = top[1];
      var bothExactGrade = a.score >= 80 && b.score >= 80;
      if ((bothExactGrade && a.score - b.score <= 5) || a.score === b.score) {
        // Identical twins (same fingerprint) are still ambiguous for clicking:
        // either could be the intended one.
        return { status: "ambiguous", best: null, candidates: top };
      }
    }
    return { status: "ok", best: top[0], candidates: top };
  }

  // ---- DOM side -----------------------------------------------------------

  function isVisibleEl(el, win) {
    if (!el) return false;
    var style = win.getComputedStyle(el);
    if (!style || style.display === "none" || style.visibility === "hidden") return false;
    if (parseFloat(style.opacity || "1") === 0) return false;
    var rect = el.getBoundingClientRect();
    return rect.width > 1 && rect.height > 1;
  }

  function describeElement(el, win, framePath) {
    var rect = el.getBoundingClientRect();
    var text = "";
    try { text = (el.innerText || "").replace(/\s+/g, " ").trim().slice(0, 90); } catch (_e) {}
    var desc = {
      tag: (el.tagName || "").toLowerCase(),
      role: el.getAttribute("role") || (el.tagName || "").toLowerCase(),
      ariaLabel: (el.getAttribute("aria-label") || "").trim(),
      placeholder: (el.getAttribute("placeholder") || "").trim(),
      title: (el.getAttribute("title") || "").trim(),
      text: text,
      value: typeof el.value === "string" ? el.value.slice(0, 60) : "",
      name: el.getAttribute("name") || "",
      id: el.id || "",
      type: el.getAttribute("type") || "",
      href: el.getAttribute("href") || "",
      visible: isVisibleEl(el, win),
      enabled: !el.disabled && el.getAttribute("aria-disabled") !== "true",
      inViewport:
        rect.bottom > 0 && rect.right > 0 &&
        rect.top < (win.innerHeight || 0) && rect.left < (win.innerWidth || 0),
      inModal: Boolean(el.closest && el.closest("[role='dialog'],[aria-modal='true'],dialog")),
      frame: framePath || "",
      rect: {
        x: Math.round(rect.left), y: Math.round(rect.top),
        width: Math.round(rect.width), height: Math.round(rect.height),
      },
    };
    desc.label =
      desc.ariaLabel || desc.placeholder || desc.title || desc.text || desc.value || desc.name || "";
    desc.fingerprint = fingerprint(desc);
    return desc;
  }

  // Collect interactive elements from the main document, open shadow roots,
  // and same-origin iframes (cross-origin frames are skipped honestly).
  function collectElements(doc, win) {
    var out = [];
    function walk(root, framePath, depth) {
      if (!root || depth > 4) return;
      var nodes;
      try { nodes = Array.from(root.querySelectorAll(INTERACTIVE_SELECTOR)); }
      catch (_e) { return; }
      nodes.forEach(function (el) {
        if (el.closest && el.closest("#rose-agent-control-host")) return;
        out.push({ el: el, desc: describeElement(el, win, framePath) });
        if (el.shadowRoot) walk(el.shadowRoot, framePath + ">shadow", depth + 1);
      });
      // Shadow hosts that are not themselves interactive.
      try {
        Array.from(root.querySelectorAll("*")).forEach(function (el) {
          if (el.shadowRoot && nodes.indexOf(el) === -1) {
            walk(el.shadowRoot, framePath + ">shadow", depth + 1);
          }
        });
      } catch (_e) {}
      try {
        Array.from(root.querySelectorAll("iframe")).forEach(function (frame, i) {
          try {
            if (frame.contentDocument && frame.contentWindow) {
              walk(frame.contentDocument, framePath + ">iframe" + i, depth + 1);
            }
          } catch (_e) { /* cross-origin: cannot inspect */ }
        });
      } catch (_e) {}
    }
    walk(doc, "", 0);
    return out;
  }

  function centerOf(el) {
    var r = el.getBoundingClientRect();
    return { x: r.left + r.width / 2, y: r.top + r.height / 2, rect: r };
  }

  function dispatchPointer(el, type, x, y, win) {
    var init = {
      bubbles: true, cancelable: true, view: win,
      clientX: x, clientY: y, screenX: x, screenY: y,
      button: 0, buttons: type === "pointerup" || type === "mouseup" ? 0 : 1,
      pointerId: 1, pointerType: "mouse", isPrimary: true,
    };
    var ev;
    try {
      ev = type.indexOf("pointer") === 0 ? new win.PointerEvent(type, init) : new win.MouseEvent(type, init);
    } catch (_e) {
      ev = new win.MouseEvent(type, init);
    }
    el.dispatchEvent(ev);
  }

  // Click with real coordinates (canvas/slider handlers read clientX/Y;
  // the old code dispatched at 0,0).
  function clickElement(el, win) {
    el.scrollIntoView({ behavior: "instant", block: "center", inline: "center" });
    if (typeof el.focus === "function") { try { el.focus(); } catch (_e) {} }
    var c = centerOf(el);
    ["pointerdown", "mousedown", "pointerup", "mouseup"].forEach(function (t) {
      dispatchPointer(el, t, c.x, c.y, win);
    });
    el.click();
    return { x: Math.round(c.x), y: Math.round(c.y) };
  }

  // ---- Range sliders ------------------------------------------------------
  // A native <input type=range> thumb is moved by the browser's own input
  // pipeline, which only responds to TRUSTED input. Synthetic PointerEvent/
  // MouseEvent dispatched from script (isTrusted=false) never change the
  // value — that is why pointer-sequence drags left sliders untouched.
  // The reliable scripted path: compute the target value, set it through
  // the native value setter (so framework value trackers notice), and fire
  // bubbling input/change events, while still running the pointer sequence
  // so page listeners that watch the drag see a coherent gesture.

  function isRangeInput(el) {
    return Boolean(el) && (el.tagName || "").toLowerCase() === "input" &&
      String(el.type || el.getAttribute && el.getAttribute("type") || "").toLowerCase() === "range";
  }

  function rangeBounds(el) {
    var min = parseFloat(el.min);
    var max = parseFloat(el.max);
    var step = parseFloat(el.step);
    if (!isFinite(min)) min = 0;
    if (!isFinite(max) || max <= min) max = min + 100;
    if (!isFinite(step) || step <= 0) step = 1;
    return { min: min, max: max, step: step };
  }

  // Snap to the step grid anchored at min, clamp to [min, max], and trim
  // float noise (3.5000000001 -> 3.5).
  function snapRangeValue(value, bounds) {
    var v = Math.min(bounds.max, Math.max(bounds.min, value));
    v = bounds.min + Math.round((v - bounds.min) / bounds.step) * bounds.step;
    v = Math.min(bounds.max, Math.max(bounds.min, v));
    return Math.round(v * 1e10) / 1e10;
  }

  // Desired slider value from explicit value, a drop-target position, or a
  // pixel delta mapped onto the track. Pure math on plain numbers so the
  // Node harness can test it without a DOM.
  function rangeTargetValue(spec) {
    var bounds = { min: spec.min, max: spec.max, step: spec.step };
    var raw;
    if (spec.value != null && isFinite(Number(spec.value))) {
      raw = Number(spec.value);
    } else if (spec.fraction != null && isFinite(Number(spec.fraction))) {
      raw = spec.min + Math.min(1, Math.max(0, Number(spec.fraction))) * (spec.max - spec.min);
    } else {
      var span = spec.vertical ? spec.trackHeight : spec.trackWidth;
      var delta = spec.vertical ? -(Number(spec.dy) || 0) : (Number(spec.dx) || 0);
      var frac = span > 0 ? delta / span : 0;
      raw = spec.current + frac * (spec.max - spec.min);
    }
    return snapRangeValue(raw, bounds);
  }

  function setRangeValue(el, win, value) {
    // Native setter bypasses React/Vue value trackers that swallow plain
    // `el.value = x` assignments.
    var proto = win.HTMLInputElement && win.HTMLInputElement.prototype;
    var desc = proto && Object.getOwnPropertyDescriptor(proto, "value");
    if (desc && desc.set) desc.set.call(el, String(value));
    else el.value = String(value);
  }

  function fireValueEvent(el, win, type) {
    var ev;
    try { ev = new win.Event(type, { bubbles: true, cancelable: false }); }
    catch (_e) { ev = { type: type, bubbles: true }; }
    el.dispatchEvent(ev);
  }

  // Drag via a pointer sequence with intermediate steps (sliders and
  // sortable lists need the moves, not just down/up). Also fires HTML5
  // drag events when the source is draggable. Native range inputs get the
  // value-set treatment above, stepped so live readouts update mid-drag.
  function dragElement(el, win, opts) {
    opts = opts || {};
    el.scrollIntoView({ behavior: "instant", block: "center", inline: "center" });
    if (typeof el.focus === "function") { try { el.focus(); } catch (_e) {} }
    var rect = el.getBoundingClientRect();
    var range = isRangeInput(el);
    var bounds = range ? rangeBounds(el) : null;
    var valueBefore = range ? parseFloat(el.value) : null;
    var valueAfter = null;
    var vertical = range && rect.height > rect.width;
    if (range) {
      var spec = {
        min: bounds.min, max: bounds.max, step: bounds.step,
        current: isFinite(valueBefore) ? valueBefore : bounds.min,
        value: opts.value, dx: opts.dx, dy: opts.dy, vertical: vertical,
        trackWidth: rect.width, trackHeight: rect.height,
      };
      if (opts.toEl && opts.value == null) {
        var tc = centerOf(opts.toEl);
        spec.fraction = vertical
          ? 1 - (tc.y - rect.top) / Math.max(1, rect.height)
          : (tc.x - rect.left) / Math.max(1, rect.width);
      }
      valueAfter = rangeTargetValue(spec);
    }
    // Start on the thumb (where the value currently sits), not the track
    // centre, so the gesture reads like a real grab.
    var start = centerOf(el);
    if (range && bounds.max > bounds.min) {
      var fracNow = (spec.current - bounds.min) / (bounds.max - bounds.min);
      if (vertical) start.y = rect.bottom - fracNow * rect.height;
      else start.x = rect.left + fracNow * rect.width;
    }
    var endX = start.x + (Number(opts.dx) || 0);
    var endY = start.y + (Number(opts.dy) || 0);
    if (opts.toEl) {
      var t = centerOf(opts.toEl);
      endX = t.x; endY = t.y;
    }
    if (range && opts.value != null && bounds.max > bounds.min) {
      var fracEnd = (valueAfter - bounds.min) / (bounds.max - bounds.min);
      if (vertical) { endY = rect.bottom - fracEnd * rect.height; endX = start.x; }
      else { endX = rect.left + fracEnd * rect.width; endY = start.y; }
    }
    var steps = Math.max(5, Math.min(30, Number(opts.steps) || 12));
    dispatchPointer(el, "pointerover", start.x, start.y, win);
    dispatchPointer(el, "mouseover", start.x, start.y, win);
    dispatchPointer(el, "pointerdown", start.x, start.y, win);
    dispatchPointer(el, "mousedown", start.x, start.y, win);
    try { if (el.setPointerCapture) el.setPointerCapture(1); } catch (_e) {}
    var dataTransfer = null;
    if (el.draggable) {
      try {
        dataTransfer = new win.DataTransfer();
        el.dispatchEvent(new win.DragEvent("dragstart", {
          bubbles: true, cancelable: true, clientX: start.x, clientY: start.y, dataTransfer: dataTransfer,
        }));
      } catch (_e) {}
    }
    var doc = el.ownerDocument || win.document;
    for (var i = 1; i <= steps; i++) {
      var x = start.x + ((endX - start.x) * i) / steps;
      var y = start.y + ((endY - start.y) * i) / steps;
      dispatchPointer(el, "pointermove", x, y, win);
      dispatchPointer(el, "mousemove", x, y, win);
      // Many drag libraries listen on document/window once the drag starts.
      if (doc) {
        dispatchPointer(doc, "pointermove", x, y, win);
        dispatchPointer(doc, "mousemove", x, y, win);
      }
      if (range) {
        var mid = snapRangeValue(
          spec.current + ((valueAfter - spec.current) * i) / steps, bounds);
        if (String(mid) !== String(el.value)) {
          setRangeValue(el, win, mid);
          fireValueEvent(el, win, "input");
        }
      }
      if (dataTransfer && opts.toEl) {
        try {
          opts.toEl.dispatchEvent(new win.DragEvent("dragover", {
            bubbles: true, cancelable: true, clientX: x, clientY: y, dataTransfer: dataTransfer,
          }));
        } catch (_e) {}
      }
    }
    if (dataTransfer && opts.toEl) {
      try {
        opts.toEl.dispatchEvent(new win.DragEvent("drop", {
          bubbles: true, cancelable: true, clientX: endX, clientY: endY, dataTransfer: dataTransfer,
        }));
        el.dispatchEvent(new win.DragEvent("dragend", {
          bubbles: true, cancelable: true, clientX: endX, clientY: endY, dataTransfer: dataTransfer,
        }));
      } catch (_e) {}
    }
    dispatchPointer(el, "pointerup", endX, endY, win);
    dispatchPointer(el, "mouseup", endX, endY, win);
    if (doc) {
      dispatchPointer(doc, "pointerup", endX, endY, win);
      dispatchPointer(doc, "mouseup", endX, endY, win);
    }
    try { if (el.releasePointerCapture) el.releasePointerCapture(1); } catch (_e) {}
    var result = {
      from: { x: Math.round(start.x), y: Math.round(start.y) },
      to: { x: Math.round(endX), y: Math.round(endY) },
      steps: steps,
    };
    if (range) {
      if (String(valueAfter) !== String(el.value)) {
        setRangeValue(el, win, valueAfter);
        fireValueEvent(el, win, "input");
      }
      fireValueEvent(el, win, "change");
      result.slider = true;
      result.valueBefore = valueBefore;
      result.valueAfter = parseFloat(el.value);
    }
    return result;
  }

  function pageState(doc, win) {
    var active = doc.activeElement;
    return {
      url: win.location.href,
      title: doc.title,
      activeLabel: active
        ? (active.getAttribute && (active.getAttribute("aria-label") || active.id || active.tagName)) || ""
        : "",
      textLength: doc.body ? (doc.body.innerText || "").length : 0,
      dialogCount: doc.querySelectorAll("[role='dialog'],[aria-modal='true'],dialog[open]").length,
    };
  }

  function verifyChange(before, after) {
    if (!before || !after) return { changed: false, signals: [] };
    var signals = [];
    if (before.url !== after.url) signals.push("url");
    if (before.title !== after.title) signals.push("title");
    if (before.activeLabel !== after.activeLabel) signals.push("focus");
    if (Math.abs(before.textLength - after.textLength) > 2) signals.push("dom-text");
    if (before.dialogCount !== after.dialogCount) signals.push("dialog");
    return { changed: signals.length > 0, signals: signals };
  }

  var api = {
    INTERACTIVE_SELECTOR: INTERACTIVE_SELECTOR,
    norm: norm,
    fingerprint: fingerprint,
    scoreCandidate: scoreCandidate,
    resolveTarget: resolveTarget,
    describeElement: describeElement,
    collectElements: collectElements,
    clickElement: clickElement,
    dragElement: dragElement,
    isRangeInput: isRangeInput,
    rangeTargetValue: rangeTargetValue,
    snapRangeValue: snapRangeValue,
    pageState: pageState,
    verifyChange: verifyChange,
  };

  global.__roseTargeting = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
