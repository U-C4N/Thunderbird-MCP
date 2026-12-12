/* Signature-aware composition. A signature belongs to one identity and to
 * the outer message only. Never take one from a quoted correspondent. */
var tbxSignatures = (() => {
  const QUOTED = 'blockquote, .moz-forward-container, [data-moz-quote], [_moz_quote]';
  const PROTECTED = QUOTED + ', .moz-cite-prefix, .moz-signature';
  const normal = (text) => String(text || "").replace(/\r\n?/g, "\n").trim();
  const parse = (html) => new DOMParser().parseFromString(html || "", "text/html");

  function refuse(code = "SIGNATURE_UNVERIFIED") {
    throw tbxError.blocked(
      "Cannot safely preserve the sender signature. Check the identity with tb_doctor " +
      "and review the draft in Thunderbird. No save was requested.", null, { code }
    );
  }

  async function info(identityId, kind = "new") {
    if (!browser.tbx) {
      throw tbxError.unsupported("Signature handling needs the 1.5 bridge. Run tbmcp install-addon.",
        { code: "UNSUPPORTED_CAPABILITY" });
    }
    try {
      return await browser.tbx.invoke("identities.signatureInfo", { identityId, kind });
    } catch (ex) {
      throw tbxError.fromWire(ex) || ex;
    }
  }

  function signatures(doc) {
    return [...doc.body.querySelectorAll(".moz-signature")].filter(
      node => !node.closest(QUOTED) && !node.parentElement?.closest(".moz-signature")
    );
  }

  function textOf(node) {
    const copy = node.cloneNode(true);
    for (const br of copy.querySelectorAll("br")) br.replaceWith("\n");
    return normal(copy.textContent);
  }

  function signature(doc) {
    const nodes = signatures(doc);
    if (nodes.length > 1) refuse("DUPLICATE_SIGNATURE");
    return nodes[0] || null;
  }

  function hasContent(node) {
    return node && (textOf(node) || node.querySelector("img"));
  }

  function fingerprint(node) {
    if (!node) return null;
    // Ignore only serializer whitespace. Keep link targets, style and images.
    return node.outerHTML.replace(/>\s+</g, "><").replace(/\r\n/g, "\n");
  }

  function checkHTML(actual, expected) {
    const saved = parse(actual);
    const target = parse(expected);
    if (fingerprint(signature(saved)) !== fingerprint(signature(target)) ||
        textOf(saved.body) !== textOf(target.body)) {
      refuse();
    }
  }

  function checkText(actual, expected) {
    if (normal(actual) !== normal(expected)) refuse();
  }

  function plainSignature(value, known = "") {
    const text = normal(value);
    const hits = [...text.matchAll(/^-- \n/gm)];
    if (hits.length > 1) refuse("DUPLICATE_SIGNATURE");
    const at = hits[0]?.index;
    if (at !== undefined) return text.slice(at);
    known = normal(known);
    return known && (text === known || text.endsWith("\n" + known)) ? known : "";
  }

  // A native signature-only editor lets us recover the exact text even
  // when the separator is suppressed. Never adopt a user's editor.
  async function render(identityId, html) {
    const data = await info(identityId);
    if (!data.expected || data.problem) refuse(data.problem || "SIGNATURE_MISSING");
    const tab = await browser.compose.beginNew({ identityId, isPlainText: !html });
    try {
      const details = await browser.compose.getComposeDetails(tab.id);
      if (details.identityId !== identityId || details.isPlainText === html) refuse();
      if (!html) {
        const value = normal(details.plainTextBody);
        if (!value) refuse("SIGNATURE_MISSING");
        return value;
      }
      const node = signature(parse(details.body));
      if (!hasContent(node)) refuse("SIGNATURE_MISSING");
      if (node.querySelector('[src^="cid:" i]')) refuse("DRAFT_UNSUPPORTED_MIME");
      return node;
    } finally {
      await tbxCompose.closeTab(tab.id);
    }
  }

  function join(...parts) {
    return parts.map(normal).filter(Boolean).join("\n\n");
  }

  function mergeHTML(doc, body, isHtml, onTop, editing) {
    const incoming = parse(isHtml ? body : tbxCompose.htmlFromText(body));
    const supplied = signature(incoming);
    const existing = signature(doc);
    if (supplied && existing) {
      if (fingerprint(supplied) !== fingerprint(existing)) refuse("DUPLICATE_SIGNATURE");
      supplied.remove();
    }
    // A complete document copied from draft_get may include the quote too.
    if (incoming.body.querySelector(QUOTED) && doc.body.querySelector(QUOTED)) {
      refuse("DRAFT_QUOTE_CONFLICT");
    }
    const protectedNodes = [...doc.body.children].filter(node => node.matches(PROTECTED));
    if (editing) {
      // Nested markers make replacing the surrounding authored text ambiguous.
      for (const node of doc.body.querySelectorAll(PROTECTED)) {
        if (!protectedNodes.some(parent => parent.contains(node))) refuse();
      }
      for (const node of [...doc.body.childNodes]) {
        if (!protectedNodes.includes(node)) node.remove();
      }
    }
    const anchor = onTop ? doc.body.firstChild : existing || null;
    if (anchor && anchor.parentNode !== doc.body) refuse();
    for (const node of [...incoming.body.childNodes]) doc.body.insertBefore(node, anchor);
    return doc.documentElement.outerHTML;
  }

  async function fresh(tabId, current, kind, params) {
    const omit = params.signatureMode === "none";
    if (params.identityId && current.identityId !== params.identityId) refuse("IDENTITY_MISMATCH");
    const config = await info(current.identityId, kind);
    const expected = !omit && config.expected;
    if (expected && config.problem) refuse(config.problem);
    const quoted = kind !== "new" && params.quoteOriginal !== false;
    const onTop = kind !== "reply" || config.replyOnTop !== 0 || !quoted;
    const doc = parse(current.body);
    const node = signature(doc);
    const patch = { isPlainText: current.isPlainText };
    if (current.isPlainText) {
      const original = normal(current.plainTextBody);
      let sig = node ? textOf(node) : kind === "new" && config.expected ? original : "";
      // An unmarked '-- ' in a forward can belong to the original sender.
      // Only remove a block that matches the actual identity at a boundary.
      if (!sig && config.expected && !config.problem && kind !== "new" && original) {
        const known = await render(current.identityId, false);
        if (original === known || original.startsWith(known + "\n") ||
            original.endsWith("\n" + known)) sig = known;
      }
      if ((expected || (omit && config.expected && quoted && !config.problem)) && !sig) {
        refuse("SIGNATURE_MISSING");
      }
      let rest = quoted ? original : "";
      if (quoted && sig) {
        const at = rest.indexOf(sig);
        if (at < 0 || at !== rest.lastIndexOf(sig)) refuse();
        rest = rest.slice(0, at) + rest.slice(at + sig.length);
      }
      let text = params.isHtml ? textOf(parse(params.body).body) : normal(params.body);
      if (sig && !omit && (text === sig || text.endsWith("\n" + sig))) text = text.slice(0, -sig.length);
      if (expected && plainSignature(text)) refuse("DUPLICATE_SIGNATURE");
      const add = omit ? "" : sig;
      patch.plainTextBody = !onTop ? join(rest, text, add) :
        config.belowQuote ? join(text, rest, add) : join(text, add, rest);
    } else {
      if (expected && !hasContent(node)) refuse("SIGNATURE_MISSING");
      if (omit) node?.remove();
      if (!quoted) doc.body.replaceChildren(...(node && !omit ? [node] : []));
      patch.body = mergeHTML(doc, params.body || "", params.isHtml, onTop, false);
    }
    await browser.compose.setComposeDetails(tabId, patch);
    const after = await browser.compose.getComposeDetails(tabId);
    if (after.identityId !== current.identityId || after.isPlainText !== current.isPlainText) {
      refuse("IDENTITY_MISMATCH");
    }
    if (current.isPlainText) checkText(after.plainTextBody, patch.plainTextBody);
    else checkHTML(after.body, patch.body);
    return omit ? "omitted" : expected ? "included" : "not_required";
  }

  async function update(before, changes, mode) {
    if (!["preserve", "add", "replace"].includes(mode)) throw tbxError.usage("Invalid signatureMode");
    if (mode === "replace") {
      if (!("body" in changes)) throw tbxError.usage("replace requires body");
      return "replaced";
    }
    const config = await info(before.identityId);
    const add = mode === "add";
    const edit = "body" in changes;
    let found;
    if (before.bodyIsHtml) {
      const doc = parse(before.body);
      let sig = signature(doc);
      found = Boolean(sig);
      if (!found && add) {
        sig = await render(before.identityId, true);
        const quote = doc.body.querySelector(".moz-cite-prefix, blockquote, .moz-forward-container");
        if (quote && !config.belowQuote) quote.before(sig);
        else doc.body.append(sig);
      }
      if (edit) {
        const quote = doc.body.querySelector(QUOTED);
        const onTop = !quote || config.replyOnTop !== 0;
        changes.body = mergeHTML(doc, changes.body, true, onTop, true);
      } else if (!found && add) changes.body = doc.documentElement.outerHTML;
    } else {
      let sig = plainSignature(before.body);
      if (!sig && config.expected && !config.problem && (config.suppressSeparator || add)) {
        sig = plainSignature(before.body, await render(before.identityId, false));
      }
      found = Boolean(sig);
      if ((edit || (add && !found)) && /^>/m.test(before.body)) refuse("DRAFT_QUOTE_CONFLICT");
      if (!sig && add) sig = await render(before.identityId, false);
      if (sig && (edit || !found)) {
        const body = changes.body ?? before.body;
        const supplied = plainSignature(body, sig);
        if (supplied && supplied !== sig) refuse("DUPLICATE_SIGNATURE");
        changes.body = supplied ? body : join(body, sig);
      }
    }
    return found ? "preserved" : add ? "added" : "missing";
  }

  return { fresh, update, info, checkHTML, plainSignature };
})();
