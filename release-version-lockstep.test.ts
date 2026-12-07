import { describe, it, expect } from "vitest";
import fs from "node:fs";
import path from "node:path";

const root = path.resolve(__dirname);
const read = (rel: string) => fs.readFileSync(path.join(root, rel), "utf8");
const readJson = (rel: string) => JSON.parse(read(rel));

function capture(source: string, pattern: RegExp, label: string): string {
  const match = source.match(pattern);
  expect(match, `${label} should match ${pattern}`).toBeTruthy();
  return match![1].trim().replace(/^["']|["']$/g, "");
}

describe("release version lockstep", () => {
  const expected = readJson("packages/relay/package.json").version as string;

  it("matches every publish, deploy, and user-visible surface", () => {
    const lock = readJson("package-lock.json");
    const workspace: Array<[string, string]> = Object.entries(
      lock.packages as Record<string, { version?: string }>
    )
      .filter(([key, pkg]) => /^packages\/[^/]+$/.test(key) && pkg.version)
      .map(([key, pkg]) => [key, pkg.version!]);

    const surfaces: Array<[string, string]> = [
      ["packages/sdk/package.json", readJson("packages/sdk/package.json").version],
      ["packages/openclaw-plugin/package.json", readJson("packages/openclaw-plugin/package.json").version],
      ["packages/shieldcortex-bridge/package.json", readJson("packages/shieldcortex-bridge/package.json").version],
      ["openclaw.plugin.json", readJson("packages/openclaw-plugin/openclaw.plugin.json").version],
      [
        "relay RELAY_VERSION (version.ts)",
        capture(read("packages/relay/src/version.ts"), /^export const RELAY_VERSION = "([^"]+)";$/m, "relay RELAY_VERSION")
      ],
      [
        "SDK_VERSION (sent as sdk_version on heartbeats)",
        capture(read("packages/sdk/src/version.ts"), /^export const SDK_VERSION = "([^"]+)";$/m, "SDK_VERSION")
      ],
      [
        "Hermes plugin ADAPTER_VERSION (sent as adapter_version on heartbeats)",
        capture(read("packages/hermes-plugin/ekho_hermes/version.py"), /^ADAPTER_VERSION = "([^"]+)"$/m, "Hermes ADAPTER_VERSION")
      ],
      [
        "Helm Chart.yaml version",
        capture(read("deploy/helm/ekho/Chart.yaml"), /^version:\s*(.+)$/m, "Helm version")
      ],
      [
        "Helm Chart.yaml appVersion",
        capture(read("deploy/helm/ekho/Chart.yaml"), /^appVersion:\s*(.+)$/m, "Helm appVersion")
      ],
      [
        "Helm values image.tag",
        capture(read("deploy/helm/ekho/values.yaml"), /^image:\n(?:[ \t].+\n)*?[ \t]+tag:\s*(.+)$/m, "Helm image.tag")
      ],
      [
        "OpenAPI info.version",
        capture(read("openapi.yaml"), /^info:\n(?:[ \t].+\n)*?[ \t]+version:\s*(.+)$/m, "OpenAPI info.version")
      ],
      [
        "OpenAPI ServiceInfo example",
        capture(
          read("openapi.yaml"),
          /ServiceInfoResponse:[\s\S]*?\n[ \t]+version:\n[ \t]+type: string\n[ \t]+example:\s*(.+)/,
          "OpenAPI example"
        )
      ],
      [
        "README release version",
        capture(read("README.md"), /\*\*Release version:\*\* `v([^`]+)`/, "README release version")
      ],
      [
        "README project status",
        capture(read("README.md"), /## Project Status\n\nEkho `v([^`]+)` is the release version\./, "README project status")
      ],
      ...workspace
    ];

    for (const [label, actual] of surfaces) {
      expect(actual, label).toBe(expected);
    }
  });

  it("serves the relay version from version.ts only, with no second copy to drift (#97)", () => {
    // GET /, /metrics and the A2A agent card used to carry three literals.
    // The GET / body lives in service-info.ts so it can be tested without starting the server.
    expect(read("packages/relay/src/service-info.ts")).toMatch(/service: "ekho-relay",\s*version: RELAY_VERSION,/);
    expect(read("packages/relay/src/server.ts")).toMatch(/app\.get\("\/", async \(\) => serviceInfo\(/);
    for (const rel of ["packages/relay/src/server.ts", "packages/relay/src/service-info.ts", "packages/relay/src/metrics.ts", "packages/relay/src/a2a/agent-card.ts"]) {
      const source = read(rel);
      expect(source, rel).toMatch(/import \{[^}]*\bRELAY_VERSION\b[^}]*\} from "\.{1,2}\/(?:\.\.\/)?version";/);
      expect(source, rel).not.toMatch(/RELAY_VERSION = "/);
      expect(source, rel).not.toMatch(/version: "\d+\.\d+\.\d+"/);
    }
  });

  // The newest dated section of a changelog is the one for this version, and
  // a section is looked up by its own number so older claims stay pinned.
  const section = (rel: string, version: string): string => {
    const found = read(rel)
      .split(/^## \[/m)
      .find((chunk) => chunk.startsWith(`${version}] - `));
    expect(found, `${rel} [${version}] section`).toBeTruthy();
    return found!;
  };
  const unpublishedLanguage = /not yet published|release candidate|is a candidate|is released|now (?:live|available) on npm/i;

  it("keeps the current release copy truthful and publication-neutral", () => {
    const changelog = read("CHANGELOG.md").split(/^## \[/m)[2];
    expect(changelog, "current version changelog section").toBeTruthy();
    expect(changelog).toMatch(new RegExp(`^${expected.replace(/\./g, "\\.")}\\] - \\d{4}-\\d{2}-\\d{2}\\n`));
    expect(changelog).toContain("(part of #198, PR #230; the issue stays open)");
    expect(changelog).toContain("The relay, Node SDK, MCP connector and Hermes plugin carry a version number change only.");
    expect(changelog).toContain("There is no new migration, setting or API change.");
    expect(changelog).not.toMatch(/(?:closes|fixes|resolves|completes) #198/i);
    expect(changelog).not.toMatch(unpublishedLanguage);

    const readme = read("README.md");
    expect(readme).toContain(`## Project Status\n\nEkho \`v${expected}\` is the release version.`);
    expect(readme).not.toMatch(/current release candidate|not yet published|is a candidate|is released/i);
    expect(readme).toContain(
      `**Release version:** \`v${expected}\` makes the OpenClaw plugin's reload hand-off warning count unreadable hand-off entries (part of #198, PR #230).`
    );
  });

  it("keeps the 0.9.0 release copy generic", () => {
    const changelog = section("CHANGELOG.md", "0.9.0");
    expect(changelog).toMatch(
      /\] - \d{4}-\d{2}-\d{2}\n\nRelay, Hermes plugin, Node SDK, OpenClaw plugin and MCP connector update: security fixes, relay delivery phase reporting \(#155 slice, PR #176\) and the other changes listed below\./
    );

    // Security copy is one generic bullet: the heading, the bullet, then the
    // next heading. No further description belongs in release notes.
    const security = changelog.split(/^### /m).find((chunk) => chunk.startsWith("Security\n"));
    expect(security, "Security section").toBeTruthy();
    const securityLines = security!.split("\n").filter((line) => line.trim());
    expect(securityLines).toHaveLength(2);
    // Exact match: text appended to the generic bullet fails here.
    expect(securityLines[1]).toBe(
      "- **Security fixes.** Security fixes in the relay (including its bundled ShieldCortex bridge) and in the Hermes plugin are included in this release."
    );

    // The delivery phase slice (#176) is relay-side storage and read-back only:
    // the copy must name the route and migration, say adapters do not report
    // yet, and must not present #155 as finished or an ack as an answer.
    expect(changelog).toContain("`POST /v1/delivery-phases`");
    expect(changelog).toContain("`026_delivery_phase_reports.sql`");
    expect(changelog).toContain("`027_phase_clamp_flags_and_counters.sql`");
    expect(changelog).toContain("`028_agent_reported_identity.sql`");
    expect(changelog).toContain("`029_events_conversation_indexes.sql`");
    expect(changelog).toContain("`GET /v1/messages/{id}/status`");
    expect(changelog).toContain("SDK callers can post delivery phase reports, but no bundled adapter sends them.");
    expect(changelog).toContain("The reply-latency issue (#155) remains open.");
    expect(changelog).toContain("it does not establish that the output answered the delivery");
    expect(changelog).toContain("still means received, not answered");
    expect(changelog).not.toMatch(/(?:closes|fixes|resolves|completes) #155/i);

    // No rollback promise for migration 026.
    expect(changelog).toContain("does not reverse the migration and makes no rollback claim");
    expect(changelog).not.toMatch(/roll(?:ing)? ?back[^.]*\bis safe\b/i);

    // This release carries SDK, OpenClaw plugin and MCP connector changes, so
    // no "no changes" sentence may come back.
    expect(changelog).toContain("The Node SDK, OpenClaw plugin and MCP connector carry changes in this release");
    expect(changelog).not.toMatch(/have no code changes in this release|No OpenClaw plugin, Node SDK or MCP connector update is needed/);

    // The README intro still tells an operator coming from before 0.9.0 what to do.
    const readme = read("README.md");
    expect(readme).toContain("`v0.9.0` added relay delivery phase reporting (#155 slice, PR #176) and security fixes.");
    const intro = readme.split("## How it works")[0];
    expect(intro).toContain("Upgrade the relay to apply migrations 026 to 029.");
    expect(intro).not.toMatch(/have no code changes in this release/);
    expect(intro).toContain("No bundled adapter sends these reports.");
    expect(intro).toContain("Node SDK callers can submit them");
    expect(intro).toContain("they do not establish that a delivery was answered");
    expect(intro).not.toMatch(/(?:closes|fixes|resolves|completes) #155/i);
  });

  it("keeps each package's current changelog section truthful about this release", () => {
    const rootHeading = section("CHANGELOG.md", expected).split("\n", 1)[0];
    const says: Record<string, string> = {
      "packages/sdk/CHANGELOG.md": "has no Node SDK code changes beyond the version number",
      "packages/openclaw-plugin/CHANGELOG.md": "changes the OpenClaw plugin only",
      "packages/mcp-connector/CHANGELOG.md": "has no MCP connector code changes beyond the version number"
    };
    for (const [rel, marker] of Object.entries(says)) {
      const text = section(rel, expected);
      expect(text.split("\n", 1)[0], rel).toBe(rootHeading);
      expect(text, rel).toMatch(/^[^\n]*\n\nVersion kept in step with the relay: /);
      expect(text, rel).toContain(marker);
      expect(text, rel).toContain("part of #198, PR #230");
      expect(text, rel).not.toMatch(/(?:closes|fixes|resolves|completes) #198/i);
      expect(text, rel).not.toMatch(unpublishedLanguage);
    }
  });

  it("keeps each package's 0.9.0 changelog section truthful", () => {
    const rootHeading = section("CHANGELOG.md", "0.9.0").split("\n", 1)[0];

    // The SDK, OpenClaw plugin and MCP connector each changed in 0.9.0;
    // each section says what it carries (a marker from its own entries), never
    // claims "no changes", and stays generic about the security fixes.
    const carries: Record<string, string> = {
      "packages/sdk/CHANGELOG.md": "(#97)",
      "packages/openclaw-plugin/CHANGELOG.md": "#192",
      "packages/mcp-connector/CHANGELOG.md": "(#97)"
    };
    for (const rel of ["packages/sdk/CHANGELOG.md", "packages/openclaw-plugin/CHANGELOG.md", "packages/mcp-connector/CHANGELOG.md"]) {
      const text = section(rel, "0.9.0");
      expect(text.split("\n", 1)[0], rel).toBe(rootHeading);
      expect(text, rel).toMatch(/^[^\n]*\n\nVersion kept in step with the relay: /);
      expect(text, rel).not.toMatch(/No (?:SDK|OpenClaw plugin|MCP connector) changes\.|update is required/);
      expect(text, rel).toContain(carries[rel]);
      expect(text, rel).toContain("security fixes in the relay and the Hermes plugin");
      expect(text, rel).toContain("#155 slice, PR #176");
      expect(text, rel).toContain("migration 026");
      expect(text, rel).not.toMatch(/(?:closes|fixes|resolves|completes) #155/i);
      expect(text, rel).not.toMatch(unpublishedLanguage);
    }
    expect(section("packages/sdk/CHANGELOG.md", "0.9.0")).toContain("`EkhoAgentClient.reportDeliveryPhases` posts delivery phase reports to `POST /v1/delivery-phases`");
    expect(section("packages/openclaw-plugin/CHANGELOG.md", "0.9.0")).toContain(
      "The plugin does not send delivery phase reports in this release."
    );
  });

  it("does not mark the npm publish step continue-on-error", () => {
    // Since 0.4.9 one step publishes both packages and skips a version that is
    // already on the registry. Skipping a verifiably published version is the
    // only tolerated non-publish; a failed publish must still fail the release.
    const workflow = read(".github/workflows/release.yml");
    const step = workflow.split(/^\s+- name:\s*/m).find((chunk) =>
      chunk.startsWith("Publish to npm")
    );
    expect(step, "npm publish step").toBeTruthy();
    expect(step).toContain("@drakon-systems/ekho-sdk");
    expect(step).toContain("@drakon-systems/ekho-openclaw-plugin");
    const keys = step!
      .split("\n")
      .map((line) => line.trim())
      .filter((line) => line && !line.startsWith("#"));
    expect(keys.some((line) => /^continue-on-error\s*:/.test(line))).toBe(false);
  });
});
