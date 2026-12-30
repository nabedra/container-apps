#!/bin/bash
# From the Linux checkout, with a new directory outside the clone. `OFFLINE= bash package.sh DIR` uses the npm registry.
set -euo pipefail
offline=${OFFLINE---offline}
out=$(realpath -m "$1")
mkdir "$out"
root=$(git rev-parse --show-toplevel)
cd "$root/sdk/typescript"
npm ci $offline --no-fund --no-audit
npm pack $offline --silent --pack-destination "$out"
cd "$out"
sha256sum *.tgz
mkdir project
cd project
echo '{"private":true}' >package.json
npm install $offline --no-fund --no-audit ../*.tgz typescript@5.9.3
awk '/^```ts$/ {show=1; next} show && /^```/ {exit} show {print}' \
    "$root/plans/1.3.0/sandboxes.md" >snippet.mts
echo 'export { box, exitCode, output };' >>snippet.mts
node --version
node_modules/.bin/tsc --version
node_modules/.bin/tsc --strict --module nodenext --target es2022 snippet.mts
echo 'snippet compiled'
# Inspect the actual packed declaration entry point (types and values).
node --input-type=commonjs <<'JS'
const ts = require("typescript");
const path = "node_modules/@nabedra/sandbox/dist/index.d.ts";
const program = ts.createProgram([path], {});
const checker = program.getTypeChecker();
const names = checker.getExportsOfModule(checker.getSymbolAtLocation(program.getSourceFile(path)));
const exported = names.map(x => x.name).sort();
const sdk = require("@nabedra/sandbox");
for (const x of names) {
  const type = checker.getDeclaredTypeOfSymbol(x);
  const own = type.isClassOrInterface() ? type.getProperties().map(p => p.name).filter(n => !n.startsWith("__")) : [];
  if (own.length) console.log("members of", x.name + ":", own.join(" "));
}
const runtime = Object.keys(sdk).sort();
const methods = Object.getOwnPropertyNames(sdk.Cluster.prototype);
console.log("declarations", exported.join(" "));
console.log("runtime", runtime.join(" "), "cluster", methods.join(" "));
if ([...exported,...runtime,...methods].some(x => /^(apps?|jobs?|machines?|deploy)/i.test(x))) process.exit(1);
JS
