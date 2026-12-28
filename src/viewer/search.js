/* The search box: query parsing and Discord-style filter suggestions.
 * Text is only ever inserted with textContent.
 */
(function () {
  "use strict";
  const FILTERS = [
    ["from", "user"], ["mentions", "user"], ["has", "link, image, file..."], ["in", "channel"],
    ["before", "date"], ["during", "date"], ["after", "date"],
  ];
  const HAS = ["link", "embed", "attachment", "image", "video", "audio", "pinned"];
  const DATE_KEYS = ["before", "during", "after"];
  const TOKEN = /(^|\s)(from|mentions|has|in|before|during|after):(?:"([^"]*)"?|(\S+))/gi;
  const CURRENT = /(?:^|\s)((from|mentions|has|in|before|during|after):(?:"([^"]*)|(\S*))|[^\s:"]*)$/i;

  // [start, end) in local time of "2026", "2026-03" or "2026-03-14"; null if it is not a date.
  function dateRange(value) {
    const m = /^(\d{4})(?:-(\d\d?)(?:-(\d\d?))?)?$/.exec(value);
    if (!m) return null;
    const y = +m[1], mo = m[2] ? +m[2] - 1 : 0, d = m[3] ? +m[3] : 1;
    const start = new Date(y, mo, d);
    if (y < 2015 || start.getMonth() !== mo || start.getDate() !== d) return null;
    const end = m[3] ? new Date(y, mo, d + 1) : m[2] ? new Date(y, mo + 1, 1) : new Date(y + 1, 0, 1);
    return [start, end];
  }

  function parse(text) {
    const filters = {};
    const q = text.replace(TOKEN, (all, space, key, quoted, plain) => {
      filters[key.toLowerCase()] = quoted !== undefined ? quoted : plain;
      return space;
    }).replace(/\s+/g, " ").trim();
    return { q, filters };
  }

  // sources: users() -> Promise of [{name}], channels() -> [name]
  function attach(input, list, sources) {
    let items = [], active = -1, generation = 0;

    const close = () => {
      generation++;
      list.hidden = true;
      active = -1;
      input.setAttribute("aria-expanded", "false");
    };

    function el(tag, cls, text) {
      const e = document.createElement(tag);
      e.className = cls;
      if (text !== undefined) e.textContent = text;
      return e;
    }

    function current() {
      const head = input.value.slice(0, input.selectionStart);
      const m = CURRENT.exec(head);
      const token = m ? m[1] : "";
      return { start: head.length - token.length, end: head.length, token,
               key: m && m[2] ? m[2].toLowerCase() : null,
               partial: m ? (m[3] !== undefined ? m[3] : m[4] || "") : "" };
    }

    function insert(text) {
      const { start, end } = current();
      const rest = input.value.slice(end).replace(/^\S*\s*/, "");
      const head = input.value.slice(0, start) + text;
      input.value = head + rest;
      input.focus();
      input.setSelectionRange(head.length, head.length);
      update();
    }

    const valueText = (key, value) => key + ":" + (/\s/.test(value) ? '"' + value + '"' : value) + " ";

    function highlight(index) {
      active = index;
      items.forEach((item, i) => {
        item.node.classList.toggle("active", i === active);
        item.node.setAttribute("aria-selected", i === active ? "true" : "false");
      });
      if (items[active]) items[active].node.scrollIntoView({ block: "nearest" });
    }

    async function update() {
      const run = ++generation;
      const { key, partial, token } = current();
      const needle = partial.toLowerCase();
      let title = "Search options", found = [];

      if (!key) {
        found = FILTERS.filter(([name]) => name.startsWith(token.toLowerCase()))
          .map(([name, hint]) => ({ label: name + ":", hint, text: name + ":" }));
      } else {
        let values = [];
        if (key === "has") { title = "Message contains"; values = HAS; }
        else if (key === "in") { title = "In channel"; values = sources.channels(); }
        else if (key === "from" || key === "mentions") {
          title = key === "from" ? "From user" : "Mentions user";
          values = (await sources.users()).map((u) => u.name);
          if (run !== generation) return;                    // the person typed on meanwhile
        } else title = "Date: YYYY, YYYY-MM or YYYY-MM-DD";
        found = [...new Set(values)].filter((v) => v.toLowerCase().includes(needle))
          .sort((a, b) => b.toLowerCase().startsWith(needle) - a.toLowerCase().startsWith(needle))
          .slice(0, 8)
          .map((v) => ({ label: v, text: valueText(key, v), exact: v.toLowerCase() === needle }));
      }

      list.replaceChildren(el("div", "ac-title", title));
      items = found.map((item) => {
        const node = el("div", "ac-item");
        node.setAttribute("role", "option");
        node.append(el("b", "", item.label), el("span", "", item.hint || ""));
        node.addEventListener("click", () => insert(item.text));
        list.append(node);
        return Object.assign(item, { node });
      });
      if (DATE_KEYS.includes(key)) {
        const picker = el("input", "ac-date");
        picker.type = "date";
        picker.setAttribute("aria-label", "Pick a date");
        picker.addEventListener("change", () => { if (dateRange(picker.value)) insert(valueText(key, picker.value)); });
        list.append(picker);
      }
      if (!items.length && !DATE_KEYS.includes(key)) return close();
      list.hidden = false;
      input.setAttribute("aria-expanded", "true");
      highlight(key && items.length ? 0 : -1);               // Enter still searches plain words
    }

    input.addEventListener("input", update);
    input.addEventListener("focus", update);
    input.addEventListener("click", update);
    input.addEventListener("keydown", (ev) => {
      if (ev.isComposing) return;                            // Japanese and other input methods
      if (ev.key === "Enter" && (list.hidden || active < 0 || items[active].exact)) { close(); return; }
      if (list.hidden) return;
      if (ev.key === "Escape") { ev.preventDefault(); ev.stopPropagation(); close(); }
      else if ((ev.key === "ArrowDown" || ev.key === "ArrowUp") && items.length) {
        ev.preventDefault();
        const step = ev.key === "ArrowDown" ? 1 : -1;
        highlight(active < 0 ? (step > 0 ? 0 : items.length - 1) : (active + step + items.length) % items.length);
      } else if (ev.key === "Enter" || (ev.key === "Tab" && !ev.shiftKey && items.length && (active >= 0 || current().token))) {
        ev.preventDefault();
        insert(items[Math.max(active, 0)].text);
      }
    });
    // Keep the caret in the box while clicking suggestions (the date picker needs focus itself).
    list.addEventListener("mousedown", (ev) => { if (ev.target.tagName !== "INPUT") ev.preventDefault(); });
    // A clicked suggestion is redrawn at once, so the page must not see it as an outside click.
    list.addEventListener("click", (ev) => ev.stopPropagation());
    input.form.addEventListener("focusout", (ev) => { if (!input.form.contains(ev.relatedTarget)) close(); });
    return { close };
  }

  window.ArchiveSearch = { parse, dateRange, attach };
})();
