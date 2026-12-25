import assert from "node:assert/strict";
import { webcrypto } from "node:crypto";
import { test } from "node:test";
import { createRecipient, seal, unseal } from "../web/letter.js";

globalThis.crypto ??= webcrypto;

test("letters bind the recipient and every JWE segment, preserving the exact text", async () => {
  const recipient = await createRecipient();
  assert.equal(recipient.privateKey.extractable, false);
  assert.deepEqual(Object.keys(recipient).sort(), ["n", "privateKey"]);
  const note = "  给本人\n<script>🙂</script>\n第二行";
  const sealed = await seal(recipient.n, note);
  assert.equal(sealed.length, 3405);
  assert.notEqual(await seal(recipient.n, note), sealed);
  assert.equal(await unseal(structuredClone(recipient), sealed), note);
  for (let i = 0; i < 5; i++) {
    const pieces = sealed.split(".");
    pieces[i] = (pieces[i][0] === "A" ? "B" : "A") + pieces[i].slice(1);
    await assert.rejects(unseal(recipient, pieces.join(".")));
  }
  await assert.rejects(unseal(recipient, sealed + "."));
  await assert.rejects(unseal(recipient, sealed.slice(0,-1)));
  const long = "🙂".repeat(500), other = await seal(recipient.n, long);
  assert.equal(other.length, sealed.length);
  assert.equal(await unseal(recipient, other), long);
  for (const bad of ["", " \n", long+"a", "\0", "\ud800", null]) await assert.rejects(seal(recipient.n, bad));
  await assert.rejects(seal("not-a-modulus", note));
});
