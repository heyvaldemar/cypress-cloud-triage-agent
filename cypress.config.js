// The Cypress project: one spec against the orders page in app/, served by
// Cypress's own file server, so no web server is needed.
//
// After the run, the results go to out/cypress-results.json. That file is
// what this repository has instead of Cypress Cloud on kind: the triage
// stack's Cloud MCP stand-in serves the failures from it, and the CI trigger
// builds the run.completed payload from it (scripts/results-to-run.py).
// With a recorded run (`cypress run --record`), Cypress Cloud holds the same
// failures and the real Cloud MCP serves them.
//
// In the cluster (ADR 7) the same project runs in a spec Job, from a
// read-only image volume, and RESULTS_URL is set: Cypress then writes only
// under /tmp, and the results go to the results door with the Job's token
// for that door, never to a file. The door names the run from the Job and
// signs the delivery; nothing here holds a secret.
const fs = require("fs");
const path = require("path");
const { defineConfig } = require("cypress");

const RESULTS_URL = process.env.RESULTS_URL;
const RESULTS_TOKEN = "/var/run/secrets/results/token";

async function report(results) {
  // The resolved config is not results, and it carries the environment.
  const { config, ...rest } = results;
  try {
    const answer = await fetch(RESULTS_URL, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: "Bearer " + fs.readFileSync(RESULTS_TOKEN, "utf8").trim(),
      },
      body: JSON.stringify(rest),
      signal: AbortSignal.timeout(30000),
    });
    const said = await answer.json().catch(() => ({}));
    console.log("results door: HTTP %d %s", answer.status, said.decision || "");
  } catch (e) {
    console.log("results door: not reached (%s)", e.name);
  }
}

module.exports = defineConfig({
  ...(RESULTS_URL && {
    downloadsFolder: "/tmp/cypress/downloads",
    screenshotsFolder: "/tmp/cypress/screenshots",
    videosFolder: "/tmp/cypress/videos",
  }),
  e2e: {
    specPattern: "cypress/e2e/**/*.cy.js",
    supportFile: false,
    video: false,
    screenshotOnRunFailure: false,
    retries: 0,
    setupNodeEvents(on) {
      on("after:run", async (results) => {
        if (RESULTS_URL) {
          return report(results);
        }
        const out = path.join(__dirname, "out");
        fs.mkdirSync(out, { recursive: true });
        fs.writeFileSync(path.join(out, "cypress-results.json"), JSON.stringify(results, null, 2));
      });
    },
  },
});
