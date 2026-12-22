"use strict";

/* Summary of an identifier, when it is clicked in a source file */

function setupPopup() {
  const code = document.querySelector('.lxrcode');
  const popup = document.querySelector('.popup');
  if (code === null) {
    return;
  }
  const main = popup.parentElement;
  let target, controller;

  const close = () => {
    controller?.abort();
    popup.hidden = true;
  };

  // Below the identifier, or above it if there is more space
  const show = html => {
    popup.innerHTML = html;
    popup.hidden = false;
    popup.scrollTop = 0;

    const link = target.getBoundingClientRect();
    const page = main.getBoundingClientRect();
    const below = link.bottom + popup.offsetHeight <= page.bottom;
    const above = link.top - popup.offsetHeight >= page.top;
    const top = below || !above ? link.bottom : link.top - popup.offsetHeight;
    const left = Math.max(0, Math.min(link.left - page.left, main.clientWidth - popup.offsetWidth));
    popup.style.top = `${top - page.top + main.scrollTop}px`;
    popup.style.left = `${left + main.scrollLeft}px`;
  };

  code.addEventListener('click', async e => {
    const link = e.target.closest('.ident');
    if (link === null || e.ctrlKey || e.metaKey || e.shiftKey) {
      return;
    }
    e.preventDefault();
    close();
    target = link;
    controller = new AbortController();
    const {signal} = controller;
    const timer = setTimeout(() => show('Loading...'), 200);

    try {
      const response = await fetch(`${link.href}?popup`, {signal});
      if (!response.ok) {
        throw new Error(`${response.url}: ${response.status}`);
      }
      const html = await response.text();
      if (!signal.aborted) {
        show(html);
        popup.focus({preventScroll: true});
      }
    } catch (e) {
      if (!signal.aborted) {
        location.href = link.href;
      }
    } finally {
      clearTimeout(timer);
    }
  });

  document.addEventListener('click', e => {
    if (!popup.contains(e.target) && !e.target.closest('.ident')) {
      close();
    }
  });
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape') {
      if (!popup.hidden) {
        target.focus({preventScroll: true});
      }
      close();
    }
  });
}

document.addEventListener('DOMContentLoaded', setupPopup);
