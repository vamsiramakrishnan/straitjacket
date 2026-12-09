// Straitjacket managed native hooks v1
import { execFile } from "node:child_process";
import net from "node:net";

const ctxArgv = __CTX_ARGV__;

function bridgeSocket(sockPath, host, stage, payload) {
  return new Promise((resolve) => {
    const req = Buffer.from(JSON.stringify({
      op: "hook",
      flavor: host,
      stage,
      cwd: payload.cwd || process.cwd(),
      payload_raw: JSON.stringify(payload),
    }), "utf8");
    const hdr = Buffer.allocUnsafe(4);
    hdr.writeUInt32BE(req.length, 0);
    const sock = net.createConnection(sockPath);
    sock.setTimeout(15000);
    let settled = false;
    let chunks = [];
    let total = 0;
    let expected = -1;
    const finish = (val) => {
      if (settled) return;
      settled = true;
      sock.destroy();
      resolve(val);
    };
    sock.on("error", () => finish(null));
    sock.on("timeout", () => finish(null));
    sock.on("connect", () => {
      sock.write(Buffer.concat([hdr, req]));
    });
    sock.on("data", (chunk) => {
      chunks.push(chunk);
      total += chunk.length;
      if (expected < 0 && total >= 4) {
        const merged = Buffer.concat(chunks);
        expected = merged.readUInt32BE(0);
        chunks = [merged.subarray(4)];
        total = chunks[0].length;
      }
      if (expected >= 0 && total >= expected) {
        try {
          const body = Buffer.concat(chunks, expected).toString("utf8");
          const outer = JSON.parse(body);
          if (outer && outer.ok && typeof outer.stdout === "string") {
            return finish(JSON.parse(outer.stdout));
          }
        } catch {}
        finish(null);
      }
    });
    sock.on("end", () => finish(null));
  });
}

async function bridge(host, stage, payload) {
  const sockPath = (process.env.CTX_DAEMON_SOCKET || "").trim();
  if (sockPath) {
    const warm = await bridgeSocket(sockPath, host, stage, payload);
    if (warm !== null) return warm;
  }
  return new Promise((resolve) => {
    const failed = () => resolve(stage === "pre-tool-use"
      ? { action: "block", reason: "Straitjacket hook failed; check ctx doctor before retrying." }
      : { output: "[ctx gate-failed] Tool output withheld: the hook process failed. Check ctx doctor." });
    const child = execFile(ctxArgv[0], [...ctxArgv.slice(1), "hook", host, stage],
      { timeout: 15000, maxBuffer: 2 * 1024 * 1024, cwd: payload.cwd },
      (error, stdout) => {
        if (error) return failed();
        try { resolve(JSON.parse(stdout)); } catch { failed(); }
      });
    child.stdin.on("error", () => {}); // execFile callback reports launch/pipe failure
    child.stdin.end(JSON.stringify(payload));
  });
}

function textBlocks(content) {
  return (content ?? []).filter(b => b.type === "text").map(b => b.text).join("\n");
}

function replaceText(content, text) {
  // Preserve images and other non-text blocks; this is a text-output gate.
  return [{ type: "text", text }, ...(content ?? []).filter(b => b.type !== "text")];
}
