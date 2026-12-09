/**
 * probe.mjs — WP-T step-1 probe plugin (dependency-free).
 *
 * PURPOSE: confirm the runtime assumptions documented in README.md against a
 * LIVE opencode server, before trusting the recall hook:
 *   1. the shell tool id this build uses ("bash" vs "shell"),
 *   2. the keys present on event.input (is it { command: string }?),
 *   3. whether sessionID / messageID are present on the execute.before event.
 *
 * It is a log-only plugin: it registers an "execute.before" hook that prints
 * the observed shape and NEVER mutates event.input or calls the network.
 *
 * INSTALL (manual — do not commit): point the opencode config "plugins" array
 * at this file, e.g.
 *   "plugins": ["./plugins/ark-recall-hook/probe.mjs"]
 * then run any shell command in a session and watch the opencode server log
 * for [ark-probe] lines. See README "Probe instructions".
 *
 * NOTE: this probe CANNOT be exercised headlessly against a real opencode
 * host — that is a manual step by design. `node probe.mjs --selftest` only
 * verifies the handler logic against a fake ctx/event (it does NOT prove the
 * live host wiring; that remains the manual probe above).
 */

const SHELL_IDS = new Set(["bash", "shell"]);

function describeEvent(event) {
  const e = event ?? {};
  const input = e.input;
  const inputIsObject = input !== null && typeof input === "object";
  return {
    eventKeys: Object.keys(e),
    tool: typeof e.tool === "string" ? e.tool : null,
    shellToolId: typeof e.tool === "string" && SHELL_IDS.has(e.tool),
    inputKeys: inputIsObject ? Object.keys(input) : null,
    commandIsString: inputIsObject && typeof input.command === "string",
    hasSessionID: "sessionID" in e,
    hasMessageID: "messageID" in e,
  };
}

function makeHandler(log) {
  return async (event) => {
    try {
      log(describeEvent(event));
    } catch (err) {
      log({ probeError: err instanceof Error ? err.message : String(err) });
    }
  };
}

const probePlugin = {
  id: "ark-recall-probe",
  async setup(ctx) {
    const handler = makeHandler((info) =>
      console.log("[ark-probe]", JSON.stringify(info)),
    );
    const registration = ctx?.tool?.hook?.("execute.before", handler);
    return () => {
      try {
        const dispose =
          registration?.dispose ?? registration?.stop ?? registration?.off;
        if (typeof dispose === "function") dispose.call(registration);
      } catch {
        // best-effort cleanup
      }
    };
  },
};

export default probePlugin;

// ---------------------------------------------------------------------------
// Headless selftest (fake ctx/event only — NOT a substitute for the live probe)
// ---------------------------------------------------------------------------
const invokedDirectly =
  process.argv[1] !== undefined &&
  process.argv[1].endsWith("probe.mjs");

if (invokedDirectly && process.argv.includes("--selftest")) {
  let captured;
  const fakeCtx = {
    tool: {
      hook: (name, handler) => {
        captured = { name, handler };
        return null;
      },
    },
  };

  const events = [
    { tool: "bash", input: { command: "git push --force" }, sessionID: "ses_1", messageID: "msg_1", id: "call_1" },
    { tool: "shell", input: { command: 42 } },
    { tool: "read", input: {} },
    {},
    null,
  ];

  const cleanup = await probePlugin.setup(fakeCtx);
  if (!captured || captured.name !== "execute.before") {
    console.error("[ark-probe-selftest] FAIL: execute.before not registered");
    process.exit(1);
  }
  for (let i = 0; i < events.length; i++) {
    await captured.handler(events[i]);
    console.log(`[ark-probe-selftest] event #${i} handled without throwing`);
  }
  if (typeof cleanup === "function") cleanup();
  console.log(
    "[ark-probe-selftest] OK — handler logic is sound; the LIVE probe against a real opencode server is still required (see README).",
  );
}
