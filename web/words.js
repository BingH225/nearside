// A literal word may occur in either input. The table belongs to this dialog only.
const tags = ["〔甲〕", "〔乙〕", "〔丙〕", "〔丁〕"];
const token = /〔[甲乙丙丁]〕/gu;

export function maskDraft(scene, intent, words) {
  if (!words.length) return { scene, intent };
  if (words.length > tags.length) throw new Error("一次最多选四个词。");
  if (words.some(w => !w.trim() || w.length > 60 || /[\r\n\u0000-\u001f\ud800-\udfff]/u.test(w))) {
    throw new Error("请选一行里不超过 60 个字的完整词。");
  }
  if (/[〔〕]/u.test(scene + intent)) throw new Error("原文里已有代号括号，请先换掉。");
  const longest = words.slice().sort((a, b) => b.length - a.length);
  const pattern = new RegExp(longest.map(w => w.replace(/[.*+?^$()|[\]\\{}]/g, "\\$&")).join("|"), "gu");
  const hide = text => text.replace(pattern, word => tags[words.indexOf(word)]);
  const result = {scene: hide(scene), intent: hide(intent)};
  if (words.some(w => result.scene.includes(w) || result.intent.includes(w))) {
    throw new Error("选词和代号冲突，请另选。");
  }
  if (result.scene.length > 600 || result.intent.length > 300) throw new Error("换成代号后太长，请缩短。");
  return result;
}

export function restoreDraft(text, maskedIntent, words) {
  const expected = maskedIntent.match(token);
  if (!expected || expected.join("") !== text.match(token)?.join("")) return null;
  if (expected.some(tag => !words[tags.indexOf(tag)])) return null;
  if (/[〔〕]/u.test(text.replace(token, ""))) return null;
  const result = text.replace(token, tag => words[tags.indexOf(tag)]);
  return result.length <= 600 ? result : null;
}

export function alias(index) { return tags[index]; }
