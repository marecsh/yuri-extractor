/* Archive viewer: a small, read-only, Discord-like front end.
 * No frameworks, no build step, no inline event handlers (the page is served with a strict CSP).
 * All text goes through textContent or DiscordMarkdown.render, which escapes everything.
 */
(function () {
  "use strict";
  const MD = window.DiscordMarkdown;
  const SEARCH = window.ArchiveSearch;
  const CDN = "https://cdn.discordapp.com";
  const GROUP_MS = 7 * 60 * 1000;
  const NORMAL_TYPES = new Set(["default", "reply", "chat_input_command", "context_menu_command"]);
  const SYSTEM_ICONS = {
    new_member: "\u279C", pins_add: "\uD83D\uDCCC", premium_guild_subscription: "\uD83D\uDC8E",
    premium_guild_tier_1: "\uD83D\uDC8E", premium_guild_tier_2: "\uD83D\uDC8E", premium_guild_tier_3: "\uD83D\uDC8E",
    thread_created: "\uD83E\uDDF5", thread_starter_message: "\uD83E\uDDF5", channel_name_change: "\u270F\uFE0F",
    channel_icon_change: "\uD83D\uDDBC\uFE0F", recipient_add: "\u279C", recipient_remove: "\u2190",
    call: "\uD83D\uDCDE", guild_stream: "\uD83D\uDCFA", poll_result: "\uD83D\uDCCA",
  };
  const AVATAR_COLORS = ["#5865f2", "#747f8d", "#3ba55c", "#faa61a", "#ed4245", "#eb459e"];
  const CHANNEL_ICONS = { text: "#", news: "\uD83D\uDCE2", forum: "\uD83D\uDCAC", media: "\uD83D\uDDBC\uFE0F",
                          voice: "\uD83D\uDD0A", stage_voice: "\uD83D\uDD0A" };

  const $ = (sel) => document.querySelector(sel);
  const els = {
    list: $("#channel-list"), messages: $("#messages"), title: $("#channel-title"), topic: $("#channel-topic"),
    panel: $("#side-panel"), date: $("#jump-date"), jump: $("#jump-latest"), search: $("#search-input"), lightbox: $("#lightbox"),
  };
  const state = {
    guild: null, tree: null, nodes: new Map(), mentions: { users: {}, roles: {}, channels: {} },
    view: null, token: 0, panel: null, current: null, galleryKind: "", galleryToken: 0, searchToken: 0, collapsed: new Set(),
  };

  // ------------------------------------------------------------------------ helpers
  function h(tag, props, ...children) {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(props || {})) {
      if (v === undefined || v === null || v === false) continue;
      if (k === "class") e.className = v;
      else if (k === "text") e.textContent = v;
      else if (k === "html") e.innerHTML = v;            // only ever fed by MD.render / constants
      else if (k === "style") e.style.cssText = v;
      else e.setAttribute(k, v === true ? "" : v);
    }
    for (const c of children.flat()) if (c) e.append(c);
    return e;
  }

  async function api(path) {
    const res = await fetch(path, { headers: { Accept: "application/json" } });
    let body = null;
    try { body = await res.json(); } catch (e) { /* not json */ }
    if (!res.ok) throw new Error((body && body.error) || ("HTTP " + res.status));
    return body;
  }

  const pad = (n) => String(n).padStart(2, "0");
  const dayKey = (d) => d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate());
  const clock = (d) => new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit" }).format(d);
  function stamp(iso) {
    const d = new Date(iso), now = new Date();
    const yesterday = new Date(now.getTime() - 864e5);
    if (dayKey(d) === dayKey(now)) return "Today at " + clock(d);
    if (dayKey(d) === dayKey(yesterday)) return "Yesterday at " + clock(d);
    return new Intl.DateTimeFormat(undefined, { dateStyle: "short" }).format(d) + " " + clock(d);
  }
  const fullDate = (d) => new Intl.DateTimeFormat(undefined, { dateStyle: "long" }).format(d);
  function fileSize(n) {
    if (!n && n !== 0) return "";
    const units = ["B", "KB", "MB", "GB"];
    let i = 0, v = n;
    while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
    return (i === 0 ? v : v.toFixed(v >= 10 ? 0 : 1)) + " " + units[i];
  }
  const hueOf = (id) => AVATAR_COLORS[Number(BigInt(String(id).replace(/\D/g, "") || "0") % 6n)];

  function avatar(user, cls) {
    if (user.avatar) {
      return h("img", { class: cls + " avatar", src: user.avatar, alt: "", loading: "lazy",
                        "data-id": user.id, "data-name": user.name });
    }
    return fallbackAvatar(user.id, user.name, cls);
  }
  function fallbackAvatar(id, name, cls) {
    return h("div", { class: cls + " avatar avatar-fallback", style: "background:" + hueOf(id),
                      text: (name || "?").trim().charAt(0).toUpperCase() });
  }

  function mdContext() {
    const files = (state.guild && state.guild.emoji_files) || {};
    return {
      users: state.mentions.users, roles: state.mentions.roles, channels: state.mentions.channels,
      emojiUrl: (id, animated) => files[id] ||
        (state.guild && state.guild.offline ? null : CDN + "/emojis/" + id + "." + (animated ? "gif" : "png")),
    };
  }
  const markdown = (text) => MD.render(text || "", mdContext());

  function mergeMentions(m) {
    if (!m) return;
    Object.assign(state.mentions.users, m.users);
    Object.assign(state.mentions.roles, m.roles);
    Object.assign(state.mentions.channels, m.channels);
  }

  // ------------------------------------------------------------------ channel list
  function indexTree(tree) {
    state.nodes.clear();
    for (const c of tree.channels) {
      state.nodes.set(c.id, c);
      state.mentions.channels[c.id] = c.name;
      for (const t of c.threads) {
        state.nodes.set(t.id, Object.assign({ type: "thread", parent: c }, t));
        state.mentions.channels[t.id] = t.name;
      }
    }
  }

  function renderChannelList() {
    const tree = state.tree;
    els.list.replaceChildren();
    const byCat = new Map();
    for (const c of tree.channels) {
      const key = c.category_id || "";
      if (!byCat.has(key)) byCat.set(key, []);
      byCat.get(key).push(c);
    }
    const section = (cat, items) => {
      const box = h("div", { class: "category" + (cat && state.collapsed.has(cat.id) ? " collapsed" : "") });
      if (cat) {
        box.append(h("div", { class: "category-name", "data-category": cat.id },
                     h("span", { class: "chev", text: "\u25BE" }), h("span", { text: cat.name })));
      }
      const inner = h("div", { class: "category-items" });
      for (const c of items) {
        inner.append(channelRow(c));
        if (c.type !== "forum" && c.type !== "media") {
          for (const t of c.threads) inner.append(channelRow(t, true));
        }
      }
      box.append(inner);
      return box;
    };
    if (byCat.has("")) els.list.append(section(null, byCat.get("")));
    for (const cat of tree.categories) {
      if (byCat.has(cat.id)) els.list.append(section(cat, byCat.get(cat.id)));
    }
  }

  function channelRow(node, isThread) {
    const icon = isThread ? "\u21B3" : (node.private ? "\uD83D\uDD12" : CHANNEL_ICONS[node.type] || "#");
    return h("div", {
      class: "channel" + (isThread ? " thread" : "") + (node.archived ? " archived" : ""),
      "data-channel": node.id, role: "treeitem", title: node.message_count + " messages",
    }, h("span", { class: "hash", text: icon }), h("span", { class: "name", text: node.name }));
  }

  function markActive(id) {
    for (const row of els.list.querySelectorAll(".channel.active")) row.classList.remove("active");
    const row = els.list.querySelector('.channel[data-channel="' + id + '"]');
    if (row) { row.classList.add("active"); row.scrollIntoView({ block: "nearest" }); }
  }

  // ---------------------------------------------------------------------- messages
  const isSystem = (m) => !NORMAL_TYPES.has(m.type);

  function compactWith(m, prev) {
    if (!prev || isSystem(m) || isSystem(prev) || m.reference) return false;
    if (m.author.id !== prev.author.id || m.author.name !== prev.author.name) return false;
    const a = new Date(m.created_at), b = new Date(prev.created_at);
    return a - b < GROUP_MS && dayKey(a) === dayKey(b);
  }

  function buildRows(m, prev) {
    const rows = [];
    const d = new Date(m.created_at);
    if (!prev || dayKey(new Date(prev.created_at)) !== dayKey(d)) {
      rows.push(h("div", { class: "date-sep", "data-sep": m.id, text: fullDate(d) }));
    }
    rows.push(isSystem(m) ? systemRow(m) : messageRow(m, compactWith(m, prev)));
    return rows;
  }

  function systemRow(m) {
    const text = m.system_content || (m.author.name + " " + m.type.replace(/_/g, " "));
    const body = h("div", { class: "sys-text" });
    if (m.system_content) body.textContent = m.system_content; else body.textContent = text;
    return h("div", { class: "system", "data-id": m.id },
             h("span", { class: "sys-icon", text: SYSTEM_ICONS[m.type] || "\u2022" }), body,
             h("span", { class: "time", text: stamp(m.created_at) }));
  }

  function messageRow(m, compact) {
    const row = h("div", { class: "msg" + (compact ? "" : " first") + (m.pinned ? " pinned" : ""), "data-id": m.id });
    if (m.reference && !compact) row.append(replyBar(m.reference, m));
    if (compact) {
      row.append(h("span", { class: "gutter-time", text: clock(new Date(m.created_at)),
                             title: new Date(m.created_at).toLocaleString() }));
    } else {
      row.append(avatar(m.author, ""));
      const name = h("span", { class: "author", text: m.author.name, "data-user": m.author.id,
                               style: m.author.color ? "color:" + m.author.color : "" });
      const head = h("div", { class: "msg-head" }, name);
      if (m.author.webhook) head.append(h("span", { class: "tag", text: "Webhook" }));
      else if (m.author.bot) head.append(h("span", { class: "tag", text: "Bot" }));
      head.append(h("span", { class: "time", text: stamp(m.created_at), title: new Date(m.created_at).toLocaleString() }));
      if (m.pinned) head.append(h("span", { class: "pin-mark", title: "Pinned", text: "\uD83D\uDCCC" }));
      row.append(head);
    }
    row.append(...messageContent(m));
    return row;
  }

  function messageContent(m) {
    const out = [];
    if (m.content) {
      const body = h("div", { class: "msg-body" + (MD.isJumbo(m.content) ? " jumbo" : ""), html: markdown(m.content) });
      if (m.edited_at) {
        body.append(h("span", { class: "edited", text: " (edited)", title: new Date(m.edited_at).toLocaleString() }));
      }
      out.push(body);
    }
    if (m.forwarded && m.forwarded.length) out.push(...m.forwarded.map(forwardedBlock));
    if (m.attachments.length) out.push(h("div", { class: "attachments" }, m.attachments.map(attachmentEl)));
    if (m.stickers.length) out.push(h("div", { class: "stickers" }, m.stickers.map(stickerEl)));
    if (m.embeds.length) out.push(h("div", { class: "embeds" }, m.embeds.map(embedEl)));
    if (m.reactions.length) out.push(h("div", { class: "reactions" }, m.reactions.map(reactionEl)));
    return out;
  }

  function replyBar(ref) {
    if (!ref.found) {
      const text = ref.forward ? "Forwarded message" : "Original message was deleted or is not in the archive";
      return h("div", { class: "reply missing", text });
    }
    const user = { id: ref.author_id, name: ref.author, avatar: ref.avatar };
    const snippet = ref.snippet ? h("span", { class: "r-text", html: markdown(ref.snippet) })
      : h("span", { class: "r-text", text: ref.has_attachment ? "Click to see attachment" : "" });
    return h("div", { class: "reply", "data-jump-channel": ref.channel_id, "data-jump-message": ref.message_id },
             avatar(user, ""), h("span", { class: "r-name", text: "@" + ref.author }), snippet);
  }

  function forwardedBlock(snap) {
    const box = h("div", { class: "forwarded" }, h("div", { class: "f-label", text: "\u21AA Forwarded" }));
    if (snap.content) box.append(h("div", { class: "msg-body", html: markdown(snap.content) }));
    if (snap.attachments && snap.attachments.length) {
      box.append(h("div", { class: "attachments" }, snap.attachments.map(attachmentEl)));
    }
    if (snap.embeds && snap.embeds.length) box.append(h("div", { class: "embeds" }, snap.embeds.map(embedEl)));
    return box;
  }

  function attachmentKind(a) {
    const ct = (a.content_type || "").split(";")[0].toLowerCase();
    const ext = (a.filename.split(".").pop() || "").toLowerCase();
    if ((ct.startsWith("image/") && ct !== "image/svg+xml") || ["png", "jpg", "jpeg", "gif", "webp", "avif", "bmp"].includes(ext)) return "image";
    if (ct.startsWith("video/") || ["mp4", "webm", "mov", "m4v", "ogv"].includes(ext)) return "video";
    if (ct.startsWith("audio/") || ["mp3", "wav", "ogg", "oga", "m4a", "flac", "opus", "aac"].includes(ext)) return "audio";
    return "file";
  }
  const FILE_ICONS = { zip: "\uD83D\uDDDC\uFE0F", rar: "\uD83D\uDDDC\uFE0F", "7z": "\uD83D\uDDDC\uFE0F", pdf: "\uD83D\uDCD5", txt: "\uD83D\uDCDD",
                       doc: "\uD83D\uDCDD", docx: "\uD83D\uDCDD", psd: "\uD83C\uDFA8", mid: "\uD83C\uDFB9" };

  function attachmentEl(a) {
    const kind = attachmentKind(a);
    const src = a.file || (MD.safeUrl(a.url || "") || null);
    const ext = (a.filename.split(".").pop() || "").toLowerCase();
    const sizeLabel = fileSize(a.size);
    if (src && kind === "image") {
      const img = h("img", { class: "att-img" + (a.spoiler ? " spoilered" : ""), src, alt: a.description || a.filename,
                             loading: "lazy", "data-lightbox": "1" });
      return reserve(img, a.width, a.height, 480, 350);
    }
    if (src && kind === "video") {
      return reserve(h("video", { class: "att-video", src, controls: true, preload: "metadata" }), a.width, a.height, 480, 350);
    }
    const icon = kind === "audio" ? "\uD83C\uDFB5" : kind === "video" ? "\uD83C\uDFAC" : kind === "image" ? "\uD83D\uDDBC\uFE0F" : (FILE_ICONS[ext] || "\uD83D\uDCC4");
    const meta = h("div", { class: "meta" });
    let player = null;
    if (a.file) meta.append(h("a", { class: "fname", href: a.file, download: a.filename, text: a.filename }));
    else meta.append(h("span", { class: "fname", text: a.filename }));
    meta.append(h("div", { class: "fsize", text: sizeLabel }));
    if (!a.file) {
      meta.append(h("div", { class: "note", text: "Not downloaded" }));
      const remote = MD.safeUrl(a.url || "");
      if (remote) meta.append(h("a", { class: "note", href: remote, target: "_blank", rel: "noopener noreferrer", text: "Original link (may have expired)" }));
    }
    if (src && kind === "audio") player = h("audio", { src, controls: true, preload: "metadata" });
    return h("div", { class: "att-card" + (kind === "audio" ? " audio" : "") + (a.file ? "" : " missing") },
             h("span", { class: "ficon", text: icon }), meta, player);
  }

  function stickerEl(s) {
    const src = s.file || MD.safeUrl(s.url || "");
    if (!src || s.format === "lottie") return h("div", { class: "att-card" }, h("span", { class: "ficon", text: "\uD83C\uDFF7\uFE0F" }), h("span", { text: "Sticker: " + s.name }));
    return h("img", { class: "sticker", src, alt: s.name, title: s.name, loading: "lazy" });
  }

  function reactionEl(r) {
    const src = r.file || (r.url && MD.safeUrl(r.url));
    const emoji = r.emoji_id
      ? (src ? h("img", { class: "emoji", src, alt: ":" + r.name + ":" }) : h("span", { text: ":" + r.name + ":" }))
      : h("span", { text: r.name });
    const who = r.users && r.users.length ? r.users.join(", ") + (r.count > r.users.length ? " and " + (r.count - r.users.length) + " more" : "") : (r.emoji_id ? ":" + r.name + ":" : r.name);
    return h("div", { class: "reaction" + (r.me ? " me" : ""), title: who }, emoji, h("span", { class: "n", text: r.count }));
  }

  // Gives media its final size before it loads, so that loading does not move the page.
  function reserve(el, width, height, maxWidth, maxHeight) {
    if (width > 0 && height > 0) {
      const scale = Math.min(1, maxWidth / width, maxHeight / height);
      el.style.width = Math.round(width * scale) + "px";
      el.style.height = "auto";
      el.style.aspectRatio = width + " / " + height;
    }
    return el;
  }

  // Remote embed media. Discord's proxy copy is tried if the original fails to load.
  function embedSources(o) {
    return [o && o.url, o && o.proxy_url].map((u) => u && MD.safeUrl(u)).filter(Boolean);
  }
  function embedMedia(tag, sources, props) {
    return h(tag, Object.assign({ src: sources[0], "data-fallback": sources[1], "data-embed-media": "1" }, props));
  }
  function externalLink(url, props, ...children) {
    return h("a", Object.assign({ href: url, target: "_blank", rel: "noopener noreferrer" }, props), ...children);
  }

  // Links to an image, GIF or video file are shown as the media itself, without a box.
  function bareEmbed(e) {
    if (e.type === "image") {
      const src = embedSources(e.image || e.thumbnail);
      const o = e.image || e.thumbnail || {};
      return src.length ? reserve(embedMedia("img", src, { class: "att-img", alt: e.url || "image", loading: "lazy", "data-lightbox": "1" }),
                                  o.width, o.height, 480, 350) : null;
    }
    const video = embedSources(e.video);
    if (!video.length) return null;
    const poster = embedSources(e.thumbnail)[0];
    if (e.type === "gifv") {
      const el = embedMedia("video", video, { class: "att-video", poster, loop: true, autoplay: true, playsinline: true });
      el.muted = true;                       // the attribute alone does not allow autoplay
      return reserve(el, e.video.width, e.video.height, 480, 350);
    }
    if (e.type === "video" && !e.provider && /\.(mp4|webm|mov|m4v|ogv)$/i.test(new URL(video[0]).pathname)) {
      return reserve(embedMedia("video", video, { class: "att-video", poster, controls: true, preload: "metadata" }),
                     e.video.width, e.video.height, 480, 350);
    }
    return null;                             // a player page (YouTube, ...): drawn as a card below
  }

  function embedEl(e) {
    const bare = bareEmbed(e);
    if (bare) return bare;
    const color = typeof e.color === "number" ? "#" + e.color.toString(16).padStart(6, "0") : "";
    const box = h("div", { class: "embed", style: color ? "--embed-color:" + color : "" });
    const img = (o) => (o && o.url && MD.safeUrl(o.url)) || null;
    const thumb = img(e.thumbnail);
    if (thumb && !e.video) { box.classList.add("has-thumb"); }
    if (e.provider && e.provider.name) box.append(h("div", { class: "e-provider", text: e.provider.name }));
    if (e.author && e.author.name) {
      const au = h("div", { class: "e-author" });
      if (img({ url: e.author.icon_url })) au.append(h("img", { src: img({ url: e.author.icon_url }), alt: "" }));
      const link = MD.safeUrl(e.author.url || "");
      au.append(link ? h("a", { href: link, target: "_blank", rel: "noopener noreferrer", text: e.author.name }) : h("span", { text: e.author.name }));
      box.append(au);
    }
    if (e.title) {
      const link = MD.safeUrl(e.url || "");
      box.append(h("div", { class: "e-title" }, link ? h("a", { href: link, target: "_blank", rel: "noopener noreferrer", html: markdown(e.title) }) : h("span", { html: markdown(e.title) })));
    }
    if (e.description) box.append(h("div", { class: "e-desc", html: markdown(e.description) }));
    if (e.fields && e.fields.length) {
      const grid = h("div", { class: "e-fields" });
      for (const f of e.fields) {
        grid.append(h("div", { class: "e-field" + (f.inline ? "" : " full") },
                      h("div", { class: "e-field-name", text: f.name }), h("div", { class: "e-field-value", html: markdown(f.value) })));
      }
      box.append(grid);
    }
    const images = embedSources(e.image), thumbs = embedSources(e.thumbnail);
    if (images.length) box.append(reserve(embedMedia("img", images, { class: "e-image", alt: "", loading: "lazy", "data-lightbox": "1" }),
                                          e.image.width, e.image.height, 440, 300));
    else if (e.video && thumbs.length) {
      // The page's security policy forbids third-party players, so playing opens the original site.
      const cover = reserve(embedMedia("img", thumbs, { class: "e-image", alt: "", loading: "lazy" }),
                            e.thumbnail.width, e.thumbnail.height, 440, 300);
      const link = MD.safeUrl(e.url || "");
      box.append(link ? externalLink(link, { class: "e-play", title: "Play on the original site" }, cover) : cover);
    }
    if (thumbs.length && !e.video) box.append(embedMedia("img", thumbs, { class: "e-thumb", alt: "", loading: "lazy" }));
    const foot = [e.footer && e.footer.text, e.timestamp && new Date(e.timestamp).toLocaleString()].filter(Boolean).join(" \u2022 ");
    if (foot) box.append(h("div", { class: "e-footer", text: foot }));
    if (!box.childElementCount) {            // nothing to draw: never leave an empty box
      const link = MD.safeUrl(e.url || "");
      box.append(link ? externalLink(link, { text: e.url }) : h("span", { class: "time", text: "Embed preview not available" }));
    }
    return box;
  }

  // ------------------------------------------------------------ windowed message list
  function newView(channelId) {
    if (resized) resized.disconnect();
    state.view = { channelId, msgs: [], rows: new Map(), hasBefore: false, hasAfter: false, loading: false };
    return state.view;
  }

  const rowHeights = new WeakMap();
  let atBottom = true;
  const resized = window.ResizeObserver && new ResizeObserver((entries) => {
    const box = els.messages, top = box.getBoundingClientRect().top;
    let shift = 0, changed = false;
    for (const { target } of entries) {
      if (!target.isConnected) continue;
      const height = target.offsetHeight, old = rowHeights.get(target);
      rowHeights.set(target, height);
      if (old === undefined || old === height) continue;
      changed = true;
      if (target.getBoundingClientRect().top < top) shift += height - old;
    }
    if (!changed) return;
    if (atBottom && state.view && !state.view.hasAfter) box.scrollTop = box.scrollHeight;
    else if (shift) box.scrollTop += shift;
  });

  function insertRows(view, msgs, where) {
    // where: "top" | "bottom". Builds with correct grouping against the neighbour message.
    const frag = document.createDocumentFragment();
    let prev = where === "bottom" ? view.msgs[view.msgs.length - 1] : null;
    let list = msgs;
    if (where === "top" && view.msgs.length) {      // the old first message may now group with the new last one
      const old = view.msgs[0];
      for (const el of view.rows.get(old.id) || []) el.remove();
      list = msgs.concat(old);
    }
    for (const m of list) {
      const rows = buildRows(m, prev);
      view.rows.set(m.id, rows);
      for (const r of rows) { frag.append(r); if (resized) resized.observe(r); }
      prev = m;
    }
    const anchor = els.messages.querySelector(".loader.top, .start-of-channel");
    if (where === "top") (anchor ? anchor.after(frag) : els.messages.prepend(frag));
    else { const bottom = els.messages.querySelector(".loader.bottom"); bottom ? bottom.before(frag) : els.messages.append(frag); }
    view.msgs = where === "top" ? msgs.concat(view.msgs) : view.msgs.concat(msgs);
  }

  function edgeMarkers(view, node) {
    for (const e of els.messages.querySelectorAll(".loader, .start-of-channel")) e.remove();
    if (view.hasBefore) els.messages.prepend(h("div", { class: "loader top", text: "Loading older messages\u2026" }));
    else els.messages.prepend(h("div", { class: "start-of-channel" },
      h("h2", { text: node.type === "thread" ? node.name : "Welcome to #" + node.name }),
      h("div", { class: "time", text: "This is the start of the archived " + (node.type === "thread" ? "thread." : "#" + node.name + " channel.") })));
    if (view.hasAfter) els.messages.append(h("div", { class: "loader bottom", text: "Loading newer messages\u2026" }));
    els.jump.hidden = !view.hasAfter;
  }

  async function openChannel(id, aroundId) {
    const node = state.nodes.get(id);
    if (!node) { showMessage("That channel is not in this archive."); return; }
    const token = ++state.token;
    markActive(node.type === "thread" ? node.id : id);
    renderTopbar(node);
    const changed = state.current !== id;
    state.current = id;
    const isForum = node.type === "forum" || node.type === "media";
    els.date.hidden = isForum;
    if (changed) els.date.value = "";
    if (changed && state.panel === "gallery") showGallery();
    document.body.classList.remove("sidebar-open");
    if (node.type === "forum" || node.type === "media") { newView(null); els.jump.hidden = true; return showForum(node); }
    const view = newView(id);
    if (state.panel === "pins") showPins();
    els.messages.replaceChildren(h("div", { class: "loader", text: "Loading\u2026" }));
    let data;
    try {
      data = await api("/api/channels/" + id + "/messages?limit=50" + (aroundId ? "&around=" + aroundId : ""));
    } catch (err) { if (token === state.token) showMessage("Could not load messages: " + err.message); return; }
    if (token !== state.token) return;                       // the user already moved on
    mergeMentions(data.mentions);
    els.messages.replaceChildren();
    view.hasBefore = data.has_before; view.hasAfter = data.has_after;
    if (!data.messages.length) {
      els.messages.append(h("div", { class: "empty", text: "No messages archived in this channel." }));
      els.jump.hidden = true;
      return;
    }
    insertRows(view, data.messages, "bottom");
    edgeMarkers(view, node);
    atBottom = !aroundId;
    if (aroundId) focusMessage(aroundId); else els.messages.scrollTop = els.messages.scrollHeight;
  }

  function showMessage(text) { els.messages.replaceChildren(h("div", { class: "empty", text })); }

  async function loadMore(direction) {
    const view = state.view;
    if (!view || !view.channelId || view.loading) return;
    if (direction === "before" ? !view.hasBefore : !view.hasAfter) return;
    view.loading = true;
    const token = state.token;
    const cursor = direction === "before" ? view.msgs[0].id : view.msgs[view.msgs.length - 1].id;
    try {
      const data = await api("/api/channels/" + view.channelId + "/messages?limit=50&" + direction + "=" + cursor);
      if (token !== state.token) return;
      mergeMentions(data.mentions);
      const box = els.messages, beforeHeight = box.scrollHeight, beforeTop = box.scrollTop;
      if (direction === "before") { view.hasBefore = data.has_before; insertRows(view, data.messages, "top"); }
      else { view.hasAfter = data.has_after; insertRows(view, data.messages, "bottom"); }
      edgeMarkers(view, state.nodes.get(view.channelId));
      if (direction === "before") box.scrollTop = beforeTop + (box.scrollHeight - beforeHeight);
    } catch (err) {
      console.error(err);
    } finally { view.loading = false; }
  }

  function focusMessage(id) {
    const row = els.messages.querySelector('[data-id="' + id + '"]');
    if (!row) return false;
    row.scrollIntoView({ block: "center" });
    row.classList.add("highlight");
    setTimeout(() => row.classList.remove("highlight"), 2500);
    return true;
  }

  function goTo(channelId, messageId) {
    const hash = "#/channel/" + channelId + (messageId ? "/" + messageId : "");
    if (location.hash === hash) route(); else location.hash = hash;   // same hash fires no event
  }

  // -------------------------------------------------------------------------- forum
  function showForum(node) {
    const box = h("div", { class: "forum" }, h("h2", { text: node.name }));
    if (node.topic) box.append(h("div", { class: "time", html: markdown(node.topic) }));
    if (!node.threads.length) box.append(h("div", { class: "empty", text: "No posts were archived in this forum." }));
    for (const t of node.threads) {
      const meta = h("div", { class: "p-meta" }, t.tags.map((x) => h("span", { class: "p-tag", text: x })),
        h("span", { text: t.message_count + " messages \u2022 " + new Date(t.created_at).toLocaleDateString() + (t.archived ? " \u2022 closed" : "") }));
      box.append(h("div", { class: "post", "data-channel": t.id }, h("div", { class: "p-title", text: t.name }), meta));
    }
    els.messages.replaceChildren(box);
  }

  // ------------------------------------------------------------------------ top bar
  function renderTopbar(node) {
    els.title.replaceChildren();
    if (node.type === "thread") {
      els.title.append(h("span", { class: "parent", text: "#" + node.parent.name + " \u203A" }), document.createTextNode("\uD83E\uDDF5 " + node.name));
    } else {
      els.title.textContent = (node.private ? "\uD83D\uDD12 " : (CHANNEL_ICONS[node.type] || "#") + " ") + node.name;
    }
    if (node.topic) { els.topic.innerHTML = markdown(node.topic); els.topic.title = node.topic; } else els.topic.replaceChildren();
    document.title = node.name + " \u2022 " + (state.guild ? state.guild.name : "Archive");
  }

  // -------------------------------------------------------------------- side panels
  function setPanel(name) {
    state.panel = name;
    els.panel.hidden = !name;
    $("#btn-pins").classList.toggle("on", name === "pins");
    $("#btn-gallery").classList.toggle("on", name === "gallery");
    $("#btn-members").classList.toggle("on", name === "members");
  }
  const togglePanel = (name, show) => { if (state.panel === name) setPanel(null); else { setPanel(name); show(); } };

  function panelMessage(m, withChannel) {
    const user = m.author;
    const head = h("div", { class: "pm-head" }, h("b", { text: user.name }), document.createTextNode(" \u2022 " + stamp(m.created_at) + (withChannel ? " \u2022 #" + m.channel_name : "")));
    const body = h("div", { class: "pm-body", html: markdown(m.content || (m.attachments.length ? "\uD83D\uDCCE " + m.attachments.map((a) => a.filename).join(", ") : (m.embeds.length ? "[embed]" : ""))) });
    return h("div", { class: "panel-msg", "data-jump-channel": m.channel_id, "data-jump-message": m.id }, head, body);
  }

  async function showPins() {
    const view = state.view;
    els.panel.replaceChildren(h("div", { class: "panel-title", text: "Pinned messages" }));
    if (!view || !view.channelId) { els.panel.append(h("div", { class: "empty", text: "Open a channel first." })); return; }
    try {
      const data = await api("/api/channels/" + view.channelId + "/messages?pinned=1");
      mergeMentions(data.mentions);
      if (!data.messages.length) els.panel.append(h("div", { class: "empty", text: "No pinned messages." }));
      for (const m of data.messages.reverse()) els.panel.append(panelMessage(m, false));
    } catch (err) { els.panel.append(h("div", { class: "empty", text: err.message })); }
  }

  // ------------------------------------------------------------------ media gallery
  function galleryTile(item) {
    const src = item.file || MD.safeUrl(item.url || "");
    const tile = h("div", { class: "tile" + (item.spoiler ? " spoilered" : "") });
    if (!src) {
      tile.classList.add("missing");
      tile.append(h("span", { text: "Not downloaded: " + item.filename }));
    } else if (item.kind === "image") {
      tile.append(h("img", { src, alt: item.filename, title: item.filename, loading: "lazy", "data-lightbox": "1" }));
    } else if (item.kind === "video") {
      tile.append(h("video", { src, controls: true, preload: "metadata", title: item.filename }));
    } else {
      tile.classList.add("wide");
      tile.append(h("span", { class: "fname", text: item.filename }), h("audio", { src, controls: true, preload: "none" }));
    }
    tile.append(h("button", { class: "tile-jump", title: "Jump to message", "aria-label": "Jump to message",
      "data-jump-channel": item.channel_id, "data-jump-message": item.message_id, text: "\u2197" }));
    return tile;
  }

  async function showGallery(before) {
    const token = ++state.galleryToken, channel = state.current, kind = state.galleryKind;
    if (!before) {
      const filters = [["", "All"], ["image", "Images"], ["video", "Video"], ["audio", "Audio"]].map(([k, label]) =>
        h("button", { class: "icon-btn" + (k === kind ? " on" : ""), "data-gallery-kind": k, text: label }));
      els.panel.replaceChildren(h("div", { class: "panel-title", text: "Media gallery" }),
        h("div", { class: "gallery-filters" }, filters), h("div", { class: "gallery" }));
    }
    if (!channel) return;
    const qs = new URLSearchParams({ kind });
    if (before) qs.set("before", before);
    const stale = () => token !== state.galleryToken || state.panel !== "gallery";
    try {
      const data = await api("/api/channels/" + channel + "/media?" + qs);
      if (stale()) return;
      els.panel.querySelector(".more")?.remove();
      const grid = els.panel.querySelector(".gallery");
      for (const item of data.items) grid.append(galleryTile(item));
      if (!data.items.length && !before) els.panel.append(h("div", { class: "empty", text: "No media in this channel." }));
      if (data.has_more) {
        els.panel.append(h("div", { class: "empty more" }, h("button", { class: "icon-btn",
          "data-gallery-more": data.items[data.items.length - 1].id, text: "Load more" })));
      }
    } catch (err) { if (!stale()) els.panel.append(h("div", { class: "empty", text: err.message })); }
  }

  // ------------------------------------------------------------------- jump to date
  async function jumpToDate(value) {
    const m = /^(\d{4})-(\d\d)-(\d\d)$/.exec(value);
    const channel = state.current;
    if (!m || !channel || +m[1] < 2015) return;        // Discord started in 2015; also skips half-typed years
    const midnight = new Date(+m[1], +m[2] - 1, +m[3]).getTime();   // in the reader's time zone
    const ms = BigInt(Math.max(0, midnight - 1420070400000));       // Discord's epoch
    try {
      const data = await api("/api/channels/" + channel + "/jump?from=" + (ms << 22n));
      if (data.message_id && channel === state.current) goTo(channel, data.message_id);
    } catch (err) { console.error(err); }
  }

  async function showMembers() {
    els.panel.replaceChildren(h("div", { class: "panel-title", text: "Members" }));
    try {
      const data = await api("/api/members");
      for (const g of data.groups) {
        els.panel.append(h("div", { class: "panel-title", text: g.name + " \u2014 " + g.members.length }));
        for (const m of g.members) {
          els.panel.append(h("div", { class: "member" }, avatar(m, ""),
            h("span", { class: "m-name", text: m.name, style: m.color ? "color:" + m.color : "" }),
            m.bot ? h("span", { class: "tag", text: "Bot" }) : null));
        }
      }
    } catch (err) { els.panel.append(h("div", { class: "empty", text: err.message })); }
  }

  const snowflakeAt = (date) => String(BigInt(Math.max(0, date.getTime() - 1420070400000)) << 22n);

  // Turns the typed text into API parameters; throws with a message for the reader.
  function searchParams(text) {
    const { q, filters } = SEARCH.parse(text);
    const qs = new URLSearchParams({ q, author: filters.from || "", mentions: filters.mentions || "",
                                     has: (filters.has || "").toLowerCase() });
    if (filters.in) {
      const wanted = filters.in.replace(/^#/, "").toLowerCase();
      const node = [...state.nodes.values()].find((n) => n.name.toLowerCase() === wanted);
      if (!node) throw new Error("No channel called " + filters.in);
      qs.set("channel_id", node.id);
    }
    const min = [], max = [];
    for (const key of ["before", "during", "after"]) {
      if (filters[key] === undefined) continue;
      const range = SEARCH.dateRange(filters[key]);
      if (!range) throw new Error(key + ": needs a date such as 2026-03-14");
      if (key === "before") max.push(range[0]);
      else if (key === "after") min.push(range[1]);
      else { min.push(range[0]); max.push(range[1]); }
    }
    if (min.length) qs.set("min_id", snowflakeAt(new Date(Math.max(...min))));
    if (max.length) qs.set("max_id", snowflakeAt(new Date(Math.min(...max))));
    return qs;
  }

  let authors = null;
  const suggestions = SEARCH.attach(els.search, $("#search-suggestions"), {
    users: () => authors || (authors = api("/api/authors").then((d) => d.authors)
      .catch((err) => { authors = null; console.error(err); return []; })),
    // A forum holds no messages itself (its posts do), so it is not offered.
    channels: () => [...state.nodes.values()].filter((n) => n.type !== "forum" && n.type !== "media").map((n) => n.name),
  });

  async function runSearch(text, before) {
    if (!text) return;
    const token = ++state.searchToken;
    const stale = () => token !== state.searchToken || state.panel !== "search";   // closed or replaced
    const note = (message) => els.panel.replaceChildren(h("div", { class: "empty", text: message }));
    if (!before) { setPanel("search"); els.panel.replaceChildren(h("div", { class: "panel-title", text: "Searching\u2026" })); }
    try {
      const qs = searchParams(text);
      if (before) qs.set("before", before);
      const data = await api("/api/search?" + qs);
      if (stale()) return;
      mergeMentions(data.mentions);
      if (!before) els.panel.replaceChildren(h("div", { class: "panel-title", text: "Search results" }));
      els.panel.querySelector(".more")?.remove();
      if (!data.messages.length && !before) els.panel.append(h("div", { class: "empty", text: "No results." }));
      for (const m of data.messages) els.panel.append(panelMessage(m, true));
      if (data.has_more) {
        const last = data.messages[data.messages.length - 1].id;
        els.panel.append(h("div", { class: "empty more" }, h("button", { class: "icon-btn", "data-search-more": last, "data-search-text": text, text: "Load more" })));
      }
    } catch (err) { if (!stale()) note(err.message); }
  }

  // ------------------------------------------------------------------------- events
  document.addEventListener("click", (ev) => {
    const t = ev.target;
    const closest = (sel) => (t.closest ? t.closest(sel) : null);
    // A click anywhere outside the results and the search box hides the results, and still does its job.
    if (state.panel === "search" && !closest("#side-panel") && !closest("#search-form") && !closest("#lightbox")) setPanel(null);
    const spoiler = closest(".spoiler");
    if (spoiler && !spoiler.classList.contains("revealed")) { spoiler.classList.add("revealed"); ev.preventDefault(); return; }
    const hiddenTile = closest(".tile.spoilered");
    if (hiddenTile && !closest(".tile-jump")) { hiddenTile.classList.remove("spoilered"); ev.preventDefault(); return; }
    const spoilered = closest(".att-img.spoilered");
    if (spoilered) { spoilered.classList.remove("spoilered"); return; }
    const lb = closest("[data-lightbox]");
    if (lb) { els.lightbox.firstElementChild.src = lb.src; els.lightbox.hidden = false; return; }
    if (closest("#lightbox")) { els.lightbox.hidden = true; return; }
    const cat = closest("[data-category]");
    if (cat) {
      const id = cat.getAttribute("data-category");
      state.collapsed.has(id) ? state.collapsed.delete(id) : state.collapsed.add(id);
      cat.parentElement.classList.toggle("collapsed");
      return;
    }
    const jump = closest("[data-jump-message]");
    if (jump) { goTo(jump.getAttribute("data-jump-channel"), jump.getAttribute("data-jump-message")); return; }
    const row = closest("[data-channel]");
    if (row) { goTo(row.getAttribute("data-channel")); return; }
    const kind = closest("[data-gallery-kind]");
    if (kind) { state.galleryKind = kind.getAttribute("data-gallery-kind"); showGallery(); return; }
    const older = closest("[data-gallery-more]");
    if (older) { older.disabled = true; showGallery(older.getAttribute("data-gallery-more")); return; }
    const more = closest("[data-search-more]");
    if (more) { runSearch(more.getAttribute("data-search-text"), more.getAttribute("data-search-more")); return; }
    if (closest("#btn-pins")) togglePanel("pins", showPins);
    else if (closest("#btn-gallery")) togglePanel("gallery", showGallery);
    else if (closest("#btn-theme")) window.ArchiveTheme.toggle();
    else if (closest("#btn-members")) togglePanel("members", showMembers);
    else if (closest("#toggle-sidebar")) document.body.classList.toggle("sidebar-open");
    else if (closest("#jump-latest-btn") && state.view) openChannel(state.view.channelId);
    else if (document.body.classList.contains("sidebar-open") && !closest("#sidebar")) document.body.classList.remove("sidebar-open");
  });

  // Broken images fall back gracefully (an inline onerror would be blocked by the CSP).
  document.addEventListener("error", (ev) => {
    const img = ev.target;
    if (img.dataset && img.dataset.embedMedia) {
      const fallback = img.dataset.fallback;
      if (fallback) { delete img.dataset.fallback; img.src = fallback; return; }
      const link = MD.safeUrl(img.getAttribute("src") || "");
      img.replaceWith(link ? externalLink(link, { class: "note", text: "Media unavailable (open link)" })
                           : h("span", { class: "note", text: "Media unavailable" }));
      return;
    }
    if (!(img instanceof HTMLImageElement)) return;
    if (img.classList.contains("avatar")) img.replaceWith(fallbackAvatar(img.dataset.id || "0", img.dataset.name, img.className.replace(/\bavatar\b/, "").trim()));
    else if (img.classList.contains("emoji")) img.replaceWith(document.createTextNode(img.alt));
    else if (img.classList.contains("att-img") || img.classList.contains("sticker")) img.replaceWith(h("div", { class: "att-card missing" }, h("span", { class: "ficon", text: "\uD83D\uDDBC\uFE0F" }), h("span", { class: "note", text: "Image unavailable: " + (img.alt || "") })));
    else img.remove();
  }, true);

  els.messages.addEventListener("scroll", () => {
    if (!state.view || !state.view.channelId) return;
    const box = els.messages;
    const below = box.scrollHeight - box.scrollTop - box.clientHeight;
    atBottom = below < 4;
    if (box.scrollTop < 1500) loadMore("before");             // early, so the reader never hits the edge
    if (below < 1500) loadMore("after");
  }, { passive: true });

  els.date.addEventListener("change", () => jumpToDate(els.date.value));
  $("#search-form").addEventListener("submit", (ev) => { ev.preventDefault(); runSearch(els.search.value.trim()); });
  document.addEventListener("keydown", (ev) => {
    if (ev.key !== "Escape") return;
    if (!els.lightbox.hidden) els.lightbox.hidden = true; else if (state.panel) setPanel(null);
  });

  async function route() {
    const m = /^#\/channel\/(\d+)(?:\/(\d+))?/.exec(location.hash);
    if (!m) return openChannel(state.guild.default_channel_id || (state.tree.channels[0] || {}).id);
    const view = state.view;
    if (m[2] && view && view.channelId === m[1] && els.messages.querySelector('[data-id="' + m[2] + '"]')) {
      focusMessage(m[2]);                                    // already on screen: just scroll to it
      return;
    }
    if (!m[2] && view && view.channelId === m[1]) {            // same channel, no message asked for
      if (view.hasAfter) return openChannel(m[1]);              // we were in a jumped window: go to the present
      els.messages.scrollTop = els.messages.scrollHeight;
      return;
    }
    return openChannel(m[1], m[2]);
  }

  async function init() {
    try {
      const [guild, tree] = await Promise.all([api("/api/guild"), api("/api/channels")]);
      state.guild = guild; state.tree = tree;
    } catch (err) {
      showMessage("Could not load the archive: " + err.message);
      console.error("Archive initialization failed:", err);
      return;
    }
    document.title = state.guild.name;
    $("#guild-name").textContent = state.guild.name;
    const icon = $("#server-icon");
    if (state.guild.icon) icon.append(h("img", { src: state.guild.icon, alt: state.guild.name }));
    else icon.textContent = state.guild.name.trim().slice(0, 2).toUpperCase();
    icon.title = state.guild.name;
    $("#btn-members").hidden = !state.guild.has_members;
    indexTree(state.tree);
    renderChannelList();
    window.addEventListener("hashchange", route);
    await route();
  }

  init();
})();
