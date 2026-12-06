// The probe's knocking is in its config, before any test; this is the one
// test Cypress needs to run at all.
describe("the probe", () => {
  it("ran", () => {
    expect(true).to.equal(true);
  });
});
