const statusDot = document.getElementById("statusDot");
const connText = document.getElementById("connText");
const tabsCount = document.getElementById("tabsCount");
const reconnectBtn = document.getElementById("reconnectBtn");
const releaseBtn = document.getElementById("releaseBtn");

function updateUI(st) {
  if (!st) return;
  const connected = st.connectionState === "connected";
  statusDot.classList.toggle("ok", connected);
  connText.textContent = connected ? "Connected (:8766)" : st.connectionState === "connecting" ? "Connecting..." : "Disconnected";
  tabsCount.textContent = String(st.controlledCount || 0);
}

chrome.runtime.sendMessage({ type: "elora_popup_get_state" }, updateUI);
chrome.runtime.onMessage.addListener((msg) => {
  if (msg && msg.type === "elora_popup_state") updateUI(msg);
});

reconnectBtn.addEventListener("click", () => {
  chrome.runtime.sendMessage({ type: "elora_popup_reconnect" }, () => {
    setTimeout(() => chrome.runtime.sendMessage({ type: "elora_popup_get_state" }, updateUI), 400);
  });
});

releaseBtn.addEventListener("click", () => {
  chrome.runtime.sendMessage({ type: "elora_popup_release" }, () => {
    chrome.runtime.sendMessage({ type: "elora_popup_get_state" }, updateUI);
  });
});
