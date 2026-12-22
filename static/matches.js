"use strict";

/* Matches of a search in a source file, when it is opened from the results.
 * They come from the page that had the link, rather than from the URL: that
 * would be more pages for crawlers, and shared links would have it too. */

// Returns the project, version and name that the URL of an identifier has
function parseIdentUrl(url) {
  const path = new URL(url).pathname;
  const match = path.match(/^\/([^/]+)\/([^/]+)(?:\/[A-Z])?\/ident\/([^/]+)$/);
  return match && match.slice(1).map(decodeURIComponent);
}

function setupMatches() {
  const code = document.querySelector('.lxrcode');
  if (code === null || !document.referrer.startsWith(location.origin)) {
    return;
  }
  const [project, version, name] = parseIdentUrl(document.referrer) || [];
  const page = location.pathname.split('/').slice(1, 3).map(decodeURIComponent);
  if (name === undefined || page[0] !== project || page[1] !== version) {
    return;
  }

  const links = Array.from(code.querySelectorAll('.ident'))
    .filter(link => parseIdentUrl(link.href)?.[2] === name);
  const lines = new Map();  // number -> element
  for (const link of links) {
    const line = link.closest('[id^=codeline-]');
    lines.set(parseInt(line.id.substring('codeline-'.length)), line);
  }
  if (lines.size === 0) {
    return;
  }

  const symbols = ['Functions', 'Types', 'Variables']
    .flatMap(group => Array.from(document.querySelectorAll(`.symbols [data-group=${group}] a`)))
    .map(link => [parseInt(link.hash.substring(2)), link.textContent])
    .sort(([a, _], [b, __]) => a - b);
  // An indented line is in the symbol that starts above, others are not
  const findSymbol = (number, text) =>
    /^\s/.test(text) && symbols.findLast(([start, _]) => start < number)?.[1];

  const section = document.querySelector('.matches');
  section.querySelector('h2').textContent = name;
  section.querySelector('p').textContent =
    lines.size === 1 ? '1 line of this file' : `${lines.size} lines of this file`;
  section.querySelector('.back').href = document.referrer;
  section.querySelector('ul').append(...Array.from(lines, ([number, line]) => {
    const text = line.textContent;
    const link = document.createElement('a');
    link.href = `#L${number}`;
    link.title = text.trim();
    const parts = [number, text.trim()];
    const symbol = findSymbol(number, text);
    if (symbol) {
      parts.push(`in ${symbol}`);
    }
    link.append(...parts.map(part => {
      const span = document.createElement('span');
      span.textContent = part;
      return span;
    }));
    const item = document.createElement('li');
    item.append(link);
    return item;
  }));

  const showCurrent = () => {
    for (const link of section.querySelectorAll('li a')) {
      link.toggleAttribute('aria-current', link.hash === location.hash);
    }
  };
  showCurrent();
  window.addEventListener('hashchange', showCurrent);

  links.forEach(link => link.classList.add('match'));
  section.hidden = false;
  // They are hidden in files without symbols
  document.querySelector('.sidebar').hidden = false;
  document.querySelector('.open-sidebar').hidden = false;

  section.querySelector('.close-matches').addEventListener('click', _ => {
    links.forEach(link => link.classList.remove('match'));
    section.hidden = true;
    const hasSymbols = document.querySelector('.symbols section') !== null;
    document.querySelector('.sidebar').hidden = !hasSymbols;
    document.querySelector('.open-sidebar').hidden = !hasSymbols;
  });
}

document.addEventListener('DOMContentLoaded', setupMatches);
