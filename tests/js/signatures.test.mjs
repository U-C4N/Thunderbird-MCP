import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { fakeSandbox, loadExperiment, loadScript, runInContext } from "./harness.mjs";

function plainFixture(options = {}) {
  const calls = [];
  const state = { identityId: "id2", isPlainText: true, plainTextBody: "-- \nİmza" };
  const browser = {
    tbx: {
      async appInfo() { return { draftEditorSupported: true }; },
      async invoke(method, params) {
        assert.equal(method, "identities.signatureInfo");
        assert.equal(params.identityId, "id2");
        return { expected: true, ...options };
      },
    },
    compose: {
      async beginNew(details) {
        calls.push("begin");
        assert.equal(details.identityId, "id2");
        assert.ok(!("body" in details || "plainTextBody" in details));
        return { id: 42 };
      },
      async getComposeDetails() { return { ...state }; },
      async setComposeDetails(id, patch) { Object.assign(state, patch); },
      async saveMessage() { calls.push("save"); return { messages: [{ id: 56 }] }; },
    },
    messages: { saveMessage() { assert.fail("headless save bypassed the signature"); } },
    tabs: { async remove() { calls.push("close"); } },
  };
  class DOMParser {
    parseFromString() { return { body: { querySelectorAll: () => [] } }; }
  }
  const ctx = loadScript("background/registry.js", { browser, DOMParser });
  runInContext(ctx, "background/handlers/compose.js");
  runInContext(ctx, "background/handlers/signatures.js");
  return {
    calls, state, browser, api: ctx.tbxSignatures,
    save: (params = {}) => ctx.tbxRegistry.invoke("compose.save", {
      identityId: "id2", body: "Hello", ...params,
    }),
  };
}

describe("signature-aware drafts", () => {
  it("keeps the native signature by default, even on a headless-capable build", async () => {
    const f = plainFixture();
    const result = await f.save();
    assert.equal(result.signatureStatus, "included");
    assert.equal(f.state.plainTextBody, "Hello\n\n-- \nİmza");
    assert.deepEqual(f.calls, ["begin", "save", "close"]);
  });

  it("never saves a missing, changed or mismatched signature", async () => {
    for (const kind of ["missing", "wrong identity", "ignored patch"]) {
      const f = plainFixture();
      if (kind === "missing") f.state.plainTextBody = "";
      if (kind === "wrong identity") f.state.identityId = "id3";
      if (kind === "ignored patch") f.browser.compose.setComposeDetails = async () => {};
      await assert.rejects(f.save(), /Cannot safely preserve/);
      assert.deepEqual(f.calls, ["begin", "close"]);
    }
  });

  it("prevents saving against a broken source and supports explicit omission", async () => {
    const f = plainFixture({ problem: "SIGNATURE_FILE_MISSING" });
    await assert.rejects(f.save(), ex => ex.code === "SIGNATURE_FILE_MISSING");
    assert.ok(!f.calls.includes("save"));
    assert.equal((await f.save({ signatureMode: "none" })).signatureStatus, "omitted");
    assert.equal(f.state.plainTextBody, "Hello");
  });

  it("does not double a caller-supplied signature", async () => {
    const f = plainFixture();
    await f.save({ body: "Text\n\n-- \nİmza" });
    assert.equal(f.state.plainTextBody, "Text\n\n-- \nİmza");
  });

  it("removes the reply quote independently of the sender signature", async () => {
    const f = plainFixture();
    f.state.plainTextBody = "Yesterday:\n> original\n\n-- \nİmza";
    f.browser.compose.beginNew = async () => ({ id: 2 });
    const read = f.browser.compose.getComposeDetails;
    f.browser.compose.getComposeDetails = id => id === 2 ?
      { identityId: "id2", isPlainText: true, plainTextBody: "-- \nİmza" } : read();
    await f.api.fresh(42, f.state, "reply", { body: "Reply", quoteOriginal: false });
    assert.equal(f.state.plainTextBody, "Reply\n\n-- \nİmza");
  });

  it("never treats another sender's forwarded signature as the user's", async () => {
    const f = plainFixture({ expected: false });
    f.state.plainTextBody = "Forwarded\n-- \nOther";
    await f.api.fresh(42, f.state, "forward", { body: "Hello", quoteOriginal: false });
    assert.equal(f.state.plainTextBody, "Hello");
  });

  it("retains the reviewed signature after an identity preference changes", async () => {
    const f = plainFixture();
    const before = { identityId: "id2", body: "Previous\r\n-- \r\nOld" };
    const changes = { body: "Current" };
    assert.equal(await f.api.update(before, changes, "preserve"), "preserved");
    assert.equal(changes.body, "Current\n\n-- \nOld");
    assert.equal(await f.api.update(before, changes, "preserve"), "preserved");
    assert.equal(changes.body, "Current\n\n-- \nOld");
    assert.deepEqual(f.calls, []);
  });

  it("refuses ambiguous replacements before a write, permits explicit replacement", async () => {
    const f = plainFixture();
    const before = { identityId: "id2", body: "Previous\n-- \nA\n-- \nB" };
    await assert.rejects(f.api.update(before, { body: "New" }, "preserve"),
      ex => ex.code === "DUPLICATE_SIGNATURE");
    assert.equal(await f.api.update(before, { body: "New" }, "replace"), "replaced");
  });
});

describe("private diagnostic facts", () => {
  it("reports repeated console errors without console text or sender details", async () => {
    const globals = fakeSandbox();
    globals.Ci = { nsIScriptError: { warningFlag: 1 } };
    const error = { message: "SMTP rejected secret@example.invalid",
      QueryInterface: () => ({ flags: 0, timeStamp: Date.now() }) };
    globals.Services.console = { getMessageArray: () => [error, error] };
    const ctx = loadExperiment(globals, { modules: ["admin"] });
    const report = await ctx.TBX_TEST_HOOKS.core.handlers["admin.doctor"]();
    assert.equal(report.console[0].area, "smtp");
    assert.equal(report.console[0].count, 2);
    assert.equal(report.console[0].repeated, true);
    assert.ok(!JSON.stringify(report).includes("secret"));
  });
  it("distinguishes inline text from a file and respects reply/forward settings", () => {
    const ctx = loadExperiment(fakeSandbox(), { modules: ["identities"] });
    const sender = { key: "id2", htmlSigText: "private", htmlSigFormat: true,
      attachSignature: false, sigOnReply: true, sigOnForward: false };
    assert.equal(ctx.tbxSignatureInfo(sender, "reply").expected, true);
    assert.equal(ctx.tbxSignatureInfo(sender, "forward").expected, false);
    assert.equal(ctx.tbxSignatureInfo(sender).source, "html");
    sender.attachSignature = true;
    assert.equal(ctx.tbxSignatureInfo(sender).problem, "SIGNATURE_SOURCE_MISMATCH");
    assert.ok(!JSON.stringify(ctx.tbxSignatureInfo(sender)).includes("private"));
  });
});
