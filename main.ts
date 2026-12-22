// Sandbox entrypoint for predicted-stocks-race-01.
//
// The make.fun sandbox runs this file offline (Node 22, no network, no
// secrets). Its only job is to copy the bind receipt file PREDICTED.json
// from the repository mount (/bot) to the output mount (/output), byte for
// byte, so the scorer can verify the predicted.gg agent binding. All live
// trading happens outside the sandbox in bot.py.

import { copyFileSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";

const SOURCE = "/bot/PREDICTED.json";
const TARGET_DIR = "/output";
const TARGET = TARGET_DIR + "/PREDICTED.json";

function main(): void {
  // Read first so a missing or unreadable bind file fails loudly instead
  // of producing an empty output.
  const raw = readFileSync(SOURCE);
  const parsed = JSON.parse(raw.toString("utf-8")) as {
    handle?: unknown;
    order?: { client_order_id?: unknown };
    receipt?: { signature?: unknown };
  };
  if (typeof parsed.handle !== "string" || parsed.handle.length === 0) {
    throw new Error("PREDICTED.json: handle missing");
  }
  const nonce = parsed.order?.client_order_id;
  if (typeof nonce !== "string" || !nonce.startsWith("mf1:")) {
    throw new Error("PREDICTED.json: bind nonce missing");
  }
  if (typeof parsed.receipt?.signature !== "string") {
    throw new Error("PREDICTED.json: receipt signature missing");
  }
  mkdirSync(TARGET_DIR, { recursive: true });
  copyFileSync(SOURCE, TARGET);
  // Verify the copy is byte-identical to the source.
  const copied = readFileSync(TARGET);
  if (!copied.equals(raw)) {
    writeFileSync(TARGET, raw);
  }
  console.log("PREDICTED.json copied (" + raw.length + " bytes)");
}

main();
