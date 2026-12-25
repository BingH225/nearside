// A single fixed JWE profile (RFC 7516). Never infer algorithms or key locations from a letter.
const utf8 = new TextEncoder();
const rsa = { name:"RSA-OAEP", hash:"SHA-256" };
const keySpec = n => ({ e:"AQAB", kty:"RSA", n });

const encode = bytes => btoa(String.fromCharCode(...new Uint8Array(bytes)))
  .replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");

function decode(s, size) {
  if (s?.length !== Math.ceil(size*4/3)) throw new Error("长度不符");
  const bytes = Uint8Array.from(atob(s.replaceAll("-", "+").replaceAll("_", "/")), ch => ch.charCodeAt(0));
  if (encode(bytes) !== s) throw new Error("编码不符");
  return bytes;
}

export async function createRecipient() {
  const pair = await crypto.subtle.generateKey({
    ...rsa, modulusLength:3072, publicExponent:new Uint8Array([1,0,1]),
  }, false, ["wrapKey", "unwrapKey"]);
  const { n } = await crypto.subtle.exportKey("jwk", pair.publicKey);
  return { n, privateKey:pair.privateKey };
}

async function header(n) {
  const modulus = decode(n, 384);
  if (modulus[0] < 128 || !(modulus.at(-1) & 1)) throw new Error("收件端无效");
  const kid = encode(await crypto.subtle.digest("SHA-256", utf8.encode(JSON.stringify(keySpec(n)))));
  return encode(utf8.encode(JSON.stringify({ alg:"RSA-OAEP-256", enc:"A256GCM", kid })));
}

function validate(note) {
  if (typeof note !== "string" || !note.trim() || [...note].length > 500 ||
      /[\u0000-\u0008\u000b\u000c\u000e-\u001f\ud800-\udfff]/u.test(note)) throw new Error("请写 1 到 500 个字");
}

export async function seal(n, note) {
  validate(note);
  const bytes = new Uint8Array(2048).fill(32);
  bytes.set(utf8.encode(JSON.stringify(note)));
  const prefix = await header(n);
  const recipient = await crypto.subtle.importKey("jwk", keySpec(n), rsa, false, ["wrapKey"]);
  const key = await crypto.subtle.generateKey({ name:"AES-GCM", length:256 }, true, ["encrypt"]);
  const wrapped = await crypto.subtle.wrapKey("raw", key, recipient, rsa);
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const cipher = await crypto.subtle.encrypt({ name:"AES-GCM", iv, additionalData:utf8.encode(prefix) }, key, bytes);
  return [prefix, encode(wrapped), encode(iv), encode(cipher.slice(0,-16)), encode(cipher.slice(-16))].join(".");
}

export async function unseal({ n, privateKey }, envelope) {
  const parts = envelope.split(".");
  const [prefix, wrapped, iv, ciphertext, tag] = parts;
  if (parts.length !== 5 || prefix !== await header(n)) throw new Error("收件端不匹配");
  const key = await crypto.subtle.unwrapKey("raw", decode(wrapped,384), privateKey, rsa,
    { name:"AES-GCM" }, false, ["decrypt"]);
  if (key.algorithm.length !== 256) throw new Error("内容密钥长度不符");
  const bytes = new Uint8Array(2064);
  bytes.set(decode(ciphertext,2048));
  bytes.set(decode(tag,16), 2048);
  const value = await crypto.subtle.decrypt({
    name:"AES-GCM", iv:decode(iv,12), additionalData:utf8.encode(prefix),
  }, key, bytes);
  const note = JSON.parse(new TextDecoder("utf-8", { fatal:true }).decode(value));
  validate(note);
  return note;
}
