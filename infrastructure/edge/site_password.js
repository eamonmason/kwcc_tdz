// CloudFront runs this before every request, including those for cached files.
// It lets through browsers that have given the site password, and shows the rest
// a page that asks for it.
//
// The key-value store holds a key made from the password, not the password. The
// results processor puts it there (src/site_password.py). Changing the password
// changes the key, so everyone is asked for the new one.
//
// The visitor's browser makes the key from the password, because it is too slow to
// do here. That is on purpose: it makes guessing slow too. The password itself is
// never sent.
//
// CloudFront limits this file to 10 KB. It cannot read a form that is posted, so
// the page sends the key in a header.
import cf from 'cloudfront';
import crypto from 'crypto';

const COOKIE = 'tdz-access';
const HEADER = 'x-site-key';
const DAYS = 180;

function sign(key, text) {
    return crypto.createHmac('sha256', key).update(text).digest('hex');
}

// Takes the same time wherever the first difference is
function same(a, b) {
    if (a.length !== b.length) return false;
    let difference = 0;
    for (let i = 0; i < a.length; i++) {
        difference |= a.charCodeAt(i) ^ b.charCodeAt(i);
    }
    return difference === 0;
}

// A cookie is the time it expires, and a signature that only the key can make
function isValid(cookie, key) {
    const parts = cookie.split('.');
    return parts.length === 2 && Number(parts[0]) > Date.now() / 1000 &&
        same(parts[1], sign(key, parts[0]));
}

function answer(statusCode, statusDescription, type, data) {
    return {
        statusCode: statusCode,
        statusDescription: statusDescription,
        headers: {
            'content-type': { value: type },
            'cache-control': { value: 'no-store' },
            'x-robots-tag': { value: 'noindex, nofollow' },
        },
        body: { encoding: 'text', data: data },
    };
}

const PAGE = `<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>KWCC Tour de Zwift live results (unofficial)</title>
<style>
body{margin:0;font:1.1rem/1.5 -apple-system,'Segoe UI',Roboto,Arial,sans-serif;background:#1a1a2e;color:#333}
main{max-width:24rem;margin:12vh auto;padding:2rem;background:#fff;border-radius:8px}
@media(max-width:26rem){main{margin:1rem}}
h1{margin:0 0 .5rem;font-size:1.5rem}
label{display:block;margin:1.5rem 0 .25rem;font-weight:600}
input,button{box-sizing:border-box;width:100%;padding:.75rem;font:inherit;border:1px solid #6c757d;border-radius:4px}
button{margin-top:1rem;border:0;background:#c24f00;color:#fff;font-weight:600;cursor:pointer}
#problem{color:#b00020;font-weight:600;min-height:1.5em;margin:.5rem 0 0}
</style>
</head>
<body>
<main>
<h1>KWCC Tour de Zwift</h1>
<p>Unofficial live results for club members.</p>
MESSAGE
</main>
</body>
</html>`;

const FORM = `<form id="form">
<label for="password">Club password</label>
<input id="password" type="password" autocomplete="current-password" aria-describedby="problem" required autofocus>
<p id="problem" role="alert"></p>
<button id="show">Show results</button>
</form>
<p>This is the password shared with club members for the Tour de Zwift. This browser will remember it.</p>
<script>
// Must match make_key in src/site_password.py
async function makeKey(password) {
    const text = new TextEncoder();
    const secret = await crypto.subtle.importKey(
        'raw', text.encode(password.trim()), 'PBKDF2', false, ['deriveBits']);
    const bits = await crypto.subtle.deriveBits(
        {name: 'PBKDF2', hash: 'SHA-256', salt: text.encode('kwcc-tdz-site'), iterations: 600000},
        secret, 256);
    return Array.from(new Uint8Array(bits), b => b.toString(16).padStart(2, '0')).join('');
}

document.getElementById('form').addEventListener('submit', async event => {
    event.preventDefault();
    const problem = document.getElementById('problem');
    const password = document.getElementById('password').value;
    const button = document.getElementById('show');
    problem.textContent = '';
    button.disabled = true;
    button.textContent = 'Checking the password';
    try {
        const response = await fetch(location.pathname, {
            cache: 'no-store',
            headers: {'${HEADER}': await makeKey(password)},
        });
        if (response.ok) location.reload();
        else problem.textContent = 'That password is not right. Try again.';
    } catch (error) {
        problem.textContent = 'Could not connect. Try again.';
    }
    button.disabled = false;
    button.textContent = 'Show results';
});
</script>`;

async function handler(event) {
    const request = event.request;
    let key = '';
    try {
        key = await cf.kvs().get('key');
    } catch (error) {
        // Stay closed. Nobody has saved a password, or it cannot be read
        console.log('No site password: ' + error);
    }
    if (!key) {
        const message = '<p>The password has not been set up yet. Try again later.</p>';
        return answer(503, 'Service Unavailable', 'text/html; charset=utf-8',
            PAGE.replace('MESSAGE', () => message));
    }

    const sent = request.headers[HEADER];
    if (sent) {
        if (!same(sent.value, key)) {
            return answer(401, 'Unauthorized', 'text/plain', 'Wrong password');
        }
        const seconds = DAYS * 86400;
        const expires = String(Math.floor(Date.now() / 1000) + seconds);
        const response = answer(200, 'OK', 'text/plain', 'OK');
        response.cookies = {};
        response.cookies[COOKIE] = {
            value: expires + '.' + sign(key, expires),
            attributes: `Path=/; Max-Age=${seconds}; Secure; HttpOnly; SameSite=Lax`,
        };
        return response;
    }

    const cookie = request.cookies && request.cookies[COOKIE];
    if (cookie && isValid(cookie.value, key)) return request;
    return answer(401, 'Unauthorized', 'text/html; charset=utf-8',
        PAGE.replace('MESSAGE', () => FORM));
}
