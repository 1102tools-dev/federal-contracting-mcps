import assert from "node:assert/strict";
import {test} from "node:test";
import {changedWords} from "../src/word-diff.ts";
import {trimChangeHistory} from "../src/tools.ts";

const CUT = "\n... [diff truncated]";
const stored = (a: string, b: string) => `--- previous\n+++ 2026-12-08\n@@ -1 +1 @@\n-${a}\n+${b}`;
const long = Array.from({length: 1500}, (_, i) => `word${i}`).join(" ");
const one = (a: string, b: string) => changedWords([{diff: stored(a, b), oldLength: a.length, newLength: b.length}])[0];

test("a one-word edit in a long description shows only that word and a few around it", () => {
  assert.equal(one(long, long.replace("word700", "changed")), "... word690 word691 word692 word693 word694 word695 word696 word697 word698 word699 [-word700-] {+changed+} word701 word702 word703 word704 ...");
});

test("insertions, deletions, separate edits, rewrites and spacing-only edits", () => {
  assert.equal(one("a b c", "a b c d"), "a b c {+d+}");
  assert.equal(one("a b c d", "b c d"), "[-a-] b c d");
  assert.equal(one("due 5 Dec x x x x x x x cost 1", "due 9 Dec x x x x x x x cost 2"), "due [-5-] {+9+} Dec x x x ...\nDec x x x x x x x cost [-1-] {+2+}");
  assert.equal(one("old scope", "entirely new text"), "[-old scope-] {+entirely new text+}");
  assert.equal(one("a  b", "a b"), "[only spacing or line breaks changed]");
});

test("every word removed or added is shown, on random edits", () => {
  let seed = 7;
  const rnd = (n: number) => (seed = (seed * 1103515245 + 12345) % 2147483648) % n;
  for (let t = 0; t < 300; t++) {
    const a = Array.from({length: 5 + rnd(60)}, () => `w${rnd(12)}`), b = [...a];
    for (let e = 0; e <= rnd(8); e++) b.splice(rnd(b.length + 1), rnd(3), ...Array.from({length: rnd(3)}, () => `n${rnd(5)}`));
    const out = one(a.join(" "), b.join(" "));
    const net = new Map<string, number>();
    for (const w of a) net.set(w, (net.get(w) ?? 0) - 1);
    for (const w of b) net.set(w, (net.get(w) ?? 0) + 1);
    for (const m of out.matchAll(/\[-(.*?)-\]/g)) for (const w of m[1].split(" ")) net.set(w, (net.get(w) ?? 0) + 1);
    for (const m of out.matchAll(/\{\+(.*?)\+\}/g)) for (const w of m[1].split(" ")) net.set(w, (net.get(w) ?? 0) - 1);
    assert.ok([...net.values()].every(n => n === 0), `${a.join(" ")} -> ${b.join(" ")}: ${out}`);
  }
});

test("a cut-off diff is completed from the current description or a neighboring change", () => {
  const v1 = long, v2 = long.replace("word1400", "second"), v3 = v2.replace("word1450", "third");
  const cut = (a: string, b: string) => stored(a, b).slice(0, 16000) + CUT;
  const changes = [
    {diff: cut(v2, v3), oldLength: v2.length, newLength: v3.length},
    {diff: cut(v1, v2), oldLength: v1.length, newLength: v2.length},
  ];
  const [newest, older] = changedWords(changes, v3);
  assert.match(newest, /^\.\.\. word1440 .*word1449 \[-word1450-\] \{\+third\+\}/);
  assert.match(older, /^\.\.\. word1390 .*word1399 \[-word1400-\] \{\+second\+\}/);
  assert.ok(!newest.includes("not stored") && !older.includes("not stored"));
});

test("a cut-off diff that cannot be completed says so and does not invent removals", () => {
  const out = changedWords([{diff: stored(long, long.replace("word20 ", "changed ")).slice(0, 16000) + CUT, oldLength: long.length, newLength: long.length + 1}])[0];
  assert.match(out, /\[-word20-\] \{\+changed\+\}/);
  assert.match(out, /later changes in this edit were not stored/);
  assert.equal(out.match(/\[-/g)?.length, 1);
});

test("lookups trim the diff and leave other tracked changes alone", () => {
  const deadline = {notice_id: "a", changed_fields: ["response_deadline"], old_values: {response_deadline: "x"}, new_values: {response_deadline: "y"}};
  const answer = trimChangeHistory({found: true, description: "a b d", revision_history: [
    deadline, {notice_id: "b", changed_fields: ["description"], old_values: {description_length: 5}, new_values: {description_length: 5}, description_diff: stored("a b c", "a b d")},
  ]});
  assert.deepEqual(answer.revision_history[0], deadline);
  assert.equal(answer.revision_history[1].description_diff, "a b [-c-] {+d+}");
  const plain = {found: true};
  assert.equal(trimChangeHistory(plain), plain);
});
