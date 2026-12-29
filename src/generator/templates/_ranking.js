// Ranking for tables with a guest filter. Follows src/processor/ranking.py:
// equal times share a position, and the next position is skipped.
function formatDuration(seconds) {
    const pad = n => n.toString().padStart(2, '0');
    const hours = Math.floor(seconds / 3600);
    const mins = Math.floor((seconds % 3600) / 60);
    const secs = seconds % 60;
    return hours > 0 ? `${hours}:${pad(mins)}:${pad(secs)}` : `${mins}:${pad(secs)}`;
}

// Hide or show guests, then rank the rows that are left by data-time.
// Returns the position of each rider by data-rider-id.
function rankTable(table, showGuests) {
    const positions = {};
    const rows = Array.from(table.querySelectorAll('tbody tr'));
    rows.forEach(row => {
        row.classList.toggle('guest-hidden', !showGuests && row.dataset.guest === 'true');
    });

    let leaderTime = null;
    let lastTime = null;
    let position = 0;
    rows.filter(row => !row.classList.contains('guest-hidden') && row.dataset.time)
        .sort((a, b) => Number(a.dataset.time) - Number(b.dataset.time))
        .forEach((row, index) => {
            const time = Number(row.dataset.time);
            if (leaderTime === null) leaderTime = time;
            if (time !== lastTime) position = index + 1;
            lastTime = time;

            const gap = time - leaderTime;
            row.dataset.position = position;
            row.classList.toggle('first', position === 1);
            row.querySelector('.position').innerHTML = `<span class="place"><b>${position}</b></span>`;
            row.querySelector('.gap').textContent = gap === 0 ? '-' : '+' + formatDuration(gap);
            positions[row.dataset.riderId] = position;
        });
    return positions;
}

// Call onChange(showGuests) now, and whenever the checkbox changes.
function setUpGuestFilter(onChange) {
    const STORAGE_KEY = 'kwcc-tdz-show-guests';
    const checkbox = document.getElementById('global-show-guests');
    if (!checkbox) return;

    checkbox.checked = localStorage.getItem(STORAGE_KEY) !== 'false';
    onChange(checkbox.checked);
    checkbox.addEventListener('change', () => {
        localStorage.setItem(STORAGE_KEY, checkbox.checked.toString());
        onChange(checkbox.checked);
    });
}
