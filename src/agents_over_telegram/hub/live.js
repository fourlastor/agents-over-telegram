// Keeps an open page of the dashboard up to date. It asks for the same page again and changes only what differs.
(() => {
  const EVERY = 15e3, AGAIN = 3e3, SLOW = 60e3, LIMIT = 20e3, OLD = 60e3;
  let last = Date.now(), used = 0, down = false, failed = 0, running = false, stopped = false, timer;
  const pause = time => new Promise(done => setTimeout(done, time));

  function say(text) {
    const note = document.querySelector('.stale');
    text += ` This page is from ${new Date(last).toISOString().slice(11, 16)} UTC.`;
    if (note && note.textContent !== text) note.textContent = text;
    if (note) note.hidden = false;
  }

  // A change must not take away what somebody writes, selects or is about to press.
  function busy() {
    return down || Date.now() - used < 1000 || !getSelection().isCollapsed
      || !!document.activeElement?.matches('input,select,textarea')
      || [...document.querySelectorAll('input:not([type=hidden])')].some(field => field.value !== field.defaultValue);
  }

  function change(old, next) {
    if (old.isEqualNode(next)) return;
    if (old.nodeType !== next.nodeType || old.nodeName !== next.nodeName) return old.replaceWith(next);
    if (old.nodeType !== Node.ELEMENT_NODE) return void (old.data = next.data);
    for (const {name} of [...old.attributes]) if (!next.hasAttribute(name)) old.removeAttribute(name);
    for (const {name, value} of next.attributes) if (old.getAttribute(name) !== value) old.setAttribute(name, value);
    // What is the same at the start and at the end stays, so a new row does not touch the other rows.
    const before = [...old.childNodes], after = [...next.childNodes];
    while (before.length && after.length && before[0].isEqualNode(after[0])) before.shift(), after.shift();
    let end = null;
    while (before.length && after.length && before.at(-1).isEqualNode(after.at(-1))) end = before.pop(), after.pop();
    if (before.length === after.length) return before.forEach((child, place) => change(child, after[place]));
    before.forEach(child => child.remove());
    after.forEach(child => old.insertBefore(child, end));
  }

  function name(element) {
    return element.href || (element.form && element.form.action + '?' + new URLSearchParams(new FormData(element.form)));
  }

  function show(next) {
    const focused = document.activeElement, focus = focused && focused !== document.body && name(focused);
    const top = element => element.getBoundingClientRect().top;
    const seen = scrollY > 0 ? [...document.querySelectorAll('main li,main article,main tr,main h2')].filter(one => top(one) >= 0) : [];
    const places = seen.slice(0, 20).map(one => [one, top(one)]);
    document.title = next.title;
    change(document.body, next.body);
    const kept = places.find(([one]) => one.isConnected);
    if (kept) scrollBy({top: top(kept[0]) - kept[1], behavior: 'instant'});
    if (focus && !focused.isConnected)
      [...document.querySelectorAll('a,button')].find(one => name(one) === focus)?.focus({preventScroll: true});
  }

  async function ask() {
    const start = performance.now();
    const answer = await fetch(location.href, {cache: 'no-store', redirect: 'error', signal: AbortSignal.timeout(LIMIT)});
    const text = await answer.text(), took = performance.now() - start;
    const next = new DOMParser().parseFromString(text, 'text/html');
    // Something between the browser and the hub can answer too, for example a proxy with its own page.
    const gone = [401, 403, 404].includes(answer.status);
    if (!next.querySelector('body>.bar') || !(answer.ok || gone)) throw new Error('not a page of the hub');
    failed = 0;
    for (let n = 0; busy() && !gone && n < 10; n++) await pause(500);
    if (gone) {
      stopped = true;  // The visit has ended, or this person may not see the page any more.
      show(next);
    } else if (busy()) {
      if (Date.now() - last > OLD) say('Updates wait until you finish.');
    } else if (['style', 'script'].some(one => next.querySelector(one)?.textContent !== document.querySelector(one)?.textContent)) {
      stopped = true;  // The hub has a new version.
      location.reload();
    } else {
      show(next);
      last = Date.now();
    }
    // A page that is slow to make, such as a search, comes less often.
    return Math.min(SLOW, Math.max(EVERY, 10 * took));
  }

  async function update() {
    clearTimeout(timer);
    if (running || stopped || document.hidden) return;
    running = true;
    let wait;
    try {
      wait = await ask();
    } catch {
      // One failure can be a page that closes, or a hub that restarts.
      if (++failed > 1) say('The hub does not answer.');
      wait = failed > 1 ? SLOW : AGAIN;
    }
    running = false;
    if (!stopped && !document.hidden) timer = setTimeout(update, wait);
  }

  const here = new URL(location);
  if (here.searchParams.has('done')) {  // Otherwise the message would stay for ever.
    here.searchParams.delete('done');
    history.replaceState(null, '', here);
  }
  for (const kind of ['pointerdown', 'pointermove', 'pointerup', 'pointercancel', 'keydown'])
    addEventListener(kind, () => {
      used = Date.now();
      if (kind !== 'pointermove' && kind !== 'keydown') down = kind === 'pointerdown';
    }, {passive: true, capture: true});
  document.addEventListener('visibilitychange', () => document.hidden ? clearTimeout(timer) : update());
  addEventListener('online', update);
  addEventListener('pageshow', event => event.persisted && update());
  timer = setTimeout(update, EVERY);
})();
