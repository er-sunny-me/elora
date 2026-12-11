// Click-target accuracy harness (descriptor level).
// Runs the real chrome-extension/targeting.js resolver against tricky cases
// mirrored in click_accuracy.html, plus the OLD first-match algorithm as a
// baseline. Prints JSON: {total, correct, accuracy, baselineAccuracy, failures}
"use strict";
const T = require("../../chrome-extension/targeting.js");

function d(id, over) {
  return Object.assign(
    {
      id, tag: "button", role: "button", ariaLabel: "", placeholder: "",
      title: "", text: "", value: "", name: "", type: "", href: "",
      visible: true, enabled: true, inViewport: true, inModal: false, frame: "",
      label: "",
    },
    over || {}
  );
}

// expect: descriptor id, "ambiguous", or "not_found"
const CASES = [
  { q: "Save", expect: "save", els: [d("save", { text: "Save" }), d("save-all", { text: "Save all" })] },
  { q: "Publish", expect: "publish", els: [d("hidden", { text: "Publish", visible: false }), d("publish", { text: "Publish" })] },
  { q: "Submit", expect: "submit", els: [d("disabled", { text: "Submit", enabled: false }), d("submit", { text: "Submit" })] },
  { q: "Delete", expect: "ambiguous", els: [d("del1", { text: "Delete" }), d("del2", { text: "Delete" })] },
  { q: "Settings", expect: "icon", els: [d("icon", { ariaLabel: "Settings", text: "⚙" }), d("link", { tag: "a", role: "link", text: "Settings page" })] },
  { q: "Search", expect: "input", els: [d("input", { tag: "input", role: "textbox", placeholder: "Search" }), d("btn", { text: "Search now" })] },
  { q: "Remove", expect: "modal", els: [d("page", { text: "Remove" }), d("modal", { text: "Remove", inModal: true })] },
  { q: "upload video", expect: "upload", els: [d("upload", { text: "Upload videos" }), d("vset", { text: "Video settings" })] },
  { q: "Help", expect: "help", els: [d("help", { title: "Help", text: "?" }), d("hc", { tag: "a", role: "link", text: "Help center" })] },
  { q: "email", expect: "byname", els: [d("byname", { tag: "input", role: "textbox", name: "email", placeholder: "you@example.com" }), d("byph", { tag: "input", role: "textbox", placeholder: "Email address" })] },
  { q: "Frame action", expect: "frame", els: [d("frame", { text: "Frame action", frame: ">iframe0" }), d("other", { text: "Other" })] },
  { q: "Shadow action", expect: "shadow", els: [d("shadow", { text: "Shadow action", frame: ">shadow" }), d("other", { text: "Other" })] },
  { q: "Volume", expect: "slider", els: [d("slider", { tag: "input", role: "slider", type: "range", ariaLabel: "Volume" }), d("vup", { text: "Volume up" })] },
  { q: "Nonexistent thing", expect: "not_found", els: [d("a", { text: "Save" }), d("b", { text: "Cancel" })] },
  { q: "  SAVE  ", expect: "save", els: [d("save", { text: "Save" }), d("cancel", { text: "Cancel" })] },
  { q: "Overview", expect: "tab", els: [d("tab", { role: "tab", text: "Overview" }), d("link", { tag: "a", role: "link", text: "Overview page" })] },
  { q: "Send", expect: "send", els: [d("send", { tag: "input", type: "submit", value: "Send" }), d("sendmsg", { text: "Send message" })] },
  { q: "Save", expect: "ambiguous", els: [d("icon", { ariaLabel: "Save", text: "💾" }), d("text", { text: "Save" })] },
  { q: "Next", expect: "next", els: [d("next", { text: "Next" }), d("nextpage", { ariaLabel: "Next page", text: "›" })] },
  { q: "Title", expect: "aria-title", els: [d("ph-title", { tag: "input", role: "textbox", placeholder: "Title" }), d("aria-title", { tag: "input", role: "textbox", ariaLabel: "Title" })] },
  { q: "Task A", expect: "taska", els: [d("taska", { tag: "div", text: "Task A" }), d("taskb", { tag: "div", text: "Task B" })] },
  { q: "Checkout", expect: "exact-offscreen", els: [d("partial", { text: "Checkout later" }), d("exact-offscreen", { text: "Checkout", inViewport: false })] },
  { q: "Cancel", expect: "visible-cancel", els: [d("hidden-cancel", { text: "Cancel", visible: false }), d("disabled-cancel", { text: "Cancel", enabled: false }), d("visible-cancel", { text: "Cancel" })] },
  { q: "sign in", expect: "signin", els: [d("signin", { text: "Sign in" }), d("signup", { text: "Sign up" })] },
];

// Old algorithm (pre-Phase-C background.js): visible-only filter, combined
// label exact match first in DOM order, else first includes match. No
// disabled check, no ambiguity detection.
function oldResolve(query, els) {
  const ql = query.trim().toLowerCase();
  const label = (e) =>
    `${e.ariaLabel} ${e.title} ${e.text || e.value}`.replace(/\s+/g, " ").trim().toLowerCase();
  const cands = els.filter((e) => e.visible);
  const hit =
    cands.find((e) => label(e) === ql) || cands.find((e) => label(e).includes(ql));
  return hit ? hit.id : "not_found";
}

let correct = 0;
let baselineCorrect = 0;
const failures = [];
for (const c of CASES) {
  c.els.forEach((e) => { e.label = e.ariaLabel || e.placeholder || e.title || e.text || e.value || e.name; });
  const res = T.resolveTarget(c.q, c.els);
  const got = res.status === "ok" ? res.best.desc.id : res.status;
  if (got === c.expect) correct += 1;
  else failures.push({ q: c.q, expect: c.expect, got });
  if (oldResolve(c.q, c.els) === c.expect) baselineCorrect += 1;
}

console.log(JSON.stringify({
  total: CASES.length,
  correct,
  accuracy: correct / CASES.length,
  baselineCorrect,
  baselineAccuracy: baselineCorrect / CASES.length,
  failures,
}));
