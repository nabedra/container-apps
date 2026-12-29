// Read the live DOM in the existing tab. Only the source gets "fill".
const fill = process.argv[2] === "fill";
const url = "http://127.0.0.1:17004/";
const deadline = Date.now() + (fill ? 45 : 10) * 1000;
let tab;
while (!tab && Date.now() < deadline) {
  const tabs = await fetch("http://127.0.0.1:9222/json/list")
    .then(r => r.json()).catch(() => []);
  tab = tabs.find(t => t.type === "page" && t.url === url);
  if (!tab) await new Promise(resolve => setTimeout(resolve, 200));
}
if (!tab) throw Error("missing page");
const ws = new WebSocket(tab.webSocketDebuggerUrl);
const expression = `(async () => {
  if (document.readyState === "loading") {
    await new Promise(done => document.addEventListener("DOMContentLoaded", done, {once:true}));
  }
  const input = document.getElementById("draft");
  if (${fill}) input.value = crypto.randomUUID();
  return [document.title, location.href, input.defaultValue, input.value];
})()`;
const timer = setTimeout(() => process.exit(2), 10000);
ws.onopen = () => ws.send(JSON.stringify({
  id: 1, method: "Runtime.evaluate", params: {expression, awaitPromise: true, returnByValue: true},
}));
ws.onmessage = event => {
  const response = JSON.parse(event.data);
  if (response.id !== 1) return;
  const state = response.result?.result?.value;
  if (!state) process.exit(3);
  clearTimeout(timer);
  console.log(JSON.stringify([tab.id, ...state]));
  ws.close();
};
ws.onerror = () => process.exit(4);
