// Reusable name/email typeahead for "add user" style dialogs (add manager, add config user).
// opts: { inputId, listId, searchUrl, onChoose, onEnter }
//   searchUrl: URL with the query appended (caller includes the trailing '?q=' or '&q=').
//     Read on every search, so a caller may change it; empty turns the suggestions off.
//   onChoose(email, item): optional, called when a suggestion is picked; item is the
//     search result ({id, name, email}). A result without an email fills in its name.
//   onEnter(value): optional, called when Enter is pressed in the input.
// Returns { focus, hide, clear, reset } or null if the elements are missing. reset() drops
// the open suggestions and any search still pending; clear() also empties the input.
// A response is shown only while its query and URL are still the current ones.
function initUserSearch(opts) {
  const input = document.getElementById(opts.inputId);
  const list = document.getElementById(opts.listId);
  if (!input || !list) return null;
  let debounce;
  let results = [];
  let searchSeq = 0;  // bumped by every new search and every reset; older responses are dropped
  const esc = s => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');

  // A field that is not a combobox at the moment (the audit ID box for a key) gets no aria-expanded.
  function hide() {
    list.classList.remove('show');
    if (input.getAttribute('role') === 'combobox') input.setAttribute('aria-expanded', 'false');
  }
  function choose(i) {
    const item = results[i];
    if (!item) return;
    input.value = item.email || item.name; hide(); input.focus();
    if (opts.onChoose) opts.onChoose(item.email, item);
  }
  function show(users) {
    results = users;
    if (!users.length) { list.replaceChildren(); hide(); return; }
    list.innerHTML = users.map((u, i) =>
      `<li role="option" id="${opts.listId}-opt-${i}" class="dropdown-item py-1" style="cursor:pointer" tabindex="-1" data-index="${i}">
         <span class="fw-semibold">${esc(u.name)}</span>
         ${u.email ? `<span class="text-muted small ms-1">${esc(u.email)}</span>` : ''}
       </li>`).join('');
    list.classList.add('show');
    input.setAttribute('aria-expanded', 'true');
    list.querySelectorAll('li').forEach(li =>
      li.addEventListener('mousedown', e => { e.preventDefault(); choose(li.dataset.index); }));
  }

  function reset() { clearTimeout(debounce); searchSeq++; results = []; list.replaceChildren(); hide(); }

  input.addEventListener('input', function () {
    clearTimeout(debounce);
    const seq = ++searchSeq;
    const q = this.value.trim();
    if (q.length < 2 || !opts.searchUrl) { results = []; list.replaceChildren(); hide(); return; }
    debounce = setTimeout(async () => {
      const url = opts.searchUrl;
      const current = () => seq === searchSeq && url === opts.searchUrl && input.value.trim() === q;
      try {
        const r = await fetch(url + encodeURIComponent(q));
        if (!r.ok || !current()) return;
        const users = (await r.json()).users;
        if (current()) show(users);
      } catch (_) {}
    }, 250);
  });
  // Don't hide when focus is moving INTO the list (ArrowDown): hiding sets
  // display:none on the focused <li>, killing keyboard selection entirely.
  input.addEventListener('blur', e => {
    if (e.relatedTarget && list.contains(e.relatedTarget)) return;
    setTimeout(hide, 150);
  });
  list.addEventListener('focusout', e => {
    if (e.relatedTarget && (list.contains(e.relatedTarget) || e.relatedTarget === input)) return;
    setTimeout(hide, 150);
  });
  input.addEventListener('keydown', e => {
    const first = list.querySelector('li');
    if (e.key === 'ArrowDown' && first) { e.preventDefault(); first.focus(); }
    else if (e.key === 'Enter' && opts.onEnter) { e.preventDefault(); opts.onEnter(input.value); }
    else if (e.key === 'Escape') hide();
  });
  list.addEventListener('keydown', e => {
    const f = document.activeElement;
    if (e.key === 'ArrowDown') { e.preventDefault(); f.nextElementSibling?.focus(); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); f.previousElementSibling ? f.previousElementSibling.focus() : input.focus(); }
    else if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); choose(f.dataset.index); }
    else if (e.key === 'Escape') { hide(); input.focus(); }
    else if (e.key === 'Home') { e.preventDefault(); list.querySelector('li')?.focus(); }
    else if (e.key === 'End') { e.preventDefault(); list.querySelector('li:last-child')?.focus(); }
  });

  return {
    focus: () => input.focus(),
    hide,
    clear: () => { input.value = ''; reset(); },
    reset,
  };
}
