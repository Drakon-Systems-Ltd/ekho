// Stands in for the gateway's own entry script: `<entry> agent --agent <id> -m <prompt>`.
// FAKE_TURN_DIR/runs gets one line per spawn, FAKE_TURN_DIR/turns one per completed turn.
import { spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";

const dir = process.env.FAKE_TURN_DIR;
const prompt = process.argv[process.argv.indexOf("-m") + 1];
const note = (file) => fs.appendFileSync(path.join(dir, file), `${process.env.EKHO_AUTOREPLY_MESSAGE_IDS}\n`);
note("runs");

switch (process.env.FAKE_TURN_MODE) {
  case "refused": // ends before any turn
    process.stderr.write("[openclaw] Reason: Gateway is restarting. Please try again shortly.\n");
    process.exitCode = 1;
    break;
  case "ran": // the turn completes, then the CLI still exits 1
    note("turns");
    process.exitCode = 1;
    break;
  case "ok":
    note("turns");
    process.stderr.write("just a notice\n");
    break;
  case "hang":
    process.stderr.write("still waiting\n");
    setInterval(() => {}, 1000);
    break;
  case "echo": // prints its input back in several shapes, and secrets
    process.stderr.write(
      `${prompt}\n${JSON.stringify({ message: prompt })}\n` +
        `${prompt.replace(/(.{7})/g, "$1\n")}\n` +
        `GATEWAY_TOKEN=${process.env.FAKE_TOKEN}\nplain ${process.env.FAKE_TOKEN}\n` +
        `Authorization: Bearer abc.def.ghi\n`
    );
    process.exitCode = 1;
    break;
  case "descendant": // ends at once; what it started keeps stderr open, then floods it
    spawn(
      process.execPath,
      ["-e", `setTimeout(() => process.stderr.write("late ".repeat(200000), (err) =>
        require("node:fs").appendFileSync(process.argv[1], err ? "broken\\n" : "written\\n")), 800);
        process.stderr.on("error", () => {});`, path.join(dir, "descendant")],
      { detached: true, stdio: ["ignore", "ignore", "inherit"] }
    ).unref();
    process.exitCode = 1;
    break;
  case "survivor": { // like "refused", but leaves a process holding stderr until told to write
    process.stderr.write("[openclaw] Reason: Gateway is restarting. Please try again shortly.\n");
    const survivor = spawn(
      process.execPath,
      ["-e", `const fs = require("node:fs"), [dir] = process.argv.slice(1);
        process.stderr.on("error", () => {});
        setTimeout(() => process.exit(), 60000);
        setInterval(() => {
          if (!fs.existsSync(dir)) process.exit();
          if (!fs.existsSync(dir + "/write")) return;
          process.stderr.write("late ".repeat(200000), (err) => {
            fs.appendFileSync(dir + "/survivor", err ? "broken\\n" : "written\\n");
            process.exit();
          });
        }, 20);`, dir],
      { detached: true, stdio: ["ignore", "ignore", "inherit"] }
    );
    fs.appendFileSync(path.join(dir, "pids"), `${survivor.pid}\n`);
    survivor.unref();
    process.exitCode = 1;
    break;
  }
  case "gated": // like "refused", but runs until told to go
    fs.appendFileSync(path.join(dir, "pids"), `${process.pid}\n`);
    setTimeout(() => process.exit(), 60000);
    setInterval(() => {
      if (!fs.existsSync(dir)) process.exit();
      if (!fs.existsSync(path.join(dir, "go"))) return;
      note("turns");
      process.stderr.write("[openclaw] Reason: Gateway is restarting. Please try again shortly.\n", () => process.exit(1));
    }, 20);
    break;
  case "slow": // still running when the loop stops
    setTimeout(() => { note("turns"); process.exitCode = 1; }, 600);
    break;
  case "noisy": // far more than a pipe holds, on one line, then a last word
    fs.writeSync(2, `${"head-secret-9 "}${"x1 ".repeat(1000)}`);
    for (let i = 0; i < 400; i++) process.stderr.write("noise 1 ".repeat(1024));
    process.stderr.write("\nconnect ECONNREFUSED\n", () => { note("turns"); process.exitCode = 1; });
    break;
}
