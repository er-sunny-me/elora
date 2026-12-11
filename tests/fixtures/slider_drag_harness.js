// Slider drag harness: fake range input + event capture, run against the
// real chrome-extension/targeting.js dragElement. A native range thumb
// ignores synthetic pointer events, so this proves the value-set path
// (native setter + input/change) actually moves the slider.
// Prints JSON: {cases:[{name, ok, detail}], passed, total}
"use strict";
const T = require("../../chrome-extension/targeting.js");

function fakeWin() {
  function Ev(type, init) { Object.assign(this, init || {}); this.type = type; }
  return {
    PointerEvent: Ev, MouseEvent: Ev, Event: Ev, DragEvent: Ev,
    DataTransfer: function () {},
    HTMLInputElement: function () {},
    innerWidth: 1280, innerHeight: 800,
    getComputedStyle: () => ({ display: "block", visibility: "visible", opacity: "1" }),
  };
}

function fakeRange(win, over) {
  const events = [];
  const el = Object.assign({
    tagName: "INPUT", type: "range", min: "0", max: "5", step: "0.5",
    value: "0", draggable: false, disabled: false,
    ownerDocument: null,
    getAttribute: (n) => (n === "type" ? "range" : ""),
    getBoundingClientRect: () => ({ left: 100, top: 200, right: 300, bottom: 220, width: 200, height: 20 }),
    scrollIntoView() {}, focus() {},
    dispatchEvent(ev) { events.push(ev.type); return true; },
  }, over || {});
  el.ownerDocument = {
    dispatchEvent(ev) { events.push("doc:" + ev.type); return true; },
  };
  return { el, events };
}

const cases = [];
function check(name, fn) {
  try { cases.push({ name, ok: Boolean(fn()), detail: "" }); }
  catch (e) { cases.push({ name, ok: false, detail: String(e && e.message || e) }); }
}

// 1. Exact value (the heroku horizontal_slider case: 0..5 step 0.5 -> 3.5)
check("exact value 3.5", () => {
  const win = fakeWin(); const { el, events } = fakeRange(win);
  const r = T.dragElement(el, win, { value: 3.5 });
  return r.slider === true && el.value === "3.5" && r.valueAfter === 3.5 &&
    events.includes("input") && events.includes("change") &&
    events.includes("pointerdown") && events.includes("pointermove");
});

// 2. dx pixels map onto the track: +140px on a 200px track, 0..5 -> 3.5
check("dx maps to value", () => {
  const win = fakeWin(); const { el } = fakeRange(win);
  T.dragElement(el, win, { dx: 140 });
  return el.value === "3.5";
});

// 3. Step snapping: 3.3 snaps to 3.5 grid (step 0.5)
check("step snap", () => {
  const win = fakeWin(); const { el } = fakeRange(win);
  T.dragElement(el, win, { value: 3.3 });
  return el.value === "3.5";
});

// 4. Clamp beyond max
check("clamp to max", () => {
  const win = fakeWin(); const { el } = fakeRange(win);
  T.dragElement(el, win, { value: 99 });
  return el.value === "5";
});

// 5. Pure math helper: fraction (drop-target position) 0.7 of 0..5 -> 3.5
check("fraction math", () =>
  T.rangeTargetValue({ min: 0, max: 5, step: 0.5, current: 0, fraction: 0.7 }) === 3.5);

// 6. Non-range drag still runs the pointer sequence, no value events forced
check("non-range drag untouched", () => {
  const win = fakeWin();
  const { el, events } = fakeRange(win, { tagName: "DIV", type: "", value: undefined });
  const r = T.dragElement(el, win, { dx: 50, dy: 10 });
  return !r.slider && events.includes("pointerdown") && events.includes("pointerup") &&
    !events.includes("change");
});

const passed = cases.filter((c) => c.ok).length;
console.log(JSON.stringify({ cases, passed, total: cases.length }));
process.exit(passed === cases.length ? 0 : 1);
