/* Discord-flavoured markdown -> safe HTML.
 *
 * Every piece of user text is escaped; HTML is only ever produced by this file. Code, mentions,
 * emoji, links and timestamps are rendered first into a "stash" and referenced by placeholders,
 * so formatting characters inside them cannot be re-interpreted.
 *
 * Works in the browser (window.DiscordMarkdown) and in Node (module.exports) for the tests.
 */
(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory();
  else root.DiscordMarkdown = factory();
})(typeof self !== "undefined" ? self : this, function () {
  "use strict";

  const esc = (s) => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");

  function safeUrl(url) {
    try {
      const u = new URL(url);
      return u.protocol === "http:" || u.protocol === "https:" ? u.href : null;
    } catch (e) { return null; }
  }

  const PH = (i) => "\u0001" + i + "\u0002";
  const PH_RE = /\u0001(\d+)\u0002/g;

  function formatTimestamp(seconds, style) {
    const d = new Date(seconds * 1000);
    if (isNaN(d)) return "Invalid date";
    const f = (opts) => new Intl.DateTimeFormat(undefined, opts).format(d);
    switch (style) {
      case "t": return f({ hour: "numeric", minute: "2-digit" });
      case "T": return f({ hour: "numeric", minute: "2-digit", second: "2-digit" });
      case "d": return f({ dateStyle: "short" });
      case "D": return f({ dateStyle: "long" });
      case "F": return f({ dateStyle: "full", timeStyle: "short" });
      case "R": return relativeTime(seconds);
      default: return f({ dateStyle: "long", timeStyle: "short" });
    }
  }

  function relativeTime(seconds, now) {
    const diff = seconds - (now === undefined ? Date.now() / 1000 : now);
    const units = [["year", 31536000], ["month", 2592000], ["day", 86400], ["hour", 3600],
                   ["minute", 60], ["second", 1]];
    const rtf = new Intl.RelativeTimeFormat(undefined, { numeric: "auto" });
    for (const [unit, size] of units) {
      if (Math.abs(diff) >= size || unit === "second") return rtf.format(Math.round(diff / size), unit);
    }
    return "";
  }

  const EMOJI_ONLY = /^(?:<a?:\w+:\d+>|\p{Extended_Pictographic}(?:\uFE0F|\u200D\p{Extended_Pictographic}|\p{Emoji_Modifier})*\uFE0F?|\s)+$/u;
  function isJumbo(text) {
    const t = (text || "").trim();
    if (!t || !EMOJI_ONLY.test(t)) return false;
    return (t.match(/<a?:\w+:\d+>|\p{Extended_Pictographic}/gu) || []).length <= 27;
  }

  /* ctx: { users: {id: name}, roles: {id: {name, color}}, channels: {id: name},
   *        emojiUrl(id, animated) -> url | null } */
  function render(input, ctx) {
    ctx = ctx || {};
    const stash = [];
    const keep = (html) => { stash.push(html); return PH(stash.length - 1); };
    let text = String(input == null ? "" : input).replace(/[\u0001\u0002]/g, "");

    // 1. code (nothing inside is interpreted)
    text = text.replace(/```(?:([\w+#-]+)\n)?([\s\S]*?)```/g, (m, lang, code) =>
      keep('<pre class="md-code"><code' + (lang ? ' data-lang="' + esc(lang) + '"' : "") + ">" +
           esc(code.replace(/^\n|\n$/g, "")) + "</code></pre>"));
    text = text.replace(/(`{1,2})(?!`)([^\n]*?[^`\n])\1(?!`)/g, (m, ticks, code) =>
      keep('<code class="md-inline-code">' + esc(code) + "</code>"));

    // 2. backslash escapes
    text = text.replace(/\\([\\*_~|`>#\-\[\]()<])/g, (m, ch) => keep(esc(ch)));

    // 3. entities: mentions, emoji, timestamps, links
    text = text.replace(/<@!?(\d+)>/g, (m, id) => {
      const name = (ctx.users || {})[id];
      return keep('<span class="mention">@' + esc(name || "unknown-user") + "</span>");
    });
    text = text.replace(/<@&(\d+)>/g, (m, id) => {
      const role = (ctx.roles || {})[id];
      const style = role && role.color ? ' style="color:' + esc(role.color) +
        ";background:" + esc(role.color) + '1f"' : "";
      return keep('<span class="mention role"' + style + ">@" + esc(role ? role.name : "deleted-role") + "</span>");
    });
    text = text.replace(/<#(\d+)>/g, (m, id) => {
      const name = (ctx.channels || {})[id];
      return name !== undefined
        ? keep('<a class="mention" href="#/channel/' + esc(id) + '">#' + esc(name) + "</a>")
        : keep('<span class="mention">#unknown-channel</span>');
    });
    text = text.replace(/@(everyone|here)\b/g, (m, w) => keep('<span class="mention">@' + w + "</span>"));
    text = text.replace(/<(a?):(\w+):(\d+)>/g, (m, anim, name, id) => {
      const src = ctx.emojiUrl ? ctx.emojiUrl(id, anim === "a") : null;
      return keep(src
        ? '<img class="emoji" src="' + esc(src) + '" alt=":' + esc(name) + ':" title=":' + esc(name) + ':" loading="lazy">'
        : '<span class="emoji-missing">:' + esc(name) + ":</span>");
    });
    text = text.replace(/<t:(-?\d+)(?::([tTdDfFR]))?>/g, (m, secs, style) =>
      keep('<span class="timestamp" title="' + esc(formatTimestamp(+secs, "F")) + '">' +
           esc(formatTimestamp(+secs, style)) + "</span>"));
    const link = (href, label) => {
      const safe = safeUrl(href);
      return safe ? keep('<a href="' + esc(safe) + '" target="_blank" rel="noopener noreferrer nofollow">' + label + "</a>")
                  : null;
    };
    text = text.replace(/\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g, (m, label, url) =>
      link(url, esc(label)) || m);
    text = text.replace(/<(https?:\/\/[^\s>]+)>/g, (m, url) => link(url, esc(url)) || m);
    text = text.replace(/(^|[^\w"'=])(https?:\/\/[^\s<>]+)/g, (m, pre, raw) => {
      let url = raw, tail = "";
      const trailing = /[.,;:!?'"]+$/.exec(url);
      if (trailing) { tail = trailing[0]; url = url.slice(0, -tail.length); }
      while (url.endsWith(")") && (url.match(/\)/g) || []).length > (url.match(/\(/g) || []).length) {
        tail = ")" + tail; url = url.slice(0, -1);
      }
      const html = link(url, esc(url));
      return html ? pre + html + tail : m;
    });

    // 4. block structure, on the still-unescaped text
    const lines = text.split("\n");
    const blocks = [];
    let i = 0;
    while (i < lines.length) {
      const line = lines[i];
      let m;
      if ((m = /^>>> ?([\s\S]*)$/.exec(line))) {
        blocks.push({ type: "quote", lines: [m[1]].concat(lines.slice(i + 1)) });
        break;
      } else if (/^> ?/.test(line)) {
        const quoted = [];
        while (i < lines.length && /^> ?/.test(lines[i])) quoted.push(lines[i++].replace(/^> ?/, ""));
        blocks.push({ type: "quote", lines: quoted });
        continue;
      } else if ((m = /^(#{1,3}) +(.+)$/.exec(line))) {
        blocks.push({ type: "h" + m[1].length, lines: [m[2]] });
      } else if ((m = /^-# +(.+)$/.exec(line))) {
        blocks.push({ type: "small", lines: [m[1]] });
      } else if (/^[-*] +\S/.test(line) || /^\d+\. +\S/.test(line)) {
        const ordered = /^\d+\./.test(line);
        const items = [];
        const re = ordered ? /^\d+\. +/ : /^[-*] +/;
        while (i < lines.length && re.test(lines[i]) && /\S/.test(lines[i].replace(re, ""))) {
          items.push(lines[i++].replace(re, ""));
        }
        blocks.push({ type: ordered ? "ol" : "ul", lines: items });
        continue;
      } else if ((m = /^\u0001(\d+)\u0002$/.exec(line.trim())) && stash[+m[1]].startsWith("<pre")) {
        blocks.push({ type: "raw", lines: [line.trim()] });      // a code block stands on its own
      } else {
        const last = blocks[blocks.length - 1];
        if (last && last.type === "p") last.lines.push(line); else blocks.push({ type: "p", lines: [line] });
      }
      i++;
    }

    // 5. inline emphasis (on escaped text)
    const inline = (s) => {
      s = esc(s);
      s = s.replace(/\*\*\*(?!\s)([\s\S]+?)(?<!\s)\*\*\*/g, "<strong><em>$1</em></strong>");
      s = s.replace(/\*\*(?!\s)([\s\S]+?)(?<!\s)\*\*/g, "<strong>$1</strong>");
      s = s.replace(/__(?!\s)([\s\S]+?)(?<!\s)__/g, "<u>$1</u>");
      s = s.replace(/\*(?![\s*])([\s\S]+?)(?<![\s*])\*/g, "<em>$1</em>");
      s = s.replace(/(^|[^\w])_(?![\s_])([\s\S]+?)(?<![\s_])_(?!\w)/g, "$1<em>$2</em>");
      s = s.replace(/~~(?!\s)([\s\S]+?)(?<!\s)~~/g, "<s>$1</s>");
      s = s.replace(/\|\|(?!\s)([\s\S]+?)(?<!\s)\|\|/g, '<span class="spoiler">$1</span>');
      return s;
    };
    const para = (ls) => ls.map(inline).join("<br>");
    let html = blocks.map((b) => {
      switch (b.type) {
        case "quote": return '<blockquote class="md-quote">' + para(b.lines) + "</blockquote>";
        case "h1": case "h2": case "h3": return '<div class="md-' + b.type + '">' + inline(b.lines[0]) + "</div>";
        case "small": return '<div class="md-small">' + inline(b.lines[0]) + "</div>";
        case "ul": return "<ul>" + b.lines.map((l) => "<li>" + inline(l) + "</li>").join("") + "</ul>";
        case "ol": return "<ol>" + b.lines.map((l) => "<li>" + inline(l) + "</li>").join("") + "</ol>";
        case "raw": return b.lines[0];
        default: return '<div class="md-p">' + para(b.lines) + "</div>";
      }
    }).join("");

    // 6. put the stashed pieces back (they may nest, e.g. a link containing emoji)
    for (let depth = 0; depth < 4 && PH_RE.test(html); depth++) {
      PH_RE.lastIndex = 0;
      html = html.replace(PH_RE, (m, n) => stash[+n]);
    }
    PH_RE.lastIndex = 0;
    return html.replace(/<div class="md-p"><\/div>/g, "");
  }

  return { render, esc, safeUrl, formatTimestamp, relativeTime, isJumbo };
});
