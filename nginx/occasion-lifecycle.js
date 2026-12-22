import deadlines from '/usr/share/nginx/html/occasion-lifecycle.js';

function noStore(r) {
    r.headersOut['Cache-Control'] = 'no-store';
    r.headersOut['CDN-Cache-Control'] = 'no-store';
    r.headersOut['Cloudflare-CDN-Cache-Control'] = 'no-store';
}

function markMissing(r) {
    noStore(r);
    r.headersOut['X-Robots-Tag'] = 'noindex, follow';
}

function notFound(r) {
    markMissing(r);
    r.headersOut['Content-Type'] = 'text/plain; charset=utf-8';
    r.return(404, 'Not found\n');
}

function validDeadline(deadline) {
    return deadline && Number.isFinite(deadline.endedAt) &&
        Number.isFinite(deadline.expiresAt) && deadline.endedAt < deadline.expiresAt;
}

function activeSlugs() {
    const now = Date.now();
    const slugs = Object.keys(deadlines).filter(slug =>
        validDeadline(deadlines[slug]) && now < deadlines[slug].endedAt,
    );
    return ':' + slugs.join(':') + ':';
}

function guard(r) {
    noStore(r);
    if (r.uri === '/special/') return;
    // Without a query string, njs reads $args as undefined.
    const query = r.variables.args ? '?' + r.variables.args : '';
    if (r.uri === '/special/index.html') {
        r.return(301, '/special/' + query);
        return;
    }
    const calendar = /^\/special\/([a-z0-9-]+)\/calendar\/(\d{4}-\d{2}-\d{2})\.ics$/.exec(r.uri);
    const detail = /^\/special\/([a-z0-9-]+)(?:\/|\/index\.html|\.html)?$/i.exec(r.uri);
    const match = calendar || detail;
    // An occasion published under an earlier slug redirects for as long as its page lives.
    const movedTo = match && deadlines[match[1]] && deadlines[match[1]].movedTo;
    const slug = movedTo || (match && match[1]);
    const deadline = match && deadlines[slug];
    const now = Date.now();
    if (!validDeadline(deadline) || now >= deadline.expiresAt || (detail && r.uri !== r.uri.toLowerCase())) {
        if (detail) r.internalRedirect('@missing_occasion');
        else notFound(r);
        return;
    }
    if (movedTo) {
        r.return(301, '/special/' + slug + '/' + (calendar ? 'calendar/' + calendar[2] + '.ics' : '') + query);
        return;
    }
    if (calendar) {
        const expiresAt = deadline.calendar && deadline.calendar[calendar[2]];
        if (!Number.isFinite(expiresAt) || now >= expiresAt) {
            notFound(r);
            return;
        }
        r.headersOut['Content-Type'] = 'text/calendar; charset=utf-8';
        r.headersOut['Content-Disposition'] = 'attachment; filename="' + calendar[1] + '-' + calendar[2] + '.ics"';
        r.headersOut['X-Robots-Tag'] = 'noindex, follow';
        return;
    }
    if (now >= deadline.endedAt) r.headersOut['X-Robots-Tag'] = 'noindex, follow';
    const canonical = '/special/' + match[1] + '/';
    if (r.uri !== canonical) r.return(301, canonical + query);
}

export default { activeSlugs, guard, markMissing, noStore, notFound };
