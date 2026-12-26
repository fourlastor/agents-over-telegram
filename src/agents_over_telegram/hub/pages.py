"""HTML for the dashboard. The only scripts are ``live.js`` and ``copy.js``, and every page works without them.

``tag`` escapes everything that is not already Markup, so a message or a name
cannot become HTML when somebody forgets to escape it.
"""
from __future__ import annotations

import base64
import hashlib
import html
import time
from pathlib import Path

STYLE = '''
@font-face{font-family:"Hanken Grotesk";src:url(/dashboard/font.woff2) format("woff2");font-weight:400 800;font-display:swap}
@view-transition{navigation:auto}
:root{color-scheme:light dark;--page:#f1f4f7;--card:#fff;--text:#14181f;--soft:#525c6a;--line:#dbe1e8;--field:#7d8897;--hover:#f7f9fb;
--link:#0b57b0;--good:#0d6b45;--bad:#b3231c;--warn:#7d4e00;--bar:#14181f;--sign:#ffe28a;--sign-text:#14181f;--sign-line:#e3c15c;--sign-icon:#14181f;
--band:#3d4654;--track:#3d4654;--ease:cubic-bezier(.23,1,.32,1)}
.line-0{--band:#cf222b;--track:#cf222b}.line-1{--band:#00774f;--track:#00774f}.line-2{--band:#0b62b8;--track:#0b62b8}
.line-3{--band:#7a3cb4;--track:#7a3cb4}.line-4{--band:#b04f07;--track:#b04f07}.line-5{--band:#00717c;--track:#00717c}
.line-6{--band:#b32774;--track:#b32774}
@media(prefers-color-scheme:dark){:root{--page:#0e1116;--card:#191e26;--text:#eceff3;--soft:#a4aebc;--line:#2d3541;--field:#6d7889;--hover:#1f252f;
--link:#8cbcff;--good:#6fd3a5;--bad:#ff9a92;--warn:#f3c25b;--bar:#191e26;--sign:#3d3210;--sign-text:#fff1c2;--sign-line:#66551f;--sign-icon:#f7cd4b;
--track:#a4aebc}
.line-0{--track:#ff6a6a}.line-1{--track:#38c78e}.line-2{--track:#5caaff}.line-3{--track:#bb90ff}.line-4{--track:#f79a50}.line-5{--track:#40c4d0}
.line-6{--track:#ff80bd}}
*,::before,::after{box-sizing:border-box}
html{-webkit-text-size-adjust:100%;overflow-anchor:none;scrollbar-color:var(--field) var(--page);accent-color:var(--link)}
body{margin:0;background:var(--page);color:var(--text);font:1rem/1.5 "Hanken Grotesk",system-ui,sans-serif;-webkit-tap-highlight-color:transparent}
::selection{background:#ffd54a;color:#14181f}
h1,h2,h3,p,ul,ol,dl{margin:0}ul,ol{padding:0;list-style:none}
h1{font-size:2.75rem;font-weight:800;line-height:1.1;letter-spacing:-.025em;text-wrap:balance;overflow-wrap:anywhere}
h2{font-size:1.375rem;font-weight:800;line-height:1.25;letter-spacing:-.01em;margin:2.25rem 0 .75rem;overflow-wrap:anywhere}
h3{font-size:1rem;font-weight:700;margin:1rem 0 .125rem}
p{max-width:70ch}b{font-weight:700}
a{color:var(--link);text-underline-offset:.18em;text-decoration-thickness:1px}
.soft{color:var(--soft)}.good{color:var(--good)}.bad{color:var(--bad)}.warn{color:var(--warn)}
.good,.bad,.warn{font-weight:600}
.small{font-size:.875rem}.number{font-variant-numeric:tabular-nums}
.hidden{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%);white-space:nowrap}
svg{display:block;flex:none;fill:none;stroke:currentColor;stroke-width:2.5;stroke-linecap:round;stroke-linejoin:round}
.bar,.band,main{padding-inline:max(1.5rem,calc(50vw - 41rem))}
.bar{display:flex;align-items:center;gap:.25rem;min-height:4rem;background:var(--bar);color:#fff;view-transition-name:bar}
.bar b{font-size:1.25rem;font-weight:800;margin-right:1.5rem;white-space:nowrap}
.bar nav,.tabs{display:flex;gap:.25rem}
.bar form{margin-left:auto}
.bar a,.bar button,.tabs a{display:flex;align-items:center;gap:.5rem;min-height:2.5rem;padding:.25rem 1rem;border:0;border-radius:2rem;
background:none;color:#d3d9e2;font-weight:600;text-decoration:none;white-space:nowrap}
.bar [aria-current],.tabs [aria-current]{background:#fff;color:#14181f}
.bar :focus-visible,.band :focus-visible{outline-color:#fff}
.badge{min-width:1.5rem;padding:0 .5rem;border-radius:1rem;background:#f7cd4b;color:#14181f;font-size:.875rem;font-weight:700;text-align:center}
.band{background:var(--band);color:#fff;padding-block:1.75rem 1rem}
.band>div{display:flex;align-items:center;gap:1rem}
.band .bullet{background:#fff;color:var(--band)}
.tabs{margin-top:1.25rem;margin-left:-1rem}.tabs a{color:#fff}
main{padding-block:2.5rem 5rem}.band+main{padding-block-start:1.75rem}.band+main>div>h2:first-child{margin-top:0}
.lead{margin-top:.5rem;font-size:1.125rem;color:var(--soft)}
.bullet{flex:none;display:grid;place-items:center;width:2.75rem;height:2.75rem;border-radius:.625rem;background:var(--band);color:#fff;
font-size:1.375rem;font-weight:800;line-height:1}
.notice{display:flex;gap:.75rem;margin-bottom:1.5rem;padding:.875rem 1.25rem;border-radius:.875rem;background:var(--card);max-width:none;overflow-wrap:anywhere}
.notice a{overflow-wrap:normal}
.notice svg{margin-top:.125rem;color:var(--good)}
.stale{position:sticky;z-index:3;top:0;margin:0;max-width:none;padding:.75rem max(1.5rem,calc(50vw - 41rem));background:var(--warn);color:var(--page);font-weight:600}
.stale[hidden],button[hidden]{display:none}
.panel{background:var(--card);border-radius:.875rem;overflow:hidden}
.panel>li,.panel>article{border-top:1px solid var(--line);padding:1rem 1.5rem}.panel>:first-child{border-top:0}
.panel.empty{padding:1.5rem;max-width:none}.panel.empty p+p{margin-top:.25rem}
.signs{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,28rem),1fr));gap:1px;margin-top:1.5rem;border-radius:.875rem;
overflow:hidden;background:var(--sign);color:var(--sign-text)}
.signs li{display:flex;gap:1rem;padding:1.125rem 1.5rem;box-shadow:0 0 0 1px var(--sign-line)}
.signs b{display:block;font-size:1.125rem;line-height:1.35;overflow-wrap:anywhere}.signs a{color:inherit}
.signs .where{font-size:.875rem;margin-top:.25rem}
.others{margin-top:0;background:var(--card);color:var(--text)}.others li{box-shadow:0 0 0 1px var(--line)}.others .mark{background:var(--soft);color:var(--card)}
.mark{flex:none;display:grid;place-items:center;width:1.625rem;height:1.625rem;border-radius:.4375rem;background:var(--sign-icon);color:var(--sign)}
.projects{display:grid;gap:.75rem}
.projects>li{position:relative;display:grid;grid-template-columns:16rem 1fr 9rem;align-items:center;gap:1.5rem;padding:1.375rem 1.5rem;
background:var(--card);border-radius:.875rem}
.name{display:flex;align-items:center;gap:.875rem;min-width:0}.name>div{min-width:0}
.name a{display:block;color:inherit;font-size:1.25rem;font-weight:700;line-height:1.25;text-decoration:none;overflow-wrap:anywhere}
.name a::after{content:"";position:absolute;inset:0;border-radius:.875rem}
.name a:focus-visible{outline:0}.name a:focus-visible::after{outline:3px solid var(--link);outline-offset:2px}
.total{text-align:right}.total b{display:block;font-size:1.625rem;font-weight:800;line-height:1.1}
.stations{display:grid;grid-template-columns:repeat(6,minmax(0,1fr))}
.stations li{position:relative;padding:2.25rem .25rem 0;text-align:center;font-weight:600;font-size:.9375rem;line-height:1.3;overflow-wrap:anywhere}
.cause{display:none}.unseen{display:flex;align-items:center;gap:.625rem;margin-top:.75rem;font-size:.9375rem;font-weight:600}
.stations small{display:block;font-size:.8125rem;font-weight:400;color:var(--soft)}
.stations li::before{content:"";position:absolute;z-index:0;left:50%;top:.625rem;width:100%;height:.5rem;background:var(--track)}
.stations li:last-child::before{display:none}
.stations li.cut::before{background:linear-gradient(90deg,var(--track) 32%,transparent 32% 68%,var(--track) 68%)}
.stations li::after,.stop::after{content:"";position:absolute;z-index:1;left:50%;top:0;width:1.75rem;height:1.75rem;margin-left:-.875rem;
border:.375rem solid var(--track);border-radius:50%;background:var(--card)}
.stations li.off::after,.stop.off::after{border:.1875rem dashed var(--field)}
.stations li.more::after{border-radius:.5rem;border-width:.25rem}
.track .mark,.link .mark{background:#f7cd4b;color:#14181f}
.stations .mark{position:absolute;z-index:2;left:100%;top:.0625rem;margin-left:-.8125rem}
.stop{position:relative;display:grid;grid-template-columns:minmax(0,1.6fr) minmax(0,1.1fr) minmax(0,1.6fr) 12.5rem;align-items:center;gap:.25rem 1.5rem;
padding-block:1.125rem;padding-left:4.75rem!important;min-height:5rem}
.stop::before{content:"";position:absolute;left:2.125rem;top:-1px;bottom:0;width:.5rem;background:var(--track)}
.stop:first-child::before{top:50%}.stop:last-child::before{bottom:50%}.stop:only-child::before{display:none}
.stop::after{left:2.375rem;top:50%;margin-top:-.875rem}
.stop b,.pair b{overflow-wrap:anywhere}.stop b{display:block;font-size:1.125rem;line-height:1.3}
.end{justify-self:end}.stop .end{display:flex;gap:.5rem}
.pair{display:grid;grid-template-columns:minmax(0,1fr) auto 5.5rem;align-items:center;gap:.5rem 1.5rem;min-height:4.5rem}
.pair>div:first-child{display:flex;flex-wrap:wrap;align-items:center;gap:.25rem .75rem}
.link{flex:none;position:relative;width:4.5rem;height:.5rem;background:var(--track);border-radius:.25rem}
.link.cut{background:linear-gradient(90deg,var(--track) 24%,transparent 24% 76%,var(--track) 76%)}
.link .mark{position:absolute;left:50%;top:50%;margin:-.8125rem 0 0 -.8125rem}
.pair{scroll-margin:1.5rem}.pair:target{background:var(--hover);outline:3px solid var(--track);outline-offset:-3px;border-radius:.875rem}
.before{margin-bottom:.75rem;max-width:none}
.note{margin-top:.75rem;font-size:.875rem;color:var(--soft)}
.tree{padding:.5rem 0}.tree>li{padding-block:.25rem}
.tree ul{padding-left:2.25rem}.tree li{position:relative}
.tree .row{position:relative;display:grid;grid-template-columns:minmax(0,1fr) 10rem 14rem;align-items:baseline;gap:.125rem 1.5rem;padding:.75rem 0 .75rem 2.25rem}
.tree .row:not(:last-child)::before{content:"";position:absolute;left:.5625rem;top:1.5rem;bottom:0;width:.25rem;background:var(--track)}
.tree .row::after{content:"";position:absolute;left:0;top:.8125rem;width:1.375rem;height:1.375rem;border:.3125rem solid var(--track);
border-radius:50%;background:var(--card)}
.tree .row.off::after{border:.1875rem dashed var(--field)}
.tree ul>li::before{content:"";position:absolute;left:-1.6875rem;top:0;width:1.75rem;height:1.625rem;border:solid var(--track);border-width:0 0 .25rem .25rem;
border-bottom-left-radius:.875rem}
.tree ul>li:not(:last-child)::after{content:"";position:absolute;left:-1.6875rem;top:0;bottom:0;width:.25rem;background:var(--track)}
.tree b,.tree .id{overflow-wrap:anywhere}
.log>article{display:grid;grid-template-columns:10.5rem minmax(0,1fr);gap:.25rem 1.5rem;padding-block:1.25rem}
.log header{display:flex;flex-wrap:wrap;align-items:center;gap:.125rem .75rem;overflow-wrap:anywhere}
.log header b{display:inline-flex;flex-wrap:wrap;align-items:center;gap:.125rem .5rem;font-size:1.0625rem}.log header svg{color:var(--track)}
.log .time{font-size:.875rem;line-height:1.75rem}.log .time a{color:var(--soft)}
.log ul{list-style:disc;padding-left:1.25rem}.log li{max-width:70ch;overflow-wrap:anywhere}.log h3:first-child{margin-top:0}
.text{white-space:pre-wrap;overflow-wrap:anywhere;margin-top:.375rem;max-width:75ch}
.more-text{margin-top:.5rem}
.search{display:flex;flex-wrap:wrap;gap:.75rem;align-items:end;margin-bottom:1.25rem}
.search label:first-child{flex:1 1 16rem}.search label:nth-child(2){flex:0 1 14rem}
.settings{display:flex;flex-wrap:wrap;gap:1rem;align-items:end}.settings label{flex:1 1 16rem}
.boxes{flex:1 0 100%;display:flex;flex-wrap:wrap;gap:.5rem;min-width:0;margin:0;padding:0;border:0}
.boxes legend{margin-bottom:.375rem;padding:0;font-size:.875rem;font-weight:600}
.settings .boxes label{flex:none;display:flex;align-items:center;gap:.625rem;min-width:0;min-height:2.75rem;padding:.375rem 1rem .375rem .875rem;
border:1px solid var(--field);border-radius:.625rem;font-size:1rem;cursor:pointer;overflow-wrap:anywhere}
.settings .boxes label:has(:checked){border-color:var(--text);background:var(--hover)}.settings .boxes label:has(:disabled){color:var(--soft);cursor:default}
.boxes input{flex:none;width:1.25rem;height:1.25rem;min-height:0;margin:0;padding:0}
[list]::-webkit-calendar-picker-indicator{display:none!important}
.copy{display:flex;flex-wrap:wrap;align-items:center;gap:1rem}.copy p{flex:0 1 auto;margin:0;overflow-wrap:anywhere}
code{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:.9em;overflow-wrap:anywhere}
.person{display:flex;align-items:center;justify-content:space-between;gap:1rem}.person b{overflow-wrap:anywhere}
label{display:grid;gap:.375rem;font-size:.875rem;font-weight:600}
input,select,button,.button{font:inherit;font-size:1rem;color:inherit;background:var(--card);border:1px solid var(--field);border-radius:.625rem;
padding:.375rem .875rem;min-height:2.75rem;max-width:100%}
input,select{width:100%;font-weight:400;caret-color:var(--link)}
/* The browser's own arrow has no room at its right. The policy of the page allows no images, so two gradients draw it. */
select{appearance:none;padding-right:2.75rem;text-overflow:ellipsis;background-repeat:no-repeat;background-size:6px 6px;
background-position:right calc(1rem + 5px) center,right 1rem center;
background-image:linear-gradient(45deg,#0000 calc(50% - 1px),currentColor 0 calc(50% + 1px),#0000 0),linear-gradient(-45deg,#0000 calc(50% - 1px),currentColor 0 calc(50% + 1px),#0000 0)}
@media(forced-colors:active){select{appearance:auto}}
button,.button{display:inline-flex;align-items:center;justify-content:center;font-weight:600;cursor:pointer;text-decoration:none;user-select:none;
touch-action:manipulation;transition:transform .16s var(--ease),background-color .12s ease,border-color .12s ease}
button:active,.button:active{transform:scale(.97)}
button.main,.button.main{background:var(--text);border-color:var(--text);color:var(--page);padding-inline:1.5rem}
button.danger{background:#b3231c;border-color:#b3231c;color:#fff;padding-inline:1.5rem}
.actions{display:flex;flex-wrap:wrap;gap:.75rem;margin-top:1.5rem}
:focus-visible{outline:3px solid var(--link);outline-offset:2px}
.wide{overflow-x:auto;background:var(--card);border-radius:.875rem}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
th,td{text-align:left;padding:.875rem 1.5rem;border-top:1px solid var(--line)}tr:first-child>*{border-top:0}
th{font-size:.875rem;font-weight:600;color:var(--soft);white-space:nowrap}
td{white-space:nowrap}td:first-child{font-weight:600;white-space:normal;overflow-wrap:anywhere;min-width:10rem}.right{text-align:right}
dl{display:grid;grid-template-columns:max-content minmax(0,1fr);gap:.5rem 2rem;margin-top:1rem;padding:1.25rem 1.5rem;background:var(--card);border-radius:.875rem}
dt{color:var(--soft)}dd{margin:0;overflow-wrap:anywhere}
.alone{max-width:32rem;margin:6vh auto 0;padding:2rem;background:var(--card);border-radius:.875rem}
h1+.text,h1+.steps,.lead+.text{margin-top:1.5rem}h1+.lead{margin-top:.75rem}.text+.steps{margin-top:1rem}.alone h1{font-size:2rem;margin-bottom:.75rem}.alone form,.alone p+p{margin-top:1.5rem}
@media(hover:hover) and (pointer:fine){
.bar a:not([aria-current]):hover,.bar button:hover,.tabs a:not([aria-current]):hover{background:rgb(255 255 255/.16);color:#fff}
.projects>li:hover{background:var(--hover)}.projects>li:hover .name a{text-decoration:underline}
button:not(.main,.danger):hover,.button:hover{background:var(--hover);border-color:var(--text)}
button.main:hover{opacity:.88}button.danger:hover{background:#96190f}}
@media(max-width:64rem){
.projects>li{grid-template-columns:minmax(0,1fr) auto}.track,.nobody{grid-column:1/-1;grid-row:2}
.stop{grid-template-columns:minmax(0,1fr) minmax(0,1fr) 5.5rem}.stop .open{grid-column:1/3;grid-row:2}.stop .end{grid-column:3;grid-row:1/3;display:grid}}
@media(max-width:44rem){
.bar,.band,main,.stale{padding-inline:1rem}h1{font-size:2rem}main{padding-block-start:1.75rem}
.bar{flex-wrap:wrap;gap:0;padding-block:.375rem .5rem}.bar b{margin-right:auto}.bar form{margin:0 -.75rem 0 0}
.bar nav{order:1;width:calc(100% + 1rem);margin-inline:-.5rem}
.bar nav a,.tabs a{padding-inline:.75rem;font-size:.9375rem}.bar nav,.tabs{flex-wrap:wrap}
.bar form button{padding-inline:.75rem;font-size:.9375rem}
.band{padding-block:1.25rem .75rem}.tabs{margin:1rem -.5rem 0}
.signs li,.panel>li,.panel>article{padding-inline:1rem}
.projects>li{grid-template-columns:minmax(0,1fr);padding:1.125rem 1rem;gap:1rem}
.total{display:flex;align-items:baseline;gap:.375rem;text-align:left}.total b{font-size:1rem}
.stations{display:block}.stations li{display:flex;flex-wrap:wrap;align-items:baseline;gap:0 .625rem;min-height:2.75rem;padding:.1875rem 0 0 2.75rem;text-align:left;font-size:1rem}
.stations li:last-child{min-height:1.75rem}.stations small{display:inline;font-size:.875rem}
.stations li::before{left:.625rem;top:.875rem;width:.5rem;height:100%}
.stations li::after{left:0;margin:0}
.stations li.cut{padding-bottom:.6875rem}
.stations li.cut::before{background:linear-gradient(var(--track) calc(100% - 3.325rem),transparent calc(100% - 3.325rem) calc(100% - 1.425rem),var(--track) calc(100% - 1.425rem))}
.stations .mark{left:.0625rem;top:auto;bottom:.6875rem;margin:0}.cause{display:block;flex:0 0 100%;margin-top:1.275rem}
.stop{grid-template-columns:minmax(0,1fr) auto;padding-left:3.75rem!important}.stop::before{left:1.375rem}.stop::after{left:1.625rem}
.stop>*{grid-column:1}.stop .open{grid-column:1;grid-row:auto}.stop .end{grid-column:2;grid-row:1/4}
.pair{grid-template-columns:minmax(0,1fr) auto}.pair>div:first-child{grid-column:1/-1}.pair .end{grid-column:2}
.link{width:3rem}.tree ul{padding-left:1.25rem}
.tree .row{grid-template-columns:minmax(0,1fr);padding-left:2rem}
.tree ul>li::before{left:-.6875rem;width:.875rem}.tree ul>li:not(:last-child)::after{left:-.6875rem}
.log>article{grid-template-columns:minmax(0,1fr)}.log .time{grid-row:2;line-height:1.4}.log .body{display:contents}
.search>*,.search label:nth-child(2){flex:1 1 100%}
th,td{padding-inline:1rem}
.stack table,.stack tbody,.stack tr,.stack td{display:block}.stack tr:first-child{display:none}.stack tr{padding:.875rem 1rem;border-top:1px solid var(--line)}
.stack tr:nth-child(2){border-top:0}.stack td{padding:0;border:0;text-align:left}.stack td::before{content:attr(data-label) ": ";color:var(--soft)}.stack td:first-child::before{content:none}dl{grid-template-columns:minmax(0,1fr);gap:0}dd{margin-bottom:.75rem}
.alone{margin-top:0;padding:1.5rem}}
@media(max-width:20rem){
.bar,.band,main,.stale{padding-inline:.75rem}h1{font-size:1.5rem}h2{font-size:1.25rem}.bullet{display:none}
.bar form{order:2;margin:0 0 0 -.5rem}.bar nav a,.tabs a,.bar form button{padding-inline:.5rem}
.signs li{display:block;padding:1rem}.signs .mark{float:left;margin:0 .625rem .125rem 0}.signs b{font-size:1rem}
.name a{font-size:1.125rem}.stop{grid-template-columns:minmax(0,1fr);padding-left:3.25rem!important}.stop::before{left:.875rem}.stop::after{left:1.125rem}
.stop b{font-size:1rem}.stop .end{grid-column:1;grid-row:auto;justify-self:start;margin-top:.5rem}
.pair{grid-template-columns:minmax(0,1fr)}.pair .end{grid-column:1;justify-self:start}}
::view-transition-old(root),::view-transition-new(root){animation-duration:.14s}
@media(prefers-reduced-motion:reduce){@view-transition{navigation:none}button:active,.button:active{transform:none}}
'''

SCRIPT = (Path(__file__).parent / 'live.js').read_text('utf-8')
COPY = (Path(__file__).parent / 'copy.js').read_text('utf-8')


def _allow(content: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(content.encode()).digest()).decode() + "'"


# connect-src is for the script, which asks the hub for the same page again.
POLICY = (f"default-src 'none'; style-src {_allow(STYLE)}; script-src {_allow(SCRIPT)} {_allow(COPY)}; connect-src 'self'; font-src 'self'; form-action 'self'; "
          "base-uri 'none'; frame-ancestors 'none'")


# The hub serves its own typeface, so that a page needs nothing from other sites.
FONT = (Path(__file__).parent / 'font' / 'hanken-grotesk.woff2').read_bytes()
FONT_PATH = '/dashboard/font.woff2'
LINES = 7

_ICONS = {
    'pause': '<path d="M5 3v8M9 3v8"/>', 'alert': '<path d="M7 2.5v5M7 11v.01"/>', 'clock': '<path d="M7 3v4.5l3 1.5"/>',
    'away': '<path d="M3 3l8 8M11 3l-8 8"/>', 'check': '<path d="M2.5 7.5l3 3 6-7"/>', 'to': '<path d="M1.5 7h11M8.5 3l4 4-4 4"/>'}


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
    end = '' if name in ('input', 'meta', 'link') else f'</{name}>'
    return Markup(f'<{name}{shown}>{join(*children)}{end}')


def link(target: str, /, *text, **attributes) -> Markup:
    return tag('a', *text, href=target, **attributes)


def icon(name: str, size: int = 14) -> Markup:
    return tag('svg', Markup(_ICONS[name]), viewBox='0 0 14 14', width=size, height=size, aria_hidden='true')


def mark(name: str) -> Markup:
    """The square that shows a problem."""
    return tag('span', icon(name), class_='mark')


def hidden(*text) -> Markup:
    """Only for a screen reader."""
    return tag('span', *text, class_='hidden')


def line(number: int) -> str:
    """The class with the colour of a project."""
    return f'line-{number % LINES}'


def bullet(name: str) -> Markup:
    return tag('span', next((c for c in name if c.isalnum()), '#').upper()[:1], class_='bullet', aria_hidden='true')


def table(label: str, titles, rows, *, right=(), class_: str = '') -> Markup:
    """``right`` are the columns with numbers. With ``stack`` as the class, a phone shows one block for each row."""
    side = ['right' if place in right else None for place in range(len(titles))]
    # The roles are there because "display:block" takes them away from a table.
    return tag('div', tag('table', tag('tr', [tag('th', title, scope='col', class_=one) for title, one in zip(titles, side)], role='row'),
                          [tag('tr', [tag('td', cell, class_=one, role='cell', data_label=title)
                                      for title, cell, one in zip(titles, cells, side)], role='row') for cells in rows], role='table'),
               class_=f'wide {class_}'.strip(), tabindex='0', role='region', aria_label=label)


def form(target: str, label: str, fields: dict, *, class_: str | None = None, name: str | None = None) -> Markup:
    return tag('form', [tag('input', type='hidden', name=key, value=value) for key, value in fields.items()],
               tag('button', label, class_=class_, aria_label=name), method='post', action=target)


def moment(at: float) -> str:
    return time.strftime('%d %b %Y, %H:%M UTC', time.gmtime(at))


def left(until: float, now: float) -> str:
    seconds = max(0, int(until - now))
    if seconds < 60:
        return 'less than 1 minute'
    return next(count(seconds // size, name) for size, name in ((3600, 'hour'), (60, 'minute')) if seconds >= size)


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


def page(title: str, *content, top=None, live: bool = False, script: str | None = None) -> bytes:
    """``top`` is what an owner who is signed in sees above the content. A ``live`` page updates itself."""
    script = SCRIPT if live else script
    if top is None:
        top = tag('header', tag('b', 'AOT hub'), class_='bar')
        content = [tag('div', tag('h1', title), *content, class_='alone')]
    return ('<!DOCTYPE html>' + tag('html', tag('head', tag('meta', charset='utf-8'),
                                   tag('meta', name='viewport', content='width=device-width,initial-scale=1'),
                                   [tag('meta', name='theme-color', content=colour, media=f'(prefers-color-scheme:{scheme})')
                                    for scheme, colour in (('light', '#14181f'), ('dark', '#191e26'))],
                                   tag('title', f'{title} – AOT hub'),
                                   tag('link', rel='preload', href=FONT_PATH, as_='font', type='font/woff2', crossorigin='anonymous'),
                                   tag('style', Markup(STYLE))),
                       tag('body', tag('p', class_='stale', role='status', hidden=True) if live else None, top, tag('main', *content),
                           tag('script', Markup(script)) if script else None), lang='en')).encode('utf-8', 'replace')
