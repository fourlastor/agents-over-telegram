"""HTML for the dashboard, without scripts.

``tag`` escapes everything that is not already Markup, so a message or a name
cannot become HTML when somebody forgets to escape it.
"""
from __future__ import annotations

import base64
import hashlib
import html
import time

STYLE = '''
:root{color-scheme:light dark;--page:#f6f6f4;--card:#fff;--text:#1c1d1f;--soft:#5d6066;--line:#dcdcd7;--link:#0b57b0;
--good:#1a6b3c;--bad:#a8261b;--warn:#875000}
@media(prefers-color-scheme:dark){:root{--page:#16171a;--card:#1f2125;--text:#e8e8e6;--soft:#a5a8ae;--line:#35383e;
--link:#8dbcff;--good:#7fd3a0;--bad:#ff9d93;--warn:#f0bd6a}}
*{box-sizing:border-box}
body{margin:0;background:var(--page);color:var(--text);font:16px/1.5 system-ui,sans-serif}
header,main{max-width:66rem;margin:0 auto;padding:0 1rem}
header{display:flex;flex-wrap:wrap;align-items:center;gap:.25rem 1.25rem;padding-block:1rem}
header form{margin-left:auto}
main{padding-bottom:4rem}
a{color:var(--link)}
a[aria-current]{color:var(--text);font-weight:600;text-decoration:none}
h1{font-size:1.5rem;line-height:1.25;margin:1rem 0}
h2{font-size:1.125rem;margin:2rem 0 .5rem}
h3{font-size:.875rem;margin:.75rem 0 0;color:var(--soft)}
ul{margin:.25rem 0;padding-left:1.25rem}
p{max-width:42rem}
.soft{color:var(--soft)}.good{color:var(--good)}.bad{color:var(--bad)}.warn{color:var(--warn)}
.small{font-size:.875rem}
.notice{border:1px solid var(--line);background:var(--card);border-radius:.5rem;padding:.75rem 1rem}
.wide{overflow-x:auto;border:1px solid var(--line);background:var(--card);border-radius:.5rem}
table{width:100%;border-collapse:collapse}
th,td{text-align:left;padding:.5rem .75rem;border-top:1px solid var(--line)}
tr:first-child>*{border-top:0}
.time{white-space:nowrap}
th{font-size:.875rem;font-weight:600;color:var(--soft)}
td.end{text-align:right}
.level-1{padding-left:2rem}.level-2{padding-left:3.25rem}.level-3{padding-left:4.5rem}.level-4{padding-left:5.75rem}
article{border:1px solid var(--line);background:var(--card);border-radius:.5rem;padding:.75rem 1rem;margin:.75rem 0}
article header{all:unset;display:flex;flex-wrap:wrap;gap:0 .75rem}
article .time{margin-left:auto}
.text{white-space:pre-wrap;overflow-wrap:anywhere;margin:.5rem 0 0;max-width:none}
.search{display:flex;flex-wrap:wrap;gap:.75rem;align-items:end;margin:1rem 0}
label{display:grid;gap:.25rem;font-size:.875rem;color:var(--soft)}
input,select,button{font:inherit;color:inherit;background:var(--card);border:1px solid var(--soft);border-radius:.375rem;
padding:.375rem .75rem;min-height:2.5rem;max-width:100%}
button{cursor:pointer}
button.main{background:var(--link);border-color:var(--link);color:var(--page)}
button.danger{color:var(--bad);border-color:currentColor}
:focus-visible{outline:3px solid var(--link);outline-offset:2px}
dl{display:grid;grid-template-columns:max-content 1fr;gap:.25rem 1.5rem}
dt{color:var(--soft)}dd{margin:0;overflow-wrap:anywhere}
@media(max-width:40rem){dl{grid-template-columns:1fr}dd{margin-bottom:.5rem}}
'''

POLICY = ("default-src 'none'; style-src 'sha256-" + base64.b64encode(hashlib.sha256(STYLE.encode()).digest()).decode()
          + "'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")


class Markup(str):
    """Text that is HTML already."""


def _text(value) -> str:
    if isinstance(value, Markup):
        return value
    clean = ''.join(c if c in '\n\t' or not (ord(c) < 32 or 127 <= ord(c) < 160) else '\ufffd' for c in str(value))
    return html.escape(clean)


def join(*parts) -> Markup:
    """Parts can be text, Markup, None, or lists of these."""
    return Markup(''.join(join(*part) if isinstance(part, (list, tuple)) else _text(part)
                          for part in parts if part is not None))


def tag(name: str, /, *children, **attributes) -> Markup:
    shown = ''.join(f' {key.rstrip("_").replace("_", "-")}' + ('' if value is True else f'="{_text(value)}"')
                    for key, value in attributes.items() if value is not None and value is not False)
    end = '' if name in ('input', 'meta') else f'</{name}>'
    return Markup(f'<{name}{shown}>{join(*children)}{end}')


def link(target: str, /, *text, **attributes) -> Markup:
    return tag('a', *text, href=target, **attributes)


def table(titles, rows) -> Markup:
    return tag('div', tag('table', tag('tr', [tag('th', title, scope='col') for title in titles]), rows), class_='wide',
               tabindex='0', role='region', aria_label=titles[0])


def row(*cells) -> Markup:
    return tag('tr', [cell if isinstance(cell, Markup) and cell.startswith('<td') else tag('td', cell) for cell in cells])


def form(target: str, label: str, fields: dict, *, class_: str | None = None) -> Markup:
    return tag('form', [tag('input', type='hidden', name=name, value=value) for name, value in fields.items()],
               tag('button', label, class_=class_), method='post', action=target)


def moment(at: float) -> str:
    return time.strftime('%d %b %Y, %H:%M UTC', time.gmtime(at))


def ago(at: float | None, now: float) -> str:
    if at is None:
        return 'never'
    seconds = max(0, int(now - at))
    for size, name in ((86400, 'day'), (3600, 'hour'), (60, 'minute')):
        if seconds >= size:
            count = seconds // size
            return f'{count} {name}{"s" if count > 1 else ""} ago'
    return 'just now'


def size(count: int) -> str:
    value, units = float(count), ['bytes', 'KB', 'MB', 'GB', 'TB']
    while value >= 1000 and len(units) > 1:
        value, _ = value / 1000, units.pop(0)
    return f'{value:.0f} {units[0]}' if units[0] == 'bytes' or value >= 100 else f'{value:.1f} {units[0]}'


def count(number: int, one: str, many: str | None = None) -> str:
    return f'{number:,} {one if number == 1 else many or one + "s"}'


def page(title: str, *content, menu=None) -> bytes:
    return ('<!DOCTYPE html>' + tag('html', tag('head', tag('meta', charset='utf-8'),
                                   tag('meta', name='viewport', content='width=device-width,initial-scale=1'),
                                   tag('title', f'{title} – AOT hub'), tag('style', Markup(STYLE))),
                       tag('body', menu, tag('main', tag('h1', title), *content)), lang='en')).encode('utf-8', 'replace')
