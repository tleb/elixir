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

function setupVersionsFilter() {
  const input = document.querySelector('.version-menu .filter input');
  if (input === null) {
    return;
  }
  const results = document.querySelector('.filter-results');
  const versions = document.querySelector('.versions');

  input.addEventListener('input', _ => {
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

  const parseFromHash = () => {
    const highlightedRange = parseLineRangeAnchor(window.location.hash);
    // Set range start/end to elements from hash
    if (highlightedRange !== undefined) {
      rangeStartLine = highlightedRange[0];
      rangeEndLine = highlightedRange[1];
      highlightFromTo(rangeStartLine, rangeEndLine);
      document.getElementById(`L${rangeStartLine}`).scrollIntoView();
    } else if (location.hash !== "" && location.hash[1] === "L") {
      rangeStartLine = parseLineId(location.hash.substring(1));
    }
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
  setupVersionsFilter();
  setupHeader();

  setupLineRangeHandlers();
  setupKeyboardScrolling();
});
