"use strict";

/* Menus of projects and versions */

// They are <details>, this only adds ways to close them
function setupMenus() {
  const menus = Array.from(document.querySelectorAll('.menu'));

  document.addEventListener('click', e => {
    menus.filter(menu => !menu.contains(e.target)).forEach(menu => menu.open = false);
  });
  document.addEventListener('keydown', e => {
    const menu = menus.find(menu => menu.open);
    if (e.key === 'Escape' && menu) {
      menu.open = false;
      menu.querySelector('summary').focus();
    }
  });
}

// Returns a link with the part that matches the filter in bold
function filterResult(link, filter) {
  const text = link.textContent.trim();
  const start = text.toLowerCase().indexOf(filter);
  if (start === -1) {
    return null;
  }

  const result = document.createElement('a');
  const match = document.createElement('strong');
  match.textContent = text.slice(start, start + filter.length);
  result.href = link.href;
  result.append(text.slice(0, start), match, text.slice(start + filter.length));
  return result;
}

// Loads the list with the page, for the menu to open at once, but only adds it to
// the page when the menu is opened: Linux has thousands of versions. Its links lead
// to the root directory of versions, make them lead to this page.
function setupVersionMenu() {
  const menu = document.querySelector('.version-menu');
  if (menu === null) {
    return;
  }
  const load = async () => {
    const response = await fetch(menu.dataset.list, {priority: 'low'}).catch(_ => null);
    return response?.ok ? response.text().catch(_ => null) : null;
  };
  let list = load();

  menu.addEventListener('toggle', async _ => {
    const link = menu.querySelector('.all-versions');
    if (!menu.open || link === null || link.classList.contains('loading')) {
      return;
    }
    link.classList.add('loading');
    const html = await list;
    link.classList.remove('loading');
    if (html === null) {
      list = load();  // for the next time
      return;
    }

    const page = new DOMParser().parseFromString(html, 'text/html');
    const versions = page.querySelector('.versions');
    const current = menu.querySelector('summary').textContent;
    for (const a of versions.querySelectorAll('a')) {
      a.href = a.getAttribute('href').replace(/source$/, _ => menu.dataset.page);
      if (a.textContent === current) {
        a.setAttribute('aria-current', 'true');
        for (let el = a.closest('details'); el; el = el.parentElement.closest('details')) {
          el.open = true;
        }
      }
    }
    link.replaceWith(versions);
    // The filter may already have a text
    menu.querySelector('.filter input').dispatchEvent(new Event('input'));
  });
}

function setupVersionsFilter() {
  const input = document.querySelector('.version-menu .filter input');
  if (input === null) {
    return;
  }
  const results = document.querySelector('.filter-results');

  input.addEventListener('input', _ => {
    const versions = document.querySelector('.version-menu .versions');
    if (versions === null) {
      return;
    }
    const filter = input.value.trim().toLowerCase();
    versions.classList.toggle('hide', filter !== '');
    results.replaceChildren();
    if (filter !== '') {
      const links = Array.from(versions.querySelectorAll('a'));
      results.append(...links.map(link => filterResult(link, filter)).filter(Boolean));
    }
  });
}

/* Links of the header, on small screens */

function setupHeader() {
  const header = document.querySelector('.header');
  const button = document.querySelector('.open-nav');
  button.addEventListener('click', _ => {
    button.setAttribute('aria-expanded', header.classList.toggle('nav-open'));
  });
}

/* Lines of source files */

// Parse and validate line identifier in format L${number}
function parseLineId(lineId) {
  if (lineId[0] != "L") {
    return;
  }

  let lineIdNum = parseInt(lineId.substring(1));
  console.assert(!isNaN(lineIdNum), "Invalid line id");

  let lineElement = document.getElementById(lineId);
  if (lineElement === null || lineElement.tagName !== "A") {
    return;
  }

  return lineIdNum;
}

// Parse and validate line range anchor in format #L${lineRangeStart}-L${lineRangeEnd}
function parseLineRangeAnchor(hashStr) {
  const hash = hashStr.substring(1).split("-");
  if (hash.length < 1 || hash.length > 2) {
    return;
  }

  let firstLine = parseLineId(hash[0]);
  let lastLine = hash.length === 2 ? parseLineId(hash[1]) : firstLine;

  if (firstLine === undefined || lastLine === undefined) {
    return;
  }

  // Swap line numbers to support "#L2-L1" format. Postel's law.
  if (firstLine > lastLine) {
    const lineTmp = lastLine;
    lastLine = firstLine;
    firstLine = lineTmp;
  }

  return [firstLine, lastLine];
}

// Highlights line number elements from firstLine to lastLine
function highlightFromTo(firstLine, lastLine) {
  for (let line = firstLine; line <= lastLine; line++) {
    document.getElementById(`L${ line }`).classList.add("line-highlight");
    document.getElementById(`codeline-${ line }`).classList.add("line-highlight");
  }
}

function clearRangeHighlight() {
  const highlightElements = Array.from(document.getElementsByClassName("line-highlight"));
  for (let el of highlightElements) {
    el.classList.remove("line-highlight");
  }
}

// Sets up listeners on element that contains the code to handle
// shift-clicks for range highlighting
function setupLineRangeHandlers() {
  // Check if page contains the element with the code
  // If not, then likely script is not executed in context of the source page
  const code = document.querySelector(".lxrcode");
  if (code === null) {
    return;
  }

  let rangeStartLine, rangeEndLine;

  const showSelection = setupSelection(() => {
    clearRangeHighlight();
    rangeStartLine = rangeEndLine = undefined;
  });

  const parseFromHash = () => {
    [rangeStartLine, rangeEndLine] = parseLineRangeAnchor(window.location.hash) || [];
    if (rangeStartLine !== undefined) {
      highlightFromTo(rangeStartLine, rangeEndLine);
      document.getElementById(`L${rangeStartLine}`).scrollIntoView();
    }
    showSelection(rangeStartLine, rangeEndLine);
  }

  window.addEventListener("hashchange", _ => {
    clearRangeHighlight();
    parseFromHash();
  });

  parseFromHash();

  code.addEventListener("click", ev => {
    if (ev.ctrlKey || ev.metaKey) {
      return;
    }

    // Handler is set on the element that contains all the code, check if the
    // event is directed at an actual line number element
    const el = ev.target;
    if (!el.matches(".linenos a")) {
      return;
    }
    ev.preventDefault();

    clearRangeHighlight();

    if (rangeStartLine === undefined || !ev.shiftKey) {
      rangeStartLine = parseLineId(el.id);
      rangeEndLine = undefined;
      highlightFromTo(rangeStartLine, rangeStartLine);
      window.location.hash = el.id;
    } else if (ev.shiftKey) {
      if (rangeEndLine === undefined) {
        rangeEndLine = parseLineId(el.id);
      }

      const newLine = parseLineId(el.id);
      console.assert(newLine !== undefined, "parseLineId for clicked line is undefined");

      // Swap range elements if range end that was previously undefined is now
      // before range start
      if (rangeStartLine > rangeEndLine) {
        const lineTmp = rangeStartLine;
        rangeStartLine = rangeEndLine;
        rangeEndLine = lineTmp;
      }

      if (newLine < rangeStartLine) {
        // Expand if element above range
        rangeStartLine = newLine;
      } else if (newLine > rangeEndLine) {
        // Expand if element below range
        rangeEndLine = newLine;
      } else {
        // Shrink moving the edge that's closest to the selection.
        // Move end if center was selected.
        const distanceFromStart = Math.abs(rangeStartLine-newLine);
        const distanceFromEnd = Math.abs(rangeEndLine-newLine);
        if (distanceFromStart < distanceFromEnd) {
          rangeStartLine = newLine;
        } else {
          rangeEndLine = newLine;
        }
      }

      highlightFromTo(rangeStartLine, rangeEndLine);
      window.location.hash = `L${rangeStartLine}-L${rangeEndLine}`;
    }
  });
}

// Sets up the part of the toolbar that is about the selected lines
// clear: called to unselect them
// Returns the function that shows the selection
function setupSelection(clear) {
  const selection = document.querySelector('.selection');
  const copy = selection.querySelector('.copy-link');

  copy.hidden = !navigator.clipboard;  // only with HTTPS
  copy.addEventListener('click', async _ => {
    await navigator.clipboard.writeText(location.href);
    copy.textContent = 'Copied';
  });
  selection.querySelector('.clear-selection').addEventListener('click', _ => {
    clear();
    selection.hidden = true;
    history.replaceState(null, '', location.pathname + location.search);
  });

  return (first, last) => {
    selection.hidden = first === undefined;
    selection.querySelector('strong').textContent =
      last === undefined || first === last ? `Line ${first}` : `Lines ${first}-${last}`;
    copy.textContent = 'Copy link';
  };
}

/* Sidebar */

function setupSidebar() {
  const sidebar = document.querySelector('.sidebar');
  if (sidebar === null) {
    return;
  }
  const root = document.documentElement.classList;
  const aboveThePage = window.matchMedia('(max-width: 1000px)');
  const close = () => root.remove('show-sidebar');

  document.querySelector('.open-sidebar').addEventListener('click', e => {
    e.preventDefault();
    if (aboveThePage.matches) {
      root.add('show-sidebar');
    } else {
      const hidden = root.toggle('hide-sidebar');
      localStorage.setItem('sidebar', hidden ? 'hidden' : 'shown');
    }
  });
  sidebar.querySelector('.close-sidebar').addEventListener('click', close);
  sidebar.addEventListener('click', e => {
    if (e.target.matches('li a')) {
      close();
    }
  });
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape') {
      close();
    }
  });
}

// Items can have a data-filter if it is not their text that has to match
function setupSidebarFilter() {
  const input = document.querySelector('.sidebar .filter input');
  const sections = Array.from(document.querySelectorAll('.sidebar nav section'));
  const matches = (link, filter) =>
    (link.dataset.filter || link.textContent).toLowerCase().includes(filter);

  input?.addEventListener('input', _ => {
    const filter = input.value.trim().toLowerCase();
    for (const section of sections) {
      let shown = 0;
      for (const item of section.querySelectorAll('li')) {
        // A directory is shown when one of its children matches
        item.hidden = !Array.from(item.querySelectorAll('a')).some(link => matches(link, filter));
        shown += !item.hidden;
      }
      section.hidden = shown === 0;
      section.style.setProperty('--entries', shown);
    }
  });
  // Enter opens the first match
  input?.addEventListener('keydown', e => {
    const filter = input.value.trim().toLowerCase();
    if (e.key === 'Enter' && !e.isComposing && filter) {
      sections.flatMap(section => Array.from(section.querySelectorAll('li a')))
        .find(link => matches(link, filter))?.click();
    }
  });
}

// Highlights the symbol that is at the top of the page, where links to lines
// scroll to. All lines have the same height: nothing is measured, that would
// need the layout of the blocks that are off-screen.
function setupCurrentSymbol() {
  const main = document.querySelector('main');
  const links = Array.from(document.querySelectorAll('.symbols a'))
    .map(link => [parseInt(link.hash.substring(2)), link])
    .sort((a, b) => a[0] - b[0]);
  if (links.length === 0) {
    return;
  }
  let current = null;
  let scheduled = false;

  const update = () => {
    scheduled = false;
    const fontSize = parseFloat(getComputedStyle(main.querySelector('.highlight')).fontSize);
    const top = main.scrollTop + window.innerHeight * 0.15 + 2 - fontSize;
    const line = Math.floor(top / (fontSize * 1.2)) + 1;

    let start = 0, end = links.length;
    while (start < end) {
      const middle = (start + end) >> 1;
      if (links[middle][0] <= line) {
        start = middle + 1;
      } else {
        end = middle;
      }
    }
    const link = start > 0 ? links[start - 1][1] : null;
    if (link !== current) {
      current?.removeAttribute('aria-current');
      link?.setAttribute('aria-current', 'true');
      link?.scrollIntoView({block: 'nearest'});
      current = link;
    }
  };

  main.addEventListener('scroll', _ => {
    if (!scheduled) {
      scheduled = true;
      requestAnimationFrame(update);
    }
  });
  update();
}

/* Results */

async function fetchPage(url, signal) {
  const response = await fetch(url, {signal});
  if (!response.ok) {
    throw new Error(`${response.url}: ${response.status}`);
  }
  return new DOMParser().parseFromString(await response.text(), 'text/html');
}

// Adds what follows to the list that is above the link. Without this, the link
// opens a page that only has that.
async function showMore(link) {
  if (link.classList.contains('loading')) {
    return;
  }
  link.classList.add('loading');
  const page = await fetchPage(link.href).catch(_ => null);
  link.classList.remove('loading');
  if (!link.isConnected) {
    // Another type or directory was selected
  } else if (page === null) {
    location.href = link.href;
  } else {
    const list = page.querySelector(link.dataset.list);
    const next = list.nextElementSibling;
    link.previousElementSibling.append(...list.children);
    link.replaceWith(...(next ? [next] : []));
  }
}

// Parts of the page of an identifier, with the parameters of the URL they depend on
const RESULTS = {
  '.definitions': ['type', 'type_offset'],
  '.references': ['dir', 'offset'],
};

// Shows the type or the directory selected in the sidebar, which keeps its filter
// and position. Only replaces the part of the page that changes.
function setupResults() {
  if (document.querySelector('.references') === null) {
    return;
  }
  const links = Array.from(document.querySelectorAll('.types a, .directories a'));
  let shown = new URLSearchParams(location.search);
  let controller;

  const show = async url => {
    const params = new URL(url).searchParams;
    const parts = Object.keys(RESULTS)
      .filter(part => RESULTS[part].some(name => params.get(name) !== shown.get(name)));
    controller?.abort();
    controller = new AbortController();
    const {signal} = controller;
    for (const part of Object.keys(RESULTS)) {
      document.querySelector(part).classList.toggle('loading', parts.includes(part));
    }
    if (parts.length === 0) {
      return;
    }

    try {
      const page = await fetchPage(url, signal);
      // The page has the same links, that keep the other parameters of its URL
      page.querySelectorAll('.types a, .directories a').forEach((link, i) => {
        links[i].href = link.getAttribute('href');
        links[i].ariaCurrent = link.ariaCurrent;
      });
      for (const part of parts) {
        document.querySelector(part).replaceWith(page.querySelector(part));
      }
      shown = params;
      document.querySelector(parts[0]).scrollIntoView();
    } catch {
      if (!signal.aborted) {
        parts.forEach(part => document.querySelector(part).classList.remove('loading'));
        location.href = url;
      }
    }
  };

  document.addEventListener('click', e => {
    const link = e.target.closest('.types a, .directories a, .more');
    if (link === null || e.ctrlKey || e.metaKey || e.shiftKey) {
      return;
    }
    e.preventDefault();
    if (link.matches('.more')) {
      showMore(link);
    } else {
      // Not the URL of the link, as the last click can still be loading
      const name = link.closest('.types') ? 'type' : 'dir';
      const params = new URLSearchParams(location.search);
      params.delete('offset');
      params.delete('type_offset');
      params.delete(name);
      new URL(link.href).searchParams.getAll(name).forEach(value => params.set(name, value));
      const url = link.href.split('?')[0] + (params.size ? `?${params}` : '');
      if (url !== location.href) {
        history.pushState(null, '', url);
      }
      show(url);
    }
  });
  window.addEventListener('popstate', _ => show(location.href));
}

/* Scrolling */

// Only the content scrolls, not the document. Browsers send keys to what has the
// focus, which is the search input when a page opens.
function setupKeyboardScrolling() {
  const main = document.querySelector('main');
  const steps = {
    PageDown: () => main.clientHeight * 0.9,
    PageUp: () => -main.clientHeight * 0.9,
    ArrowDown: () => 40,
    ArrowUp: () => -40,
    ' ': () => main.clientHeight * 0.9,
    Home: () => -main.scrollHeight,
    End: () => main.scrollHeight,
  };

  document.addEventListener('keydown', e => {
    if (e.defaultPrevented || e.ctrlKey || e.metaKey || e.altKey || !(e.key in steps)) {
      return;
    }
    const inSearch = e.target.id === 'search-input' && e.key.startsWith('Page');
    if (inSearch || e.target === document.body) {
      e.preventDefault();
      main.scrollBy(0, steps[e.key]() * (e.key === ' ' && e.shiftKey ? -1 : 1));
    }
  });
}

/* Banner */

function randomChoice(arr) {
  return arr[Math.floor(Math.random() * arr.length)];
}

function updateBannerContents(msg) {
  const banner = document.querySelector('.message-banner');
  banner.querySelector('.title').textContent = msg.title;
  banner.querySelector('.subtitle').textContent = msg.body.replaceAll('\n', ' ');
  banner.querySelector('.action').textContent = msg.action || '';
  banner.href = msg.link;
}

function updateMessageBanner() {
  fetch('/static/messages.json')
    .then(r => r.json())
    .then(messages => {
      updateBannerContents(randomChoice(messages));
    });
}

function cycleBanner(delay=500) {
  fetch('/static/messages.json')
    .then(r => r.json())
    .then(messages => {
      cycleBannerWithData(messages, delay);
    });
}

function sleep(duration) {
  return new Promise(resolve => setTimeout(resolve, duration));
}

async function cycleBannerWithData(data, delay=500) {
  for (const msg of data) {
    updateBannerContents(msg);
    await sleep(delay);
  }
  console.log("cycle finished");
}

document.addEventListener('DOMContentLoaded', _ => {
  updateMessageBanner();

  setupMenus();
  setupVersionMenu();
  setupVersionsFilter();
  setupHeader();

  setupSidebar();
  setupSidebarFilter();
  setupResults();
  setupLineRangeHandlers();
  setupCurrentSymbol();
  setupKeyboardScrolling();
});
