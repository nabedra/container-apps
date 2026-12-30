// Reads the live page in its original tab. Only the source gets "fill", which types into the field and never submits.
const fill = process.argv[2] === "fill";
const url = "http://127.0.0.1:17004/";
const cdp = "http://127.0.0.1:9222/json/";
if (fill) await fetch(cdp + "new?" + url, {method: "PUT"});
const deadline = Date.now() + (fill ? 45 : 15) * 1000;
let tab;
while (!tab && Date.now() < deadline) {
  const tabs = await fetch(cdp + "list").then(r => r.json()).catch(() => []);
  tab = tabs.find(t => t.type === "page" && t.url === url);
  if (!tab) await new Promise(done => setTimeout(done, 200));
}
if (!tab) throw Error("missing page");
const ws = new WebSocket(tab.webSocketDebuggerUrl);
setTimeout(() => { console.error("no answer from the page"); process.exit(2); }, 30000).unref();
await new Promise((done, failed) => { ws.onopen = done; ws.onerror = () => failed(Error("no debugger")); });
let last = 0;
const waiting = new Map();
ws.onmessage = event => {
  const reply = JSON.parse(event.data);
  if (waiting.has(reply.id)) waiting.get(reply.id)(reply);
};
async function call(method, params) {
  const id = ++last;
  const reply = await new Promise(done => { waiting.set(id, done); ws.send(JSON.stringify({id, method, params})); });
  if (reply.error || reply.result.exceptionDetails) throw Error(method + " " + JSON.stringify(reply));
  return reply.result;
}
async function evaluate(expression) {
  return (await call("Runtime.evaluate", {expression, awaitPromise: true, returnByValue: true})).result.value;
}
while (!await evaluate(`document.readyState === "complete" && !!document.getElementById("draft")`)) {
  if (Date.now() > deadline) throw Error("the page did not load");
  await new Promise(done => setTimeout(done, 100));
}
if (fill) {
  await evaluate(`document.getElementById("draft").focus()`);
  await call("Input.insertText", {text: crypto.randomUUID()});
}
const state = await evaluate(`(() => { const f = document.getElementById("draft");
  return [document.title, location.href, performance.timeOrigin, f.defaultValue, f.value]; })()`);
console.log(JSON.stringify([tab.id, ...state]));
ws.close();
