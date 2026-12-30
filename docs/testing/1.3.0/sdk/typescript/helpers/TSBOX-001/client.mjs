// Private request/reply pipes. The caller keeps raw results out of evidence.
import { Cluster } from "@nabedra/sandbox";
import { createInterface } from "node:readline";
import { setTimeout as delay } from "node:timers/promises";
const endpoint = process.env.NCA_ENDPOINT;
const client = apiKey => new Cluster(endpoint, { apiKey, timeout: "120s" });
const metadata = box => Object.fromEntries([
  "name","id","state","reason","machine","cpu","memory","disk","labels","createdAt",
  "usedAt","restartedAt","copiedAt","sleepAfter","removeAfter",
].map(k => [k,box[k]]));
let cluster = client(process.env.NCA_API_KEY), other, stale, box, job, browser, forward, snap;
const api = {
  async snippet() {
    const {box,exitCode,output} = await import("./snippet.mjs");
    return [metadata(box),exitCode,output];
  },
  // Names only: reading a property could send a request.
  async names() {
    return { cluster:members(cluster), "cluster.sandboxes":members(cluster.sandboxes),
      "cluster.sandboxes.snapshots":members(cluster.sandboxes.snapshots), box:members(box),
      "box.screen":members(box.screen), command:members(box.commands.get("x")) };
  },
  async create(opts) {
    box = await cluster.sandboxes.create(opts);
    return metadata(box);
  },
  async pending(name, opts) {
    const handle = await cluster.sandboxes.create({name,...opts});
    return [handle.state,handle.reason];
  },
  async remember(key,name) {
    other = client(key);
    stale = await other.sandboxes.get(name);
    return stale.name === name;
  },
  async removeName(name) { await cluster.sandboxes.remove(name); },
  async list(labels) { return (await cluster.sandboxes.list({labels})).map(x => x.name).sort(); },
  async run(cmd, opts) { return box.run(cmd, opts); },
  async reread(name,id) { return (await cluster.sandboxes.get(name)).commands.get(id).wait(); },
  async stream(cmd) {
    const lines = await box.run(cmd, {stream:true});
    const rows = [];
    for await (const x of lines)
      rows.push([x.id === lines.id, x.stream, x.offset, x.next, x.data.toString("hex"), x.text, x.at instanceof Date]);
    return [rows,lines.exitCode,lines.timedOut,lines.truncated,lines.next];
  },
  async start(cmd) {
    job = await box.start(cmd);
    return await logs("ready\n");
  },
  async resume(cmd) {
    const {name,id} = box;
    const jobId = job.id;
    cluster.close();
    cluster = client(process.env.NCA_API_KEY);
    box = await cluster.sandboxes.get(name);
    const row = (await box.commands.list()).find(r => r.id === jobId);
    job = box.commands.get(jobId);
    await job.write("hello\n");
    const ack = await logs("ack-hello\n",6);
    await job.stop();
    const result = await job.wait({fromOffset:6});
    return [id === box.id, row.command === cmd, row.background, row.exitCode, row.first, row.next, row.timedOut,
      row.at instanceof Date,
      ack, result.output, result.exitCode, result.timedOut, await job.output];
  },
  async shell(a,b) { const sh=box.shell(); return [await sh.run(a),await sh.run(b)]; },
  async python(code) { return box.python(code); },
  async write(data) { await box.write("/case/raw",Buffer.from(data,"hex")); },
  async read() { return (await box.read("/case/raw",{binary:true})).toString("hex"); },
  async edit() { await box.edit("/case/text",{old:"one",new:"two"}); return box.read("/case/text"); },
  async upload() { await box.upload("upload","/case/copy"); },
  async files() { return box.files("/case/copy"); },
  async download() { await box.download("/case/copy","out-ts"); },
  async service(cmd) { job = await box.start(cmd); return logs("Serving HTTP"); },
  async forward() { forward = await box.forward(3000); return [forward.host,forward.port]; },
  async disconnect() { forward.close(); return forward.closed; },
  async browser() { browser=await box.browser(); return browser.cdpUrl; },
  async screen() {
    const png=await box.screen.screenshot();
    await box.screen.click(640,380);
    await box.screen.type("running shoes");
    await box.screen.key("Enter");
    await box.screen.scroll(640,380,{down:3});
    return png;
  },
  async detach() { browser.close(); },
  async url(port,publicAccess) { return box.url(port,{public:publicAccess}); },
  async fork(cmd) {
    const child=await box.fork();
    try { return [child.id !== box.id,metadata(child),await child.run(cmd)]; }
    finally { await child.remove(); }
  },
  async save(name) { snap=await box.save(name); return snap; },
  async snapshots(labels) { return cluster.sandboxes.snapshots.list({labels}); },
  async restore(cmd) {
    const restored=await cluster.sandboxes.create({snapshot:snap.name});
    try { return [restored.id !== box.id,metadata(restored),await restored.run(cmd)]; }
    finally { await restored.remove(); }
  },
  async denyGet() { await other.sandboxes.get(box.name); },
  async denyRun(cmd) { await stale.run(cmd); },
  async denySnapshot() { await other.sandboxes.create({name:"stolen-ts",snapshot:snap.name}); },
  async forget() { await cluster.sandboxes.snapshots.remove(snap.name); },
  async resize(opts) { return metadata(await box.resize(opts)); },
  async refresh() { return metadata(await box.refresh()); },
  async sleep() { await box.sleep(); return [box.state,(await box.refresh()).state]; },
  async remove() { await box.remove(); },
};
function members(object) {
  const found = new Set();
  for (let o=object; o && o !== Object.prototype; o=Object.getPrototypeOf(o))
    for (const name of Object.getOwnPropertyNames(o)) if (name !== "constructor") found.add(name);
  return [...found];
}
async function logs(part,offset) {
  for (let i=0;i<200;i++) {
    const s = await job.logs(offset ? {fromOffset:offset} : {tail:50});
    if (s.includes(part)) return s;
    await delay(150);
  }
  throw Error("log timeout");
}
for await (const line of createInterface({input:process.stdin})) {
  const [op,...args]=JSON.parse(line);
  try { console.log(JSON.stringify({ok:await api[op](...args) ?? null})); }
  catch(e) { console.log(JSON.stringify({error:[e.name,e.status,e.code,e.message,e.path]})); }
}
cluster.close();
other?.close();
process.exit(0);
