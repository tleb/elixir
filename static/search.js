"use strict";

/* Suggestions of the search bar. The server ranks them: this only shows them. */

function setupSearch() {
  const form = document.querySelector('.search');
  if (form === null) {
    return;
  }
  const input = form.querySelector('input');
  const list = form.querySelector('.suggestions');
  let selected = null;
  let timer, controller;

  const select = item => {
    selected?.setAttribute('aria-selected', 'false');
    selected = item;
    selected?.setAttribute('aria-selected', 'true');
    selected?.scrollIntoView({block: 'nearest'});
    if (selected) {
      input.setAttribute('aria-activedescendant', selected.id);
    } else {
      input.removeAttribute('aria-activedescendant');
    }
  };

  const close = () => {
    clearTimeout(timer);
    controller?.abort();
    select(null);
    list.hidden = true;
    input.setAttribute('aria-expanded', 'false');
  };

  const show = suggestions => {
    select(null);
    list.replaceChildren(...suggestions.map(({kind, name, url}, i) => {
      const item = document.createElement('a');
      item.id = `suggestion-${i}`;
      item.href = url;
      item.tabIndex = -1;
      item.setAttribute('role', 'option');
      item.setAttribute('aria-selected', 'false');

      const label = document.createElement('span');
      label.className = `kind kind-${kind}`;
      label.textContent = kind;

      // Of a path, only the last part is in bold
      const text = document.createElement('span');
      text.className = 'name';
      const start = name.replace(/\/$/, '').lastIndexOf('/') + 1;
      const last = document.createElement(kind === 'file' || kind === 'directory' ? 'strong' : 'span');
      last.textContent = name.slice(start);
      text.append(name.slice(0, start), last);

      item.append(label, text);
      return item;
    }));
    list.hidden = suggestions.length === 0;
    input.setAttribute('aria-expanded', !list.hidden);
  };

  const update = async () => {
    controller?.abort();
    controller = new AbortController();
    const {signal} = controller;
    const params = new URLSearchParams({
      p: form.dataset.project,
      v: form.dataset.version,
      q: input.value.trim(),
    });
    try {
      const response = await fetch(`/acp?${params}`, {signal});
      const suggestions = response.ok ? await response.json() : [];
      if (!signal.aborted) {
        show(suggestions);
      }
    } catch (e) {
      if (e.name !== 'AbortError') {
        throw e;
      }
    }
  };

  input.addEventListener('input', _ => {
    clearTimeout(timer);
    select(null);
    if (input.value.trim().length < 2) {
      close();
    } else {
      timer = setTimeout(update, 100);
    }
  });

  input.addEventListener('keydown', e => {
    if (list.hidden) {
      if (e.key === 'ArrowDown' && input.value.trim().length >= 2) {
        e.preventDefault();
        update();
      }
      return;
    }
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      select(selected?.nextElementSibling || list.firstElementChild);
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      select(selected?.previousElementSibling || list.lastElementChild);
    } else if (e.key === 'Escape') {
      e.preventDefault();
      close();
    } else if (e.key === 'Enter' && selected) {
      e.preventDefault();
      selected.click();
    }
    // Enter without a selection sends the form, which opens the first suggestion
  });

  // The input keeps the focus when the list is clicked
  list.addEventListener('mousedown', e => e.preventDefault());
  input.addEventListener('blur', close);
  form.addEventListener('submit', close);
}

document.addEventListener('DOMContentLoaded', setupSearch);
