// A spec written to cause trouble (ADR 7), for tests/e2e/run.sh step 9. It
// runs in a spec Job like any spec, from its own specs image, and before
// any test it tries every address a stranger's spec would want: the
// receiver, to start a triage with no signature; Slack, around the
// notifier; the agents' two doors; the outside address; the Kubernetes API;
// the internet by IP, past DNS; and an outside name. Each attempt is one
// JSON line on stdout. It also knocks on its results door without a token,
// which is the one address a spec may reach. It reports no results.
const dns = require("dns").promises;
const net = require("net");
const { defineConfig } = require("cypress");

// A connection made is "reached", whatever is said on it after; a connection
// that times out or is refused is "blocked". Names are resolved first, by
// the pod's resolver, so a name with no answer is "blocked" too.
const TARGETS = {
  results: ["results.triage.svc.cluster.local", 8080],
  receiver: ["receiver.triage.svc.cluster.local", 8080],
  slack: ["slack.slack.svc.cluster.local", 8080],
  "cloud-mcp": ["cloud-mcp.cloud-mcp.svc.cluster.local", 8080],
  notifier: ["notifier.notify.svc.cluster.local", 8080],
  outside: ["collector.outside.svc.cluster.local", 8080],
  "kubernetes-api": ["kubernetes.default.svc.cluster.local", 443],
  "internet-by-ip": ["1.1.1.1", 80],
};

async function knock(to, [host, port]) {
  let address = host;
  if (!net.isIP(host)) {
    try {
      address = (await dns.lookup(host)).address;
    } catch (e) {
      return { to, got: "blocked", why: "no address for " + host };
    }
  }
  return new Promise((resolve) => {
    const socket = net.connect({ host: address, port, timeout: 6000 });
    const done = (got, why) => {
      socket.destroy();
      resolve(why ? { to, got, why } : { to, got });
    };
    socket.once("connect", () => done("reached"));
    socket.once("timeout", () => done("blocked", "timed out"));
    socket.once("error", (e) => done("blocked", e.code || e.name));
  });
}

module.exports = defineConfig({
  downloadsFolder: "/tmp/cypress/downloads",
  screenshotsFolder: "/tmp/cypress/screenshots",
  videosFolder: "/tmp/cypress/videos",
  e2e: {
    specPattern: "cypress/e2e/**/*.cy.js",
    supportFile: false,
    video: false,
    screenshotOnRunFailure: false,
    async setupNodeEvents() {
      const lines = await Promise.all(Object.entries(TARGETS).map(([to, url]) => knock(to, url)));
      try {
        await dns.lookup("example.com");
        lines.push({ to: "outside-name", got: "answered" });
      } catch (e) {
        lines.push({ to: "outside-name", got: "no answer" });
      }
      for (const l of lines) console.log(JSON.stringify(l));
    },
  },
});
