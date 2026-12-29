// Shows new results on open pages, and finds the rider using this browser.
(function() {
    'use strict';

    const MY_RIDER_KEY = 'kwcc-tdz-my-rider';
    // The fetcher runs every few minutes, so a longer gap means that it is failing
    const LATE_MINUTES = 12;
    const root = document.body.dataset.root;
    const pollMs = Number(document.body.dataset.pollSeconds) * 1000;
    const pageName = location.pathname.split('/').pop() || 'index.html';
    const status = document.getElementById('live-status');
    const lateBar = document.getElementById('late-bar');
    const news = document.getElementById('live-news');
    let live = null;

    function pageVersion(page) {
        return page.querySelector('meta[name="page-version"]')?.content;
    }

    // Find me

    function showMyRider() {
        const id = localStorage.getItem(MY_RIDER_KEY) || '';
        document.querySelectorAll('[data-rider-id]').forEach(item => {
            item.classList.toggle('my-row', item.dataset.riderId === id);
        });
        document.querySelectorAll('[data-signed-up]').forEach(ride => {
            const mine = ride.dataset.signedUp.trim().split(' ')
                .map(entry => entry.split(':'))
                .find(([riderId]) => id && riderId === id);
            const you = ride.querySelector('.you');
            ride.classList.toggle('my-ride', Boolean(mine));
            you.hidden = !mine;
            if (!mine) return;
            const letter = mine[1];
            const letters = ride.dataset.letters;
            you.textContent = letter ? `You’re in ${letter}` : 'You’re in';
            if (letter && !letters.includes(letter)) {
                you.textContent += `. Change to ${letters.split('').join(' or ')}`;
            }
        });
        const select = document.getElementById('my-rider-select');
        if (!select) return;
        const listed = Array.from(select.options).some(option => option.value === id);
        select.value = listed ? id : '';
        document.querySelectorAll('[data-card-for]').forEach(card => {
            card.hidden = card.dataset.cardFor !== select.value;
        });
    }

    function setUpMyRider() {
        document.getElementById('my-rider-select')?.addEventListener('change', event => {
            localStorage.setItem(MY_RIDER_KEY, event.target.value);
            showMyRider();
        });
        showMyRider();
    }

    // Live updates

    function showStatus() {
        if (!live || !live.checked_at) return;
        const checked = new Date(live.checked_at);
        const minutes = Math.floor((Date.now() - checked) / 60000);
        const late = live.in_progress && minutes >= LATE_MINUTES;
        const time = checked.toLocaleTimeString('en-GB', {hour: '2-digit', minute: '2-digit'});
        const day = checked.toLocaleDateString('en-GB', {weekday: 'short', day: 'numeric', month: 'short'});
        const today = checked.toDateString() === new Date().toDateString();
        const when = today ? time : `${time} on ${day}`;

        status.classList.toggle('on', live.in_progress && !late);
        if (late === lateBar.hidden) {
            news.textContent = late ? 'Results are late.' : 'Results are up to date.';
        }
        lateBar.hidden = !late;
        lateBar.textContent = `No answer from ZwiftPower since ${when}. New times may be missing.`;
        status.classList.toggle('late', late);
        if (late) {
            status.textContent = 'Late';
        } else if (!live.in_progress) {
            status.textContent = `Checked at ${when}`;
        } else {
            status.textContent = minutes < 1 ? 'Live, just checked' : `Live, ${minutes} min ago`;
        }
    }

    // The times in each rider's row, to see which ones are new or different
    function rowTexts(main) {
        const texts = new Map();
        main.querySelectorAll('tr[data-rider-id]').forEach(row => {
            const table = row.closest('section').id;
            const times = Array.from(row.querySelectorAll('.time, .stage-time'), cell => cell.textContent.trim());
            texts.set(`${table} ${row.dataset.riderId}`, times.join(' '));
        });
        return texts;
    }

    // Describes a link or control, to find the same one after an update
    function describeControl(control) {
        const what = control.getAttribute('href') || control.id || control.textContent.trim();
        return [
            control.closest('table, section')?.id,
            control.closest('[data-rider-id]')?.dataset.riderId,
            control.tagName,
            what,
        ].join('|');
    }

    // Replace the results, and keep what the person had chosen
    function showNewPage(page) {
        const main = document.querySelector('main');
        const before = rowTexts(main);
        const focused = main.contains(document.activeElement) && describeControl(document.activeElement);
        const choices = Array.from(main.querySelectorAll('select[id]'), s => [s.id, s.value]);
        const open = Array.from(main.querySelectorAll('details[open][id]'), d => d.id);
        const sorted = Array.from(main.querySelectorAll('table[id]'), table => {
            const header = table.querySelector('th.asc, th.desc');
            return header && [table.id, header.dataset.sort, header.classList.contains('asc')];
        }).filter(Boolean);
        const scroll = Array.from(main.querySelectorAll('.table-wrapper'), w => w.scrollLeft);

        main.replaceWith(document.adoptNode(page.querySelector('main')));
        document.querySelector('meta[name="page-version"]').content = pageVersion(page);

        choices.forEach(([id, value]) => {
            const select = document.getElementById(id);
            if (select && Array.from(select.options).some(o => o.value === value)) {
                select.value = value;
            }
        });
        open.forEach(id => document.getElementById(id)?.setAttribute('open', ''));
        setUp();
        sorted.forEach(([id, key, ascending]) => {
            const table = document.getElementById(id);
            if (table) sortTable(table, key, ascending);
        });
        const wrappers = document.querySelectorAll('main .table-wrapper');
        if (wrappers.length === scroll.length) {
            wrappers.forEach((wrapper, index) => { wrapper.scrollLeft = scroll[index]; });
        }

        const after = rowTexts(document.querySelector('main'));
        document.querySelectorAll('main tr[data-rider-id]').forEach(row => {
            const key = `${row.closest('section').id} ${row.dataset.riderId}`;
            row.classList.toggle('just-changed', before.get(key) !== after.get(key));
        });
        if (focused) {
            Array.from(document.querySelectorAll('main :is(a, button, input, select, summary)'))
                .find(control => describeControl(control) === focused)
                ?.focus({preventScroll: true});
        }
        news.textContent = `Results updated at ${new Date().toLocaleTimeString('en-GB', {hour: '2-digit', minute: '2-digit'})}.`;
    }

    async function check() {
        const answer = await fetch(`${root}live.json`, {cache: 'no-store'});
        if (answer.status === 401) {
            // The password has changed, so show the page that asks for it
            location.reload();
            return;
        }
        if (!answer.ok) return;
        live = await answer.json();

        const latest = live.pages[pageName];
        const choosing = document.activeElement?.matches('main select');
        if (!latest || latest === pageVersion(document) || choosing) return;
        const response = await fetch(location.pathname, {cache: 'no-store'});
        if (!response.ok) return;
        const page = new DOMParser().parseFromString(await response.text(), 'text/html');
        // A copy kept by the network can be older than live.json. If so, try later
        if (!page.querySelector('main') || pageVersion(page) === pageVersion(document)) return;
        if (page.body.dataset.design !== document.body.dataset.design) {
            // The styles or scripts have changed too, so the whole page must be new
            location.reload();
            return;
        }
        showNewPage(page);
    }

    async function checkAndShow() {
        if (document.hidden) return;
        try {
            await check();
        } catch (error) {
            // Offline or a passing fault. The status shows when it was last checked
            console.warn('Could not look for new results', error);
        }
        showStatus();
    }

    function setUp() {
        window.setUpPage?.();
        setUpMyRider();
    }

    setUp();
    checkAndShow();
    setInterval(checkAndShow, pollMs);
    document.addEventListener('visibilitychange', checkAndShow);
})();
