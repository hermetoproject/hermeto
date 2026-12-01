// SPDX-License-Identifier: GPL-3.0-only
//
// Parse a Yarn Classic yarn.lock with Yarn's own vendored parser and print it as
// JSON. Only the pure in-memory parse() is used (no filesystem/network/exec is
// reachable from it), mirroring the bundler backend's scripts/lockfile_parser.rb.
//
// Usage: node lockfile_parser.js <path/to/yarn.lock>
"use strict";

const fs = require("fs");
const { parse } = require("./yarnpkg-lockfile");

const result = parse(fs.readFileSync(process.argv[2], "utf8"));
if (result.type !== "success") {
  throw new Error(`cannot parse yarn.lock with unresolved merge conflicts (${result.type})`);
}

// parse() splits a compound key ("a@^1, a@^2") into separate entries that share
// one value object; regroup by that shared identity to restore the original keys.
const groups = new Map();
for (const [key, value] of Object.entries(result.object)) {
  if (!groups.has(value)) groups.set(value, []);
  groups.get(value).push(key);
}

const data = {};
for (const [value, keys] of groups) data[keys.join(", ")] = value;

process.stdout.write(JSON.stringify({ data }));
