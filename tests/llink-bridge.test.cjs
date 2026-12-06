const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const bridge = fs.readFileSync(path.join(__dirname, "../app/llink-bridge.js"), "utf8");
const remoteTools = () => "<div>Llink distant</div>";
const remoteSay = () => "sent";
const remoteQuick = () => "quick";
const sandbox = {
  V: { tools0: () => "legacy" },
  MI_REMOTE_LLINK: { tools0: remoteTools, say: remoteSay, quick: remoteQuick },
  console: { error: message => { throw new Error(message); } }
};
sandbox.window = sandbox;
vm.runInNewContext(bridge, sandbox);

assert.equal(sandbox.V.tools0, remoteTools);
assert.equal(sandbox.say, remoteSay);
assert.equal(sandbox.qk, remoteQuick);
assert.equal(sandbox.ai(), "Llink est connecté au service distant ManageInk.");

console.log("ManageInk Llink bridge runtime contract: OK");
