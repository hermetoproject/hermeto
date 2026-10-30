// SPDX-License-Identifier: GPL-3.0-only
if (require("@workspace/common") !== "2.1.3") {
  throw new Error("The indirectly selected workspace dependency is missing");
}
if (require("is-number/package.json").version !== "7.0.0") {
  throw new Error("The selected workspace's development dependency is missing");
}
if (require("is-odd/package.json").version !== "3.0.1") {
  throw new Error("The selected workspace's runtime dependency is missing");
}
console.log("workspace build passed");
