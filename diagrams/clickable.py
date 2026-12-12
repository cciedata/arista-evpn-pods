"""The clickable lab page: one self-contained .html (inline SVG, script and style, no external file) per lab option.

Tapping a device opens a side panel (a bottom sheet under 700 px) with its role, AS, Loopback0, VTEP, management
address, every cable (local port to peer port, speed) and the containerlab commands for its container; tapping a cable
highlights it and shows both ends. Everything shown comes from the LabPage built by diagrams.labs.
"""
from __future__ import annotations

import html
import json

from diagrams.labs import LabPage

LABDIR = "<lab dir>"

CSS = """
:root{--bg:#fff;--ink:#1f2933;--muted:#5f6b7a;--rule:#c9ced6;--panel:#f7f8fa;--hi:#d6006e;--btn:#315796}
@media (prefers-color-scheme:dark){:root{--bg:#161a20;--ink:#e6e9ee;--muted:#9aa5b4;--rule:#323a46;--panel:#1d232b;--hi:#e6007e;--btn:#7d9bd6}}
*{box-sizing:border-box}
html,body{margin:0;height:100%}
body{background:var(--bg);color:var(--ink);font:14px/1.45 Inter,Lato,'Liberation Sans',Arial,sans-serif;display:flex;flex-direction:column}
header{padding:10px 16px;border-bottom:1px solid var(--rule);display:flex;flex-wrap:wrap;gap:8px 16px;align-items:center}
header h1{font-size:17px;margin:0}header .sub{color:var(--muted);font-size:12px;flex:1 1 220px}
.tools button,.cmd button,.close,.rowbtn{font:inherit;cursor:pointer}
.tools button{min-width:36px;height:34px;border:1px solid var(--rule);background:var(--panel);color:var(--ink);border-radius:6px}
main{flex:1;display:flex;min-height:0}
#view{flex:1;overflow:auto;touch-action:pan-x pan-y pinch-zoom;background:#fff}
#view svg{display:block}
#view svg .device,#view svg .cable{cursor:pointer}
#view svg .device.sel rect:first-of-type{stroke:var(--hi);stroke-width:4;stroke-opacity:1}
#view svg .cable.sel .vis{stroke:var(--hi);stroke-width:5;filter:drop-shadow(0 0 3px #fff)}
#view svg .cable.rel .vis{stroke:var(--hi);stroke-opacity:.55}
aside{width:380px;border-left:1px solid var(--rule);background:var(--panel);overflow:auto;padding:14px 16px}
aside h2{font-size:16px;margin:0 0 2px;word-break:break-all}
.k{color:var(--muted)}.hint{color:var(--muted)}
.fact{display:flex;gap:8px;padding:2px 0}.fact b{min-width:84px;font-weight:600;color:var(--muted)}.fact span{word-break:break-all}
h3{font-size:12px;text-transform:uppercase;letter-spacing:.04em;color:var(--muted);margin:14px 0 4px}
.rowbtn{display:block;width:100%;text-align:left;border:1px solid var(--rule);background:var(--bg);color:var(--ink);border-radius:6px;padding:6px 8px;margin:4px 0;font-size:13px;word-break:break-all}
.cmd{margin:6px 0}.cmd .lbl{font-size:12px;color:var(--muted)}
.cmd code{display:block;background:var(--bg);border:1px solid var(--rule);border-radius:6px;padding:6px 8px;font:12px/1.4 ui-monospace,Menlo,Consolas,monospace;word-break:break-all;margin:2px 0}
.cmd button{border:1px solid var(--rule);background:var(--bg);color:var(--btn);border-radius:6px;padding:3px 10px}
.close{display:none;position:absolute;right:10px;top:8px;border:1px solid var(--rule);background:var(--bg);color:var(--ink);border-radius:6px;height:32px;min-width:32px}
label.dir{display:block;font-size:12px;color:var(--muted);margin-top:10px}
label.dir input{width:100%;font:13px ui-monospace,Menlo,Consolas,monospace;padding:5px 7px;border:1px solid var(--rule);border-radius:6px;background:var(--bg);color:var(--ink)}
@media (max-width:699px){
 aside{position:fixed;left:0;right:0;bottom:0;width:auto;max-height:55vh;border-left:0;border-top:2px solid var(--rule);border-radius:12px 12px 0 0;box-shadow:0 -4px 16px rgba(0,0,0,.2);transform:translateY(100%);transition:transform .18s;z-index:5}
 aside.open{transform:none}
 .close{display:block}
 header h1{font-size:15px}
}
"""

JS = r"""
(function(){
var D=JSON.parse(document.getElementById('data').textContent);
var view=document.getElementById('view'),svg=view.querySelector('svg'),panel=document.getElementById('panel');
var W=+svg.getAttribute('width'),H=+svg.getAttribute('height'),zoom=1;
function setZoom(z){zoom=Math.max(.1,Math.min(3,z));svg.setAttribute('width',W*zoom);svg.setAttribute('height',H*zoom);}
function fit(){setZoom(Math.min(1,(view.clientWidth-8)/W));}
document.getElementById('zin').onclick=function(){setZoom(zoom*1.25)};
document.getElementById('zout').onclick=function(){setZoom(zoom/1.25)};
document.getElementById('zfit').onclick=fit;
fit();
var labdir='';
function el(t,c,x){var e=document.createElement(t);if(c)e.className=c;if(x!==undefined)e.textContent=x;return e;}
function fact(k,v){var d=el('div','fact');d.appendChild(el('b','',k));d.appendChild(el('span','',v&&v.length?v:'not in Infrahub'));return d;}
function speed(g){return g?g+'G':'speed not in Infrahub';}
function clear(){[].forEach.call(svg.querySelectorAll('.sel,.rel'),function(e){e.classList.remove('sel');e.classList.remove('rel');});}
function cableEl(id){return svg.querySelector('.cable[data-cable="'+id.replace(/"/g,'\\"')+'"]');}
function devEl(n){return svg.querySelector('.device[data-name="'+n+'"]');}
function openPanel(){panel.classList.add('open');}
function closePanel(){panel.classList.remove('open');clear();showHint();}
function showHint(){panel.textContent='';panel.appendChild(el('p','hint','Tap a device to see its facts and commands, or a cable to see both ends.'));addDir();}
function addDir(){var l=el('label','dir','Lab directory (fills the commands)');var i=document.createElement('input');i.value=labdir;i.placeholder='<lab dir>';i.oninput=function(){labdir=i.value;};l.appendChild(i);panel.appendChild(l);}
function sub(t,dir){return t.split('<lab dir>').join(dir||'<lab dir>');}
function cmd(label,text){var d=el('div','cmd');d.appendChild(el('div','lbl',label));var c=el('code','',sub(text,labdir));d.appendChild(c);
 var b=el('button','','Copy');b.onclick=function(){var t=sub(text,labdir);if(navigator.clipboard)navigator.clipboard.writeText(t);else{var r=document.createRange();r.selectNode(c);getSelection().removeAllRanges();getSelection().addRange(r);try{document.execCommand('copy')}catch(e){}}b.textContent='Copied';setTimeout(function(){b.textContent='Copy'},1200);};
 d.appendChild(b);return d;}
function selectDevice(n){
 var d=D.devices[n];if(!d)return;clear();var e=devEl(n);if(e)e.classList.add('sel');
 d.cables.forEach(function(c){var ce=cableEl(c.id);if(ce)ce.classList.add('rel');});
 panel.textContent='';panel.appendChild(el('button','close','×')).onclick=closePanel;
 panel.appendChild(el('h2','',d.name));panel.appendChild(el('div','k',d.role+' · '+d.site+(d.pod?' · '+d.pod:'')));
 var f=el('div');f.style.marginTop='8px';
 if(d.kind!=='host'){f.appendChild(fact('AS',d.asn?String(d.asn):''));f.appendChild(fact('Loopback0',d.lo0.join(', ')));f.appendChild(fact('VTEP',d.vtep.join(', ')));}
 f.appendChild(fact('Mgmt',d.mgmt.join(', ')));f.appendChild(fact('Container',d.container));panel.appendChild(f);
 panel.appendChild(el('h3','','Cables ('+d.cables.length+')'));

 d.cables.forEach(function(c){var b=el('button','rowbtn',c.local+' → '+c.peer+' '+c.peer_port+' · '+speed(c.gbps));b.onclick=function(){selectCable(c.id)};panel.appendChild(b);});
 panel.appendChild(el('h3','','Commands'));
 d.cmds.forEach(function(c){panel.appendChild(cmd(c.label,c.text));});
 addDir();openPanel();
}
function selectCable(id){
 var c=D.cables[id];if(!c)return;clear();var e=cableEl(id);if(e)e.classList.add('sel');
 [c.a,c.b].forEach(function(n){var d=devEl(n);if(d)d.classList.add('sel');});
 panel.textContent='';panel.appendChild(el('button','close','×')).onclick=closePanel;
 panel.appendChild(el('h2','','Cable'));panel.appendChild(el('div','k',c.role+' · '+speed(c.gbps)));
 [[c.a,c.a_port],[c.b,c.b_port]].forEach(function(p,i){panel.appendChild(el('h3','',i?'End B':'End A'));
  var b=el('button','rowbtn',p[0]+' · '+p[1]);b.onclick=function(){selectDevice(p[0])};panel.appendChild(b);});
 addDir();openPanel();
}
svg.addEventListener('click',function(ev){
 var t=ev.target.closest?ev.target.closest('.device,.cable'):null;
 if(!t){return;}
 if(t.classList.contains('device'))selectDevice(t.getAttribute('data-name'));
 else selectCable(t.getAttribute('data-cable'));
});
showHint();
})();
"""


def commands(lab_name: str, container: str, kind: str, dev: str) -> list[dict]:
    shell = {"switch": "Cli", "isp": "vtysh", "host": "sh"}[kind]
    topo = f"{LABDIR}/{lab_name}.clab.yml"
    return [{"label": "Open the CLI" if kind != "host" else "Open a shell",
             "text": f"docker exec -it {container} {shell}"},
            {"label": "Stop this device", "text": f"containerlab stop -t {topo} --node {dev}"},
            {"label": "Start this device", "text": f"containerlab start -t {topo} --node {dev}"}]


def data(page: LabPage) -> dict:
    lab = page.lab
    devs = {}
    for n, d in page.devices.items():
        c = f"{lab.prefix}{n}"
        devs[n] = {**d, "container": c, "cmds": commands(lab.lab_name, c, d["kind"], n)}
    cabs = {cid: {"a": a, "a_port": ai, "b": b, "b_port": bi, "gbps": g, "role": r.replace("_", " ")}
            for cid, a, ai, b, bi, g, r in page.cables}
    return {"lab": lab.lab_name, "devices": devs, "cables": cabs}


def render(page: LabPage) -> str:
    lab = page.lab
    payload = json.dumps(data(page), sort_keys=True).replace("</", "<\\/")
    n_sw, n_h, n_c = len(page.switches), len(page.hosts), len(page.cables)
    pl = lambda n, w: f"{n} {w}" + ("" if n == 1 else "es" if w == "switch" else "s")  # noqa: E731
    sub = (pl(n_sw, "switch") + (", " + pl(len(page.isp), "ISP router") if page.isp else "") + ", "
           + pl(n_h, "test host") + ", " + pl(n_c, "cable") + ". Tap a device or a cable.")
    title = f"Lab · {lab.title}"
    return (f'<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{html.escape(title)}</title><style>{CSS}</style></head><body>\n'
            f'<header><h1>{html.escape(title)}</h1><div class="sub">{html.escape(sub)}</div>'
            f'<div class="tools"><button id="zout" aria-label="Zoom out">−</button>'
            f'<button id="zfit">Fit</button><button id="zin" aria-label="Zoom in">+</button></div></header>\n'
            f'<main><div id="view">\n{page.svg}</div><aside id="panel"></aside></main>\n'
            f'<script type="application/json" id="data">{payload}</script>\n<script>{JS}</script>\n</body></html>\n')
