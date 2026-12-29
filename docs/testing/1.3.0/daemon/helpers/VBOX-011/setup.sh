# A local repository and dependency keep the entire job offline.
set -eu
export PATH=/usr/local/bin:/usr/bin:/bin HOME=/root
mkdir -p /seed/receipt
cd /seed
cat >package.json <<'EOF'
{"name":"shop","version":"1.0.0","dependencies":{"receipt":"file:./receipt"}}
EOF
cat >receipt/package.json <<'EOF'
{"name":"receipt","version":"1.0.0","main":"index.js"}
EOF
echo 'module.exports = amount => "<h1>Total " + amount + "</h1>"' >receipt/index.js
cat >app.js <<'EOF'
const receipt = require("receipt")
function page(price, count) {
  return receipt(price + count)
}
module.exports = page
if (require.main === module) {
  require("node:http").createServer((_, res) => {
    res.writeHead(200, {"Content-Type": "text/html"})
    res.end(page(7, 6))
  }).listen(8111, "0.0.0.0", () => require("node:fs").writeFileSync("/listening", "yes"))
}
EOF
cat >shop.test.js <<'EOF'
const test = require("node:test")
const assert = require("node:assert/strict")
const page = require("./app")
test("basket", () => assert.equal(page(7, 6), "<h1>Total 42</h1>"))
test("empty", () => assert.equal(page(8, 0), "<h1>Total 0</h1>"))
EOF
git init -q
git add .
git -c user.name=fixture -c user.email= commit -qm shop
git clone --quiet --no-local /seed /shop
cd /shop
npm install --offline --no-audit --no-fund --ignore-scripts
test -f node_modules/receipt/index.js
