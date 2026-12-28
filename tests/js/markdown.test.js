"use strict";
const test = require("node:test");
const assert = require("node:assert");
const MD = require("../../src/viewer/markdown.js");

const ctx = {
  users: { 1: "alice", 2: "<img src=x>" },
  roles: { 5: { name: "Mods", color: "#e91e63" } },
  channels: { 10: "general" },
  emojiUrl: (id) => "/media/" + id,
};
const render = (text) => MD.render(text, ctx);

for (const [input, expected] of [
  ["**bold**", "<strong>bold</strong>"],
  ["*italic*", "<em>italic</em>"],
  ["__under__", "<u>under</u>"],
  ["~~gone~~", "<s>gone</s>"],
  ["||secret||", '<span class="spoiler">secret</span>'],
  ["# Title", '<div class="md-h1">Title</div>'],
  ["> quoted", '<blockquote class="md-quote">quoted</blockquote>'],
  ["- a\n- b", "<ul><li>a</li><li>b</li></ul>"],
  ["1. a\n2. b", "<ol><li>a</li><li>b</li></ol>"],
  ["`**x**`", '<code class="md-inline-code">**x**</code>'],
  ["\\*not italic\\*", "*not italic*"],
  ["<@1>", '<span class="mention">@alice</span>'],
  ["<#10>", '<a class="mention" href="#/channel/10">#general</a>'],
  ["<@&5>", "@Mods"],
  ["<a:party:99>", 'src="/media/99"'],
  ["<t:0:d>", 'class="timestamp"'],
]) {
  test("renders " + JSON.stringify(input), () => assert.ok(render(input).includes(expected), render(input)));
}

test("code blocks are not interpreted", () => {
  const html = render("```js\n**a** <b>\n```");
  assert.ok(html.includes("**a** &lt;b&gt;"));
});

test("links keep trailing punctuation outside", () => {
  const html = render("see https://example.com/a_(b).");
  assert.ok(html.includes('href="https://example.com/a_(b)"'));
  assert.ok(html.endsWith("</a>.</div>"));
});

for (const attack of [
  "<script>alert(1)</script>",
  "<img src=x onerror=alert(1)>",
  "[x](javascript:alert(1))",
  'https://example.com/"onmouseover="alert(1)',
  "<@2>",
  "\u00010\u0002 `code`",
  '```"><script>\n```',
]) {
  test("is safe against " + JSON.stringify(attack), () => {
    const html = render(attack);
    assert.ok(!/<script|<img src=x|href="javascript:|" ?onmouseover="/i.test(html), html);
    assert.ok(!/[\u0001\u0002]/.test(html));
  });
}

test("safeUrl allows only http and https", () => {
  assert.strictEqual(MD.safeUrl("javascript:alert(1)"), null);
  assert.strictEqual(MD.safeUrl("data:text/html,x"), null);
  assert.ok(MD.safeUrl("https://example.com"));
});

test("jumbo emoji", () => {
  assert.ok(MD.isJumbo("😀 <:a:1>"));
  assert.ok(!MD.isJumbo("hi 😀"));
});
