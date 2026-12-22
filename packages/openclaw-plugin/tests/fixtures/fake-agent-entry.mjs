// Stands in for the gateway's own entry script: `<entry> agent --agent <id> -m <prompt>`.
// FAKE_TURN_DIR/runs gets one line per spawn, FAKE_TURN_DIR/turns one per completed turn.
import fs from "node:fs";
import path from "node:path";

const dir = process.env.FAKE_TURN_DIR;
const prompt = process.argv[process.argv.indexOf("-m") + 1];
const note = (file) => fs.appendFileSync(path.join(dir, file), `${process.env.EKHO_AUTOREPLY_MESSAGE_IDS}\n`);
note("runs");

switch (process.env.FAKE_TURN_MODE) {
  case "refused": // ends before any turn
    process.stderr.write("Error: gateway said no\n");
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
      `useful: exit reason 42\n${prompt}\n${JSON.stringify({ message: prompt })}\n` +
        `${prompt.replace(/(.{7})/g, "$1\n")}\n` +
        `GATEWAY_TOKEN=${process.env.FAKE_TOKEN}\nplain ${process.env.FAKE_TOKEN}\n` +
        `Authorization: Bearer abc.def.ghi\nrun 0b8f2f0e-1c1d-4b52-9a55-0f3e5a6b7c8d\n`
    );
    process.exitCode = 1;
    break;
  case "noisy": // far more than a pipe holds, on one line, then a last word
    fs.writeSync(2, `${"head-secret-9 "}${"x1 ".repeat(1000)}`);
    for (let i = 0; i < 400; i++) process.stderr.write("noise 1 ".repeat(1024));
    process.stderr.write("\nlast word\n", () => { note("turns"); process.exitCode = 1; });
    break;
}
