// A fresh CDP client for each observation, via the SDK's own browser tunnel.
const [url, action] = process.argv.slice(2);
const pages = await (await fetch(url+"/json/list")).json();
const page = pages.find(p => p.type === "page");
const socket = new WebSocket(page.webSocketDebuggerUrl.replace(/^ws:\/\/[^/]+/,"ws://"+new URL(url).host));
let id=0;
await new Promise((ok,fail) => { socket.onopen=ok; socket.onerror=fail; });
function rpc(method,params={}) {
  socket.send(JSON.stringify({id:++id,method,params}));
  return new Promise((resolve,reject) => {
    socket.onmessage = ({data}) => {
      const row = JSON.parse(data);
      if (row.id === id) row.error ? reject(Error("CDP")) : resolve(row.result);
    };
  });
}
async function value(expression) {
  return (await rpc("Runtime.evaluate",{expression,returnByValue:true})).result.value;
}
if (action === "open") {
  await rpc("Page.navigate",{url:"http://localhost:3000/"});
  await rpc("Page.bringToFront");
  for (let n=0;n<100;n++) {
    await new Promise(ok => setTimeout(ok,100));
    if (await value("document.title === 'shop' && document.readyState === 'complete'")) break;
  }
  console.log(JSON.stringify(await value("document.title")));
} else {
  await new Promise(ok => setTimeout(ok,500));
  console.log(JSON.stringify(await value("[clicks,enters,wheels,document.querySelector('input').value]")));
}
socket.close();
