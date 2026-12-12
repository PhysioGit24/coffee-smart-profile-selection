"""Local web UI for the profile advisor.

Serves a single self-contained page (no external assets, works offline) backed
by the same engine.recommend() the CLI uses. Bound to localhost by default.

Safety: the browser flow mirrors the CLI. Getting a recommendation never touches
the machine (dry run). Pushing requires an explicit button, shows the exact
profile that would be sent plus a bounds check, and only sends after a second
explicit confirm — the same "print the diff, ask, then push" contract.

There is no login, so every POST is checked for where it came from: see `refusal`.

The page has a coffee library (reuse a previously-searched bean by name). It is
English only, but names render with dir="auto" so Hebrew displays correctly.
"""

import ipaddress
import json
import logging
import os
import pathlib
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from advisor import (calibrate, capture, coffee_input, diagnose, engine, machine, power,
                     prefs, preview, shots, store, sync, vision)

# Reject decoded request bodies larger than this (base64 image uploads).
_MAX_BODY_BYTES = 12 * 1024 * 1024

log = logging.getLogger(__name__)

_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="dark">
<title>Gaggiuino</title>
<style>
  :root {
    --bg:#0e0d0c; --panel:#171514; --line:#2a2624; --ink:#f0ebe4; --muted:#8b8178;
    --accent:#e08b3e; --accent-dim:#7a4d22; --good:#4fb477; --warn:#d9a441; --bad:#e0604f;
    --r:12px;
  }
  * { box-sizing:border-box; -webkit-tap-highlight-color:transparent; }
  html, body { background:var(--bg); }
  body { margin:0; color:var(--ink); font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; }
  .wrap { max-width:640px; margin:0 auto; padding:14px 16px 72px; }
  .num { font-variant-numeric:tabular-nums; }
  button, input, select { font:inherit; color:inherit; }
  button { cursor:pointer; border:0; background:transparent; border-radius:10px; }
  input, select { width:100%; padding:10px 12px; border:1px solid var(--line); border-radius:10px;
    background:#0b0a09; color:var(--ink); font-size:15px; }
  input:focus, select:focus { outline:none; border-color:var(--accent-dim); }
  input::placeholder { color:#5d554e; }
  a { color:var(--accent); }

  /* top bar */
  .top { display:flex; align-items:center; justify-content:space-between; gap:10px; padding:4px 0 14px; }
  .brand { font-size:15px; font-weight:700; letter-spacing:.02em; }
  .brand span { color:var(--muted); font-weight:500; }
  .topbtn { color:var(--muted); padding:7px 11px; border:1px solid var(--line); font-size:13px; font-weight:600; }
  .topbtn:hover { color:var(--ink); border-color:var(--accent-dim); }

  /* machine status strip */
  .status { display:flex; align-items:center; gap:10px; flex-wrap:wrap; padding:2px 0 14px; }
  .dot { width:8px; height:8px; border-radius:50%; background:var(--muted); flex:none; }
  .dot.on { background:var(--good); } .dot.hot { background:var(--accent); } .dot.off { background:#453f3a; }
  .status .lbl { color:var(--muted); font-size:13px; }
  .status .temp { font-size:15px; font-weight:700; }
  .pill { margin-inline-start:auto; padding:7px 14px; border:1px solid var(--accent-dim);
    color:var(--accent); font-size:13px; font-weight:700; }
  .pill:disabled { opacity:.45; cursor:default; }

  /* active coffee line */
  .bean { display:flex; align-items:baseline; gap:8px; flex-wrap:wrap; padding:0 0 18px;
    color:var(--muted); font-size:13px; }
  .bean b { color:var(--ink); font-weight:600; font-size:14px; }
  .bean button { color:var(--accent); font-size:13px; padding:2px 4px; }

  /* the hero readout */
  .hero { display:grid; grid-template-columns:repeat(3,1fr); gap:6px; padding:22px 0 8px;
    border-top:1px solid var(--line); border-bottom:1px solid var(--line); }
  .hero .cell { text-align:center; }
  .hero .v { font-size:34px; font-weight:700; letter-spacing:-.02em; line-height:1.1; }
  .hero .u { color:var(--muted); font-size:11px; text-transform:uppercase; letter-spacing:.09em; margin-top:3px; }
  .hero.live .v { color:var(--accent); }
  .heroNote { text-align:center; color:var(--muted); font-size:12px; padding:8px 0 0; }

  /* sections */
  h2.sec { font-size:11px; text-transform:uppercase; letter-spacing:.1em; color:var(--muted);
    font-weight:700; margin:26px 0 10px; }
  .panel { background:var(--panel); border:1px solid var(--line); border-radius:var(--r); padding:14px; }

  /* push overrides */
  .ovr { display:flex; gap:8px; margin:10px 0 4px; }
  .ovrf { flex:1; }
  .ovrf label { display:block; color:var(--muted); font-size:11px; text-transform:uppercase;
    letter-spacing:.07em; margin-bottom:4px; }
  .ovrf input { width:100%; }
  .ovrf .was { display:block; color:var(--muted); font-size:11px; margin-top:3px; min-height:14px; }
  .ovrf input.changed { border-color:var(--accent); color:var(--accent); }
  .ovrRemember { display:block; color:var(--muted); font-size:12px; margin:6px 0 10px; }
  .ovrRemember input { width:auto; margin-inline-end:6px; }

  /* profile comparison */
  .simcard { background:var(--panel); border:1px solid var(--line); border-radius:var(--r);
    padding:12px 13px; margin-bottom:10px; }
  .simcard.out { opacity:.55; }
  .simcard .hd { display:flex; justify-content:space-between; align-items:baseline; gap:10px; }
  .simcard .nm { font-size:14px; font-weight:600; }
  .simcard .sc { font-variant-numeric:tabular-nums; font-size:16px; font-weight:700; color:var(--accent); }
  .simcard .src { color:var(--muted); font-size:11px; text-transform:uppercase; letter-spacing:.07em; }
  .simcard .desc { color:var(--muted); font-size:12px; line-height:1.5; margin-top:7px; }
  .simcard ul { margin:6px 0 0; padding-inline-start:16px; }
  .simcard li { font-size:12px; line-height:1.5; }
  .simcard li.good { color:var(--good); }
  .simcard li.bad { color:var(--muted); }
  .simcard .exits { color:var(--muted); font-size:11px; margin-top:5px; line-height:1.45; }
  .simcard .real { border-top:1px solid var(--line); margin-top:9px; padding-top:8px;
    font-size:12px; color:var(--ink); }
  .simcard .real b { color:var(--accent); }
  .simcard .twin { color:var(--muted); font-size:11px; margin-top:3px; }
  .simcard .tasteline { font-size:13px; line-height:1.55; margin:8px 0 2px; }
  .simcard li.tst { color:var(--ink); }
  .simcard li.tst .bc { color:var(--muted); font-size:11px; }
  .simcard.isref { border-color:var(--accent); }
  .simcard .ref { color:var(--accent); font-size:12px; margin-top:7px; }

  /* machine profiles */
  .fam { border-top:1px solid var(--line); padding:9px 0; }
  .fam:first-child { border-top:0; }
  .fam .base { font-size:13px; font-weight:600; }
  .fam .ver { display:flex; justify-content:space-between; gap:10px;
    font-size:12px; color:var(--muted); margin-top:4px; }
  .fam .ver .nm { color:var(--ink); }
  .fam .sel { color:var(--accent); font-size:11px; }
  .fam .vdiff { color:var(--muted); font-size:11px; margin:2px 0 0 10px; line-height:1.45; }
  .fam .dupe { color:var(--bad); font-size:11px; margin-top:3px; }

  /* calibration */
  .coef { border-top:1px solid var(--line); padding:8px 0; }
  .coef:first-child { border-top:0; }
  .coef .k { display:flex; justify-content:space-between; gap:10px; font-size:13px; }
  .coef .k b { font-weight:600; }
  .coef .k .n { font-variant-numeric:tabular-nums; }
  .coef .why { color:var(--muted); font-size:11px; margin-top:3px; line-height:1.45; }
  .coef.moved .k .n { color:var(--accent); }
  .coefgrp { color:var(--muted); font-size:11px; text-transform:uppercase;
    letter-spacing:.09em; margin:12px 0 4px; }

  /* rating */
  .stars { display:flex; gap:7px; }
  .star { width:38px; height:38px; border:1px solid var(--line); color:var(--muted);
    font-size:14px; font-weight:700; }
  .star.on { border-color:var(--accent); color:var(--accent); background:rgba(224,139,62,.1); }
  .actrow { display:flex; gap:8px; margin-top:12px; flex-wrap:wrap; }
  .rrow { display:flex; gap:8px; margin-top:10px; flex-wrap:wrap; }
  .rrow input.notes { flex:1; min-width:150px; }
  .rrow input.grind { max-width:92px; }
  .rrow input.yield { max-width:86px; }
  .profrow { display:flex; gap:8px; align-items:center; margin-top:10px; }
  .profrow select { flex:1; min-width:0; }
  .profrow .lbl { color:var(--muted); font-size:12px; white-space:nowrap; }
  .btn { padding:10px 16px; border:1px solid var(--line); color:var(--ink); font-size:14px; font-weight:600; }
  .btn:hover { border-color:var(--accent-dim); }
  .btn.primary { background:var(--accent); color:#17120c; border-color:var(--accent); }
  .btn.primary:disabled { opacity:.45; cursor:default; }

  /* verdict */
  .verdict { margin-top:12px; border-inline-start:2px solid var(--accent); padding:2px 0 2px 12px; }
  .verdict h3 { margin:0 0 6px; font-size:16px; font-weight:700; }
  .verdict li { color:var(--muted); font-size:13.5px; margin:3px 0; list-style:none; }
  .verdict ul { margin:0; padding:0; }
  .verdict .then { color:var(--muted); font-size:13px; margin-top:8px; font-style:italic; }
  .conf { color:var(--muted); font-size:11px; text-transform:uppercase; letter-spacing:.08em; }

  /* shot rows */
  .row1 { display:flex; align-items:center; gap:10px; width:100%; padding:11px 2px;
    border-bottom:1px solid var(--line); text-align:start; }
  .row1:hover { background:rgba(255,255,255,.02); }
  .row1 .t { color:var(--muted); font-size:12.5px; width:44px; flex:none; }
  .row1 .n { font-size:13.5px; font-weight:600; width:104px; flex:none; }
  .row1 .st { color:var(--accent); font-size:12px; letter-spacing:.06em; width:56px; flex:none; }
  .row1 .vd { color:var(--muted); font-size:12.5px; flex:1; overflow:hidden;
    text-overflow:ellipsis; white-space:nowrap; }
  .row1 .ch { color:var(--muted); flex:none; transition:transform .15s; }
  .row1[aria-expanded="true"] .ch { transform:rotate(90deg); }
  .detail { padding:12px 2px 18px; border-bottom:1px solid var(--line); }
  .flags { color:var(--warn); font-size:12.5px; margin-bottom:8px; }

  .chart svg { width:100%; height:auto; display:block; margin-top:10px; }
  /* Uniform scaling now: the chart used to be stretched to a fixed height, which
     would stretch the axis labels with it. A slightly shorter chart with legible
     numbers beats a taller one with squashed ones. */
  .chart .ax { fill:var(--muted); font-size:9px; font-variant-numeric:tabular-nums; }
  .legend { display:flex; gap:14px; font-size:11px; color:var(--muted); margin-top:4px; flex-wrap:wrap; }
  .legend i { display:inline-block; width:10px; height:2px; vertical-align:middle; margin-inline-end:5px; }
  .legend b { font-weight:600; font-variant-numeric:tabular-nums; color:var(--ink); }

  .muted { color:var(--muted); font-size:13px; }
  .err { color:var(--bad); }
  .banner { border:1px solid var(--line); border-radius:10px; padding:10px 12px; font-size:13px; margin-top:10px; }
  .banner.bad { border-color:var(--bad); color:var(--bad); }
  .banner.warn { border-color:var(--warn); color:var(--warn); }

  .bigbtn { display:block; width:100%; margin-top:30px; padding:15px; border:1px dashed var(--line);
    color:var(--muted); font-size:14px; font-weight:600; }
  .bigbtn:hover { color:var(--accent); border-color:var(--accent-dim); }

  /* coffee form */
  .grid2 { display:grid; grid-template-columns:1fr 1fr; gap:12px; }
  .f { margin-bottom:12px; }
  .f label { display:block; font-size:12px; font-weight:600; color:var(--muted); margin-bottom:5px; }
  .tabs { display:flex; gap:6px; margin:0 0 14px; border-bottom:1px solid var(--line); }
  .tab { background:none; border:0; border-bottom:2px solid transparent; color:var(--muted);
         font:inherit; font-size:13px; font-weight:600; padding:7px 10px; cursor:pointer; }
  .tab.on { color:var(--fg); border-bottom-color:var(--accent); }
  .ph { display:grid; grid-template-columns:82px 1fr; gap:4px 10px; padding:9px 0;
        border-bottom:1px solid var(--line); font-size:13px; }
  .ph b { font-weight:600; }
  .ph .phwhy { grid-column:2; color:var(--muted); font-size:12px; line-height:1.5; }
  .warnbox { border:1px solid var(--line); border-left:3px solid var(--warn, #c9922e);
             padding:9px 11px; margin:14px 0 0; font-size:12.5px; color:var(--muted);
             line-height:1.55; border-radius:0 5px 5px 0; }
  .f.chk { display:flex; align-items:flex-end; }
  .f.chk label { display:flex; align-items:center; gap:7px; margin:0 0 9px; cursor:pointer; }
  .f.chk input { width:auto; margin:0; }
  @keyframes flash { from { border-color:var(--accent); } to { border-color:var(--line); } }
  .filled { animation:flash 1.2s ease-out; }
  .chips { display:flex; gap:7px; flex-wrap:wrap; margin:12px 0; }
  .chip { background:#0b0a09; border:1px solid var(--line); border-radius:999px; padding:5px 12px; font-size:13px; }
  .alt { border-top:1px solid var(--line); padding-top:11px; margin-top:11px; }
  .alt b { display:block; font-size:14px; }
  .alt .why { color:var(--muted); font-size:13px; }

  /* machine: genuinely full screen */
  #machine { position:fixed; inset:0; background:var(--bg); z-index:60; display:none; }
  #machine.on { display:block; }
  #machine iframe { width:100%; height:100%; border:0; display:block; }
  #machineBack { position:fixed; top:calc(env(safe-area-inset-top) + 10px); inset-inline-start:10px;
    z-index:61; background:rgba(14,13,12,.92); border:1px solid var(--line); color:var(--ink);
    padding:8px 14px; font-size:13px; font-weight:600; backdrop-filter:blur(6px); }
  #machineOff { padding:24px; }

  /* sheets */
  .sheet { position:fixed; inset:0; background:rgba(0,0,0,.6); z-index:70; display:none;
    align-items:flex-end; justify-content:center; }
  .sheet.on { display:flex; }
  .sheet > div { background:var(--panel); border:1px solid var(--line); border-radius:16px 16px 0 0;
    padding:20px; width:100%; max-width:640px; max-height:88vh; overflow:auto; }
  @media (min-width:700px) { .sheet { align-items:center; } .sheet > div { border-radius:16px; } }
  .sheet h3 { margin:0 0 4px; font-size:17px; }
  pre { background:#0b0a09; border:1px solid var(--line); border-radius:10px; padding:11px;
    overflow:auto; font-size:11.5px; max-height:230px; margin:10px 0; }
</style>
</head>
<body>

<!-- ─────────── SHOT (home) ─────────── -->
<div class="wrap" id="v-shot">
  <div class="top">
    <div class="brand">gaggiuino <span>advisor</span></div>
    <div style="display:flex; gap:8px">
      <button class="topbtn" id="settingsBtn" title="Settings">⚙</button>
      <button class="topbtn" id="machineBtn">machine</button>
    </div>
  </div>

  <div class="status">
    <span class="dot off" id="dot"></span>
    <span class="temp num" id="temp">—</span>
    <span class="lbl" id="statusLbl">connecting…</span>
    <button class="pill" id="powerBtn" style="display:none"></button>
  </div>
  <div id="warnBox"></div>

  <div class="bean">
    <b id="beanName">No coffee selected</b>
    <span id="beanProfile"></span>
    <button id="changeBean">change</button>
  </div>

  <div class="hero" id="hero">
    <div class="cell"><div class="v num" id="h1">—</div><div class="u" id="u1">seconds</div></div>
    <div class="cell"><div class="v num" id="h2">—</div><div class="u">bar</div></div>
    <div class="cell"><div class="v num" id="h3">—</div><div class="u">grams</div></div>
  </div>
  <div class="heroNote" id="heroNote"></div>

  <div id="lastShot"></div>

  <h2 class="sec">Earlier</h2>
  <div id="shotList"><div class="muted">No shots recorded yet.</div></div>

  <button class="bigbtn" id="toCoffee">Switching coffee? Get a profile →</button>
  <button class="bigbtn" id="toSim" style="margin-top:8px">Compare every profile for a bean →</button>
</div>

<!-- ─────────── COFFEE (recommender) ─────────── -->
<div class="wrap" id="v-sim" style="display:none">
  <div class="top">
    <button class="topbtn" id="backFromSim">← back</button>
    <div class="brand">compare profiles</div>
    <span></span>
  </div>
  <div class="f"><label>Which bean?</label>
    <select id="simSel"><option value="">— pick a saved coffee —</option></select>
  </div>
  <div class="f" id="simRefWrap" style="display:none"><label>Compared against</label>
    <select id="simRef"></select>
  </div>
  <div class="muted" style="font-size:11px; line-height:1.5; margin:8px 0 14px">
    Every profile is described as a <b>difference from the one above</b> — same bean, same
    grind, same dose. These are directions, not promises: your grind moves the cup further
    than any of them. The curves are what each profile <b>commands</b>; phase lengths are
    ceilings and most end early on the conditions marked under them.
  </div>
  <div id="simList"></div>
</div>

<div class="wrap" id="v-coffee" style="display:none">
  <div class="top">
    <button class="topbtn" id="backFromCoffee">← back</button>
    <div class="brand">new coffee</div>
    <button class="topbtn" id="scanBtn">📷 scan</button>
  </div>
  <input id="scanFile" type="file" accept="image/*" capture="environment" hidden>
  <div class="muted" id="scanStatus" style="margin-bottom:12px"></div>

  <div class="f">
    <label>Reuse a saved coffee</label>
    <select id="savedSel"><option value="">— none —</option></select>
  </div>

  <form id="form">
    <div class="f">
      <label>Roast level *</label>
      <select id="roastLevel" required>
        <option value="">Choose…</option>
        <option value="light">light</option>
        <option value="medium-light">medium-light</option>
        <option value="medium">medium</option>
        <option value="medium-dark">medium-dark</option>
        <option value="dark">dark</option>
      </select>
    </div>
    <div class="grid2">
      <div class="f"><label>Process</label>
        <select id="process"><option value="">—</option><option>washed</option><option>natural</option>
        <option>honey</option><option>anaerobic</option><option>other</option></select></div>
      <div class="f"><label>Roast date (DD-MM)</label><input id="roastDate" dir="auto" placeholder="13-08" autocomplete="off"></div>
      <div class="f"><label>Name</label><input id="name" dir="auto" autocomplete="off"></div>
      <div class="f"><label>Roaster</label><input id="roaster" dir="auto" autocomplete="off"></div>
      <div class="f"><label>Origin</label><input id="area" dir="auto" placeholder="Yirgacheffe, Ethiopia" autocomplete="off"></div>
      <div class="f"><label>Variety</label><input id="variety" dir="auto" placeholder="Geisha" autocomplete="off"></div>
      <div class="f"><label>Altitude (m)</label><input id="altitude" dir="auto" placeholder="1800 or 1500-1800" autocomplete="off"></div>
      <div class="f"><label>Tasting notes</label><input id="notes" dir="auto" placeholder="floral, honey, lemon" autocomplete="off"></div>
      <div class="f"><label>Robusta %</label><input id="robusta" dir="auto" placeholder="0" autocomplete="off"></div>
      <div class="f chk"><label><input type="checkbox" id="isBlend"> It's a blend</label></div>
    </div>
    <div class="err" id="formErr" style="margin-bottom:10px"></div>
    <button class="btn primary" type="submit" style="width:100%">Recommend a profile</button>
  </form>

  <div id="result"></div>

  <h2 class="sec">Saved coffees</h2>
  <div id="managePanel"></div>

  <h2 class="sec">On the machine</h2>
  <div id="machinePanel" class="muted">—</div>
</div>

<!-- ─────────── MACHINE (full screen) ─────────── -->
<div id="machine">
  <button id="machineBack">← back</button>
  <iframe id="machineFrame" title="Gaggiuino"></iframe>
  <div id="machineOff" style="display:none"></div>
</div>

<!-- ─────────── sheets ─────────── -->
<div class="sheet" id="settingsSheet"><div>
  <h3>Settings</h3>
  <div class="muted" style="margin-bottom:14px">Set once; everything else lives on the main screen.</div>
  <div class="f"><label>Machine address</label>
    <div style="display:flex; gap:8px">
      <input id="machineHost" dir="ltr" placeholder="gaggiuino.local">
      <button class="btn" id="machineHostBtn">Save</button>
    </div>
    <div class="muted" style="margin-top:6px" id="hostHint"></div>
  </div>
  <div class="f"><label>Smart plug</label><div class="muted" id="plugInfo">—</div></div>
  <div class="f"><label>Your standing preferences</label>
    <div class="muted" style="font-size:11px; line-height:1.5; margin-bottom:8px">
      Applied to every recommendation, before the 88–96°C limit. A number pinned to a
      specific bean beats these.
    </div>
    <div class="ovr">
      <div class="ovrf"><label>Temperature °C</label>
        <input id="prefTemp" type="number" step="0.5" inputmode="decimal"></div>
      <div class="ovrf"><label>Ratio</label>
        <input id="prefRatio" type="number" step="0.05" inputmode="decimal"></div>
    </div>
    <div id="prefSummary" class="muted" style="font-size:11px; margin-top:6px"></div>
    <div style="display:flex; gap:8px; margin-top:8px">
      <button class="btn" id="prefSave">Save</button>
      <button class="btn" id="prefReset">Clear</button>
    </div>
  </div>
  <div class="f"><label>What your shots have taught it</label>
    <div id="calibBody" class="muted">—</div>
    <div style="display:flex; gap:8px; margin-top:10px">
      <button class="btn" id="calibToggle">—</button>
      <button class="btn" id="calibRefresh">Recompute</button>
    </div>
  </div>
  <button class="btn" id="settingsClose" style="width:100%; margin-top:8px">Close</button>
</div></div>

<div class="sheet" id="beanSheet"><div>
  <h3>Which coffee are you brewing?</h3>
  <div class="muted" style="margin-bottom:14px">Shots get filed against this.</div>
  <select id="activeSel"><option value="">— none —</option></select>
  <div style="display:flex; gap:8px; margin-top:14px">
    <button class="btn primary" id="activeSetBtn" style="flex:1">Set</button>
    <button class="btn" id="beanClose">Cancel</button>
  </div>
</div></div>

<div class="sheet" id="pushSheet"><div>
  <h3>Push to the machine?</h3>
  <div class="ovr">
    <div class="ovrf"><label>Temperature °C</label>
      <input id="ovrTemp" type="number" step="0.5" inputmode="decimal">
      <span class="was" id="wasTemp"></span></div>
    <div class="ovrf"><label>Dose g</label>
      <input id="ovrDose" type="number" step="0.1" inputmode="decimal">
      <span class="was" id="wasDose"></span></div>
    <div class="ovrf"><label>Yield g</label>
      <input id="ovrYield" type="number" step="0.5" inputmode="decimal">
      <span class="was" id="wasYield"></span></div>
  </div>
  <div class="err" id="ovrErr"></div>
  <label class="ovrRemember"><input type="checkbox" id="ovrRemember">
    Remember these for this bean</label>
  <p id="modalWillDo" class="muted"></p>
  <p id="modalBounds"></p>
  <pre id="modalProfile" dir="ltr"></pre>
  <div style="display:flex; gap:8px">
    <button class="btn primary" id="modalConfirm">Confirm push</button>
    <button class="btn" id="modalCancel">Cancel</button>
  </div>
  <div id="modalResult"></div>
</div></div>

<script>
const $ = id => document.getElementById(id);
const esc = s => String(s).replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
let savedCoffees = [], lastRec = null, lastSavedId = null,
    lastCoffeeName = "", lastCoffeeRoaster = "", pending = null,
    machineHost = null, frameLoaded = false, expanded = null, latestShot = null;

// ── views ───────────────────────────────────────────────────────────────
function showView(v) {
  $("v-shot").style.display   = (v === "shot")   ? "" : "none";
  $("v-coffee").style.display = (v === "coffee") ? "" : "none";
  $("v-sim").style.display    = (v === "sim")    ? "" : "none";
  $("machine").classList.toggle("on", v === "machine");
  if (v === "machine") loadFrame();
  try { localStorage.setItem("gpa-view", v); } catch (e) {}
}
function loadFrame() {
  if (frameLoaded || !machineHost) return;   // ~470KB bundle: only when asked for
  frameLoaded = true;
  $("machineFrame").src = `http://${machineHost}/`;
}
$("machineBtn").onclick    = () => showView("machine");
$("machineBack").onclick   = () => showView("shot");
$("toCoffee").onclick      = () => { showView("coffee"); window.scrollTo(0,0); };
$("backFromCoffee").onclick= () => { showView("shot"); window.scrollTo(0,0); };
$("toSim").onclick         = () => { showView("sim"); window.scrollTo(0,0); fillSimPicker(); };
$("backFromSim").onclick   = () => { showView("shot"); window.scrollTo(0,0); };

const sheet = (id, on) => $(id).classList.toggle("on", on);
$("settingsBtn").onclick   = () => { sheet("settingsSheet", true); loadPrefs(); loadCalibration(); };
$("settingsClose").onclick = () => sheet("settingsSheet", false);
$("changeBean").onclick    = () => sheet("beanSheet", true);
$("beanClose").onclick     = () => sheet("beanSheet", false);
$("modalCancel").onclick   = () => sheet("pushSheet", false);
document.querySelectorAll(".sheet").forEach(s =>
  s.addEventListener("click", e => { if (e.target === s) s.classList.remove("on"); }));

// ── compare every profile against one bean ──────────────────────────────
// The curves are what each profile *commands*. Nothing here predicts the shot —
// the puck decides that — so the only measured numbers on a card come from the
// shot log, and they are labelled as such.
function fillSimPicker() {
  const sel = $("simSel"), had = sel.value;
  sel.innerHTML = `<option value="">— pick a saved coffee —</option>` +
    savedCoffees.map(c => `<option value="${esc(c.id || c.file)}">${esc(coffeeLabel(c))}</option>`).join("");
  if (had) sel.value = had;
}

function simCard(c) {
  const out = c.excluded;
  const chart = (!out && c.curve && c.curve.t.length > 1)
    ? shotChart(c.curve, {compact: true, commanded: true}) : "";
  const exits = (c.curve && c.curve.exits.length)
    ? `<div class="exits">${c.curve.exits.map(e =>
        esc(`${e.atSeconds}s: ${e.text}`)).join("<br>")}` +
      (c.curve.openEnded ? "<br>the last phase runs until the shot's stop condition" : "") + `</div>`
    : "";
  const good = (c.strengths || []).map(x => `<li class="good">${esc(x)}</li>`).join("");
  const bad  = (c.weaknesses || []).map(x => `<li class="bad">${esc(x)}</li>`).join("");
  const h = c.history;
  const real = h ? `<div class="real">You've pulled this ${h.shots} time${h.shots > 1 ? "s" : ""} on this bean —
      last one <b>${h.durationSeconds != null ? h.durationSeconds.toFixed(0) + "s" : "—"}</b>
      ${h.yieldGrams ? "for <b>" + h.yieldGrams.toFixed(0) + "g</b>" : ""}
      ${h.bestRating ? "· best rating " + h.bestRating + "/5" : ""}</div>` : "";
  const twin = c.sameShotAs ? `<div class="twin">Same shot as ${esc(c.sameShotAs)} — different settings baked in.</div>`
             : (c.alsoKnownAs || []).length ? `<div class="twin">Also on the machine as ${esc(c.alsoKnownAs.join(", "))}.</div>` : "";

  const t = c.taste || {};
  const isRef = t.isReference;
  const tasteBlock = isRef
    ? `<div class="ref">Everything below is described against this one.</div>`
    : t.summary
      ? `<div class="tasteline">${esc(t.summary)}</div>` +
        `<ul>${(t.differences || []).map(d =>
            `<li class="tst">${esc(d.text)}<span class="bc"> — ${esc(d.because)}</span></li>`).join("")}` +
        (t.forgiveness ? `<li class="tst">${esc(t.forgiveness)}</li>` : "") + `</ul>`
      : "";

  return `<div class="simcard${out ? " out" : ""}${isRef ? " isref" : ""}">
    <div class="hd">
      <span class="nm" dir="auto">${esc(c.name)}</span>
      <span class="sc">${out ? "—" : Math.round(c.score)}</span>
    </div>
    <div class="src">${esc((c.sources || []).join(" · "))}</div>
    ${out ? `<div class="desc">Not an option here: ${esc(c.exclusionReason || "")}</div>`
          : `${tasteBlock}${chart}${exits}<div class="desc">${esc(c.summary)}</div>
             <ul>${good}${bad}</ul>${twin}${real}`}
  </div>`;
}

async function loadSimulation(coffeeId, reference) {
  const box = $("simList");
  if (!coffeeId) {
    box.innerHTML = `<div class="muted">Pick a bean to compare against.</div>`;
    $("simRefWrap").style.display = "none";
    return;
  }
  box.innerHTML = `<div class="muted">Grading the library…</div>`;
  try {
    const res = await fetch("/api/simulate", {method:"POST",
      headers:{"Content-Type":"application/json"},
      body: JSON.stringify({coffeeId, reference: reference || ""})});
    const d = await res.json();
    if (!res.ok) { box.innerHTML = `<div class="err">${esc(d.error || "Couldn't compare.")}</div>`; return; }

    // Any profile can be the yardstick — usually the one you're actually brewing.
    const opts = d.cards.filter(c => !c.excluded);
    $("simRef").innerHTML = opts.map(c =>
      `<option value="${esc(c.name)}"${c.name === d.reference ? " selected" : ""}>${esc(c.name)}</option>`).join("");
    $("simRefWrap").style.display = opts.length ? "" : "none";

    const usable = opts.length;
    box.innerHTML = `<div class="muted" style="margin-bottom:10px">${usable} profiles graded for
        <b>${esc(d.coffee.name || "this bean")}</b> (${esc(d.coffee.roastLevel)}), best fit first.</div>` +
      d.cards.map(simCard).join("");
  } catch (e) { box.innerHTML = `<div class="err">${esc(String(e))}</div>`; }
}
$("simSel").onchange = () => loadSimulation($("simSel").value, "");
$("simRef").onchange = () => loadSimulation($("simSel").value, $("simRef").value);

// ── what's on the machine ───────────────────────────────────────────────
// The machine holds a flat list of names and no history. Two profiles for the
// same bag are indistinguishable once you've forgotten which was which, so this
// spells out what separates them.
function renderMachineProfiles(fams) {
  if (!fams.length) { $("machinePanel").textContent = "Nothing read from the machine."; return; }
  $("machinePanel").innerHTML = `<div class="panel">` + fams.map(f => {
    const vers = f.versions.map(v => `
      <div class="ver"><span class="nm" dir="auto">${esc(v.name)}</span>
        <span>${v.selected ? `<span class="sel">selected</span>` : ""} id ${v.id}</span></div>
      ${v.diff ? `<div class="vdiff">vs ${esc(v.diffFrom || "")}: ${esc(v.diff)}</div>` : ""}`).join("");
    const dupe = f.duplicate
      ? `<div class="dupe">⚠ two profiles share this name — run <code>recommend profiles --dedupe</code></div>` : "";
    return `<div class="fam"><div class="base" dir="auto">${esc(f.base)}</div>${vers}${dupe}</div>`;
  }).join("") + `</div>`;
}

async function loadMachineProfiles() {
  try {
    const d = await (await fetch("/api/machine-profiles")).json();
    renderMachineProfiles(d.families || []);
  } catch (e) { $("machinePanel").textContent = "Couldn't read the machine's profiles."; }
}

// ── standing preferences ────────────────────────────────────────────────
// Instructions, not evidence. Nothing here feeds the calibration below it — see
// prefs.py for why counting one preference twice is the failure being avoided.
function renderPrefs(p) {
  $("prefTemp").value = p.temperatureOffsetC || 0;
  $("prefRatio").value = p.ratioOffset || 0;
  let text = esc(p.summary || "");
  if ((p.supersedesCalibration || []).length)
    text += ` Your ${p.supersedesCalibration.join(" and ")} preference stands in for what your
             shots suggested, rather than adding to it.`;
  $("prefSummary").innerHTML = text;
}

async function loadPrefs() {
  try { renderPrefs(await (await fetch("/api/prefs")).json()); }
  catch (e) { $("prefSummary").textContent = "Couldn't read your preferences."; }
}

async function savePrefs(body) {
  try {
    renderPrefs(await (await fetch("/api/prefs", {method:"POST",
      headers:{"Content-Type":"application/json"}, body: JSON.stringify(body)})).json());
    loadCalibration();   // the panel below may have just been superseded
  } catch (e) { $("prefSummary").textContent = "Couldn't save that."; }
}

$("prefSave").onclick = () => savePrefs({
  temperatureOffsetC: parseFloat($("prefTemp").value) || 0,
  ratioOffset: parseFloat($("prefRatio").value) || 0, enabled: true});
$("prefReset").onclick = () => savePrefs({reset: true});

// ── calibration ─────────────────────────────────────────────────────────
// Read-only apart from the on/off switch: every number below is recomputed
// from the shot log, so there is nothing to edit and nothing to forget.
let calibOn = true;

function coefRow(label, e) {
  const moved = e.calibrated ? " moved" : "";
  const shifted = e.value === e.default ? "" : ` <span class="muted">(ships at ${e.default})</span>`;
  const why = [`${e.shots}/${e.minimumShots} shots`, e.observed, e.limit].filter(Boolean).join(" · ");
  return `<div class="coef${moved}"><div class="k"><b>${esc(label)}</b>` +
         `<span class="n">${e.value}${shifted}</span></div>` +
         `<div class="why">${esc(why)}</div></div>`;
}

function renderCalibration(c) {
  calibOn = !!c.enabled;
  $("calibToggle").textContent = calibOn ? "Use shipped values" : "Use my shots";
  const D = c.diagnose || {};
  let html = c.enabled
    ? `<div class="why" style="margin-bottom:6px">From ${c.shotsConsidered} usable shot(s). ` +
      `Every value is clamped near the one that ships; the 88–96°C limit sits above all of it.</div>`
    : `<div class="why" style="margin-bottom:6px">Off — these are the values the tool ships with.</div>`;
  html += `<div class="coefgrp">Diagnosis</div>`;
  html += coefRow("Fast, seconds", D.FALLBACK_FAST_SECONDS);
  html += coefRow("Slow, seconds", D.FALLBACK_SLOW_SECONDS);
  html += coefRow("Flow runs fast at", D.FLOW_FAST);
  html += coefRow("Flow undershoots at", D.FLOW_UNDERSHOOT);
  const roasts = Object.keys(c.roast || {}).sort();
  if (roasts.length) {
    html += `<div class="coefgrp">Recommendation</div>`;
    for (const r of roasts) {
      html += coefRow(`${r} · temperature °C`, c.roast[r].temperatureOffsetC);
      html += coefRow(`${r} · ratio`, c.roast[r].ratioOffset);
    }
  }
  const g = c.grinder || {};
  html += `<div class="coefgrp">Your grinder — reported only</div>`;
  html += `<div class="coef"><div class="why">` +
          (g.slopeGsPerStep === null || g.slopeGsPerStep === undefined
            ? esc(`${g.shots}/${g.minimumShots} shots · ${g.observed || ""}`)
            : esc(`${g.slopeGsPerStep > 0 ? "+" : ""}${g.slopeGsPerStep} g/s per step · ${g.observed}`)) +
          `</div></div>`;
  $("calibBody").innerHTML = html;
}

async function loadCalibration() {
  $("calibBody").textContent = "reading your shots…";
  try { renderCalibration(await (await fetch("/api/calibration")).json()); }
  catch (e) { $("calibBody").textContent = "Couldn't read the shot log."; }
}
$("calibRefresh").onclick = loadCalibration;
$("calibToggle").onclick = async () => {
  $("calibBody").textContent = "…";
  try {
    renderCalibration(await (await fetch("/api/calibration", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({enabled: !calibOn})
    })).json());
  } catch (e) { $("calibBody").textContent = "Couldn't save that."; }
};

// ── saved coffees ───────────────────────────────────────────────────────
const coffeeLabel = c => c.roaster ? `${c.name} · ${c.roaster}` : (c.name || c.id);
async function loadSaved() {
  try { savedCoffees = (await (await fetch("/api/coffees")).json()).coffees || []; }
  catch (e) { savedCoffees = []; }
  const opts = savedCoffees.map(c => `<option value="${esc(c.id)}">${esc(coffeeLabel(c))}</option>`).join("");
  const keep = $("activeSel").value;
  $("activeSel").innerHTML = `<option value="">— none —</option>` + opts;
  $("activeSel").value = keep;
  $("savedSel").innerHTML = `<option value="">— none —</option>` + opts;
  $("managePanel").innerHTML = savedCoffees.length
    ? savedCoffees.map(c => `<div class="row1"><span class="vd" dir="auto">${esc(coffeeLabel(c))}</span>
        <button class="del" data-id="${esc(c.file || c.id)}" style="color:var(--bad)">✕</button></div>`).join("")
    : `<div class="muted">Nothing saved yet.</div>`;
  // Address the record by its file, not its id — the two are allowed to differ.
  $("managePanel").querySelectorAll(".del").forEach(b => b.onclick = async () => {
    const j = await (await fetch("/api/coffees/delete", {method:"POST",
      headers:{"Content-Type":"application/json"}, body: JSON.stringify({id: b.getAttribute("data-id")})})).json();
    if (j.deleted === false) alert("Couldn't delete that coffee — it's no longer on disk.");
    savedCoffees = j.coffees || [];
    loadSaved();
  });
}
$("savedSel").onchange = () => {
  const c = savedCoffees.find(x => x.id === $("savedSel").value);
  if (!c) return;
  $("name").value = c.name || ""; $("roaster").value = c.roaster || "";
  $("roastLevel").value = c.roastLevel || ""; $("process").value = c.process || "";
  $("variety").value = c.variety || ""; $("area").value = (c.origin && c.origin.region) || "";
  const a = c.altitudeMeters;
  $("altitude").value = a ? (a.min === a.max ? String(a.min) : `${a.min}-${a.max}`) : "";
  $("notes").value = (c.flavorNotes || []).join(", ");
  $("robusta").value = c.robustaPercent || ""; $("isBlend").checked = !!c.isBlend;
  $("roastDate").value = "";   // freshness is per-bag — re-enter it
};

async function setActiveCoffee(id, name, profName, profSource) {
  if (!id) return;
  await fetch("/api/active-coffee", {method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({coffeeId:id, coffeeName:name||"", profileName:profName||"", profileSource:profSource||""})});
  sheet("beanSheet", false);
  refresh();
}
$("activeSetBtn").onclick = () => {
  const id = $("activeSel").value, c = savedCoffees.find(x => x.id === id);
  if (!c) return;
  const p = (lastRec && lastSavedId === id) ? lastRec.recommendedProfile : {};
  setActiveCoffee(id, coffeeLabel(c), p.name || "", p.source || "");
};

// ── recommend ───────────────────────────────────────────────────────────
$("form").addEventListener("submit", async e => {
  e.preventDefault();
  $("formErr").textContent = "";
  if (!$("roastLevel").value) { $("formErr").textContent = "Roast level is required."; return; }
  const body = {roastLevel:$("roastLevel").value, process:$("process").value, roastDate:$("roastDate").value,
    name:$("name").value, roaster:$("roaster").value, area:$("area").value,
    altitude:$("altitude").value, variety:$("variety").value, notes:$("notes").value,
    robustaPercent:$("robusta").value, isBlend:$("isBlend").checked};
  const res = await fetch("/api/recommend", {method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify(body)});
  const data = await res.json();
  if (!res.ok) { $("formErr").textContent = data.error || "Something went wrong."; return; }
  lastRec = data.recommendation; lastSavedId = data.savedCoffeeId || null;
  lastCoffeeName = body.name || ""; lastCoffeeRoaster = body.roaster || "";
  renderRec(lastRec);
  loadSaved();
});

function renderRec(rec) {
  const p = rec.recommendedProfile, chips = [];
  if (rec.suggestedTemperatureC != null) chips.push(`<span class="chip"><b>${rec.suggestedTemperatureC}°C</b></span>`);
  if (rec.suggestedDoseGrams && rec.suggestedYieldGrams)
    chips.push(`<span class="chip">${rec.suggestedDoseGrams}g in / ${rec.suggestedYieldGrams}g out</span>`);
  if (rec.suggestedRatio) chips.push(`<span class="chip">${esc(rec.suggestedRatio)}</span>`);
  chips.push(`<span class="chip">${esc(rec.confidence || "")} confidence</span>`);
  const alts = (rec.alternatives || []).map(a =>
    `<div class="alt"><b dir="auto">${esc(a.name)}</b><div class="why" dir="auto">${esc(a.why||"")}</div></div>`).join("");
  const g = rec.generated;
  const params = {temperature: rec.suggestedTemperatureC, doseGrams: rec.suggestedDoseGrams,
                  yieldGrams: rec.suggestedYieldGrams};
  $("result").innerHTML = `
    <div class="panel" style="margin-top:18px">
      ${g ? `<div class="tabs">
        <button class="tab on" id="tabLib">From your library</button>
        <button class="tab" id="tabGen">Generated for this bean</button>
      </div>` : ""}
      <div id="paneLib">
        <h2 style="margin:0 0 2px; font-size:19px" dir="auto">${esc(p.name)}</h2>
        <div class="muted">${esc(p.source || "")}</div>
        <div class="chips">${chips.join("")}</div>
        ${rec.grindDirection ? `<h2 class="sec">Grind</h2><div class="muted">${esc(rec.grindDirection)}</div>` : ""}
        <h2 class="sec">Why</h2><div class="muted" dir="auto">${esc(rec.rationale)}</div>
        ${alts ? `<h2 class="sec">Alternatives</h2>${alts}` : ""}
        <div style="display:flex; gap:8px; margin-top:16px; flex-wrap:wrap">
          <button class="btn primary" id="pushBtn">Push to machine</button>
          ${lastSavedId ? `<button class="btn" id="brewThisBtn">I'm brewing this</button>` : ""}
        </div>
        <div class="muted" style="margin-top:8px">Nothing is sent until you confirm.</div>
      </div>
      ${g ? genPane(g, chips) : ""}
    </div>`;
  const btn = $("pushBtn");
  if (p.name && !/not yet synced/.test(p.name)) btn.onclick = () => openPush(p.name, p.source, params);
  else btn.disabled = true;
  const bb = $("brewThisBtn");
  if (bb) bb.onclick = () => { setActiveCoffee(lastSavedId, lastCoffeeName, p.name, p.source); showView("shot"); };

  if (!g) return;
  const show = which => {
    $("tabLib").classList.toggle("on", which === "lib");
    $("tabGen").classList.toggle("on", which === "gen");
    $("paneLib").hidden = which !== "lib";
    $("paneGen").hidden = which !== "gen";
  };
  $("tabLib").onclick = () => show("lib");
  $("tabGen").onclick = () => show("gen");
  $("pushGenBtn").onclick = () => openPush(g.profile.name, "generated", params);
  const gb = $("brewGenBtn");
  if (gb) gb.onclick = () => {
    setActiveCoffee(lastSavedId, lastCoffeeName, g.profile.name, "generated"); showView("shot"); };
}

// The generated pane. Every phase shows what it does and why it's there —
// without that this is just a wall of numbers nobody can check.
function genPane(g, chips) {
  const unit = ph => ph.type === "pressure" ? "bar" : "ml/s";
  const rows = g.profile.phases.map((ph, i) => {
    const ends = [];
    if (ph.durationSeconds) ends.push(`${ph.durationSeconds}s`);
    if (ph.exitCondition) ends.push(`or ${ph.exitCondition.value} ${
      ph.exitCondition.type === "pressure" ? "bar" : ph.exitCondition.type === "flow" ? "ml/s" : "g"}`);
    return `<div class="ph">
      <b>${esc(ph.label || ("Phase " + (i+1)))}</b>
      <div>${ph.target} ${unit(ph)} <span class="muted">· ${esc(ends.join(" "))}</span></div>
      <div class="phwhy">${esc(g.reasons[i] || "")}</div>
    </div>`;
  }).join("");
  const tail = g.reasons.length > g.profile.phases.length
    ? `<div class="muted" style="font-size:12px; margin-top:10px">${esc(g.reasons[g.reasons.length-1])}</div>` : "";
  return `<div id="paneGen" hidden>
    <h2 style="margin:0 0 2px; font-size:19px" dir="auto">${esc(g.profile.name)}</h2>
    <div class="muted">generated · ${esc(g.archetype)} · ${g.profile.phases.length} phases</div>
    <div class="chips">${chips.join("")}</div>
    <h2 class="sec">What it does</h2>
    ${rows}${tail}
    <div class="warnbox">
      <b>Nobody wrote this by hand.</b> It was built from the same rules as the recommendation,
      and checked against tighter limits than a push needs — 10 bar rather than 12, 8 ml/s rather
      than 10, and every phase has to be able to end. It still goes through the same preview and
      confirmation as any other profile, and you can read the exact JSON before it is sent.
      ${g.libraryScore != null ? `It scores ${g.score} against what this bean wants, where
      "${esc(g.libraryName || "")}" scores ${g.libraryScore} — but it was built from that target,
      so a high number is expected. The gap is what's informative, not the score.` : ""}
    </div>
    <div style="display:flex; gap:8px; margin-top:16px; flex-wrap:wrap">
      <button class="btn primary" id="pushGenBtn">Push to machine</button>
      ${lastSavedId ? `<button class="btn" id="brewGenBtn">I'm brewing this</button>` : ""}
    </div>
    <div class="muted" style="margin-top:8px">Nothing is sent until you confirm.</div>
  </div>`;
}

// ── push (gated: preview, then explicit confirm) ────────────────────────
let pushedFromShot = null;
// What the engine recommended, so the modal can show what you're departing from.
let recommendedParams = {};

// The safe range from CLAUDE.md, enforced again server-side before anything is
// sent. Checking here too is courtesy, not security: it tells you before you
// press the button rather than after.
const SAFE_TEMP = [85, 98], SAFE_YIELD = [1, 150], SAFE_DOSE = [5, 40];

function overrideParams() {
  const num = id => { const v = parseFloat($(id).value); return isNaN(v) ? null : v; };
  return {temperature: num("ovrTemp"), doseGrams: num("ovrDose"), yieldGrams: num("ovrYield")};
}

function checkOverrides() {
  const p = overrideParams();
  const problems = [];
  if (p.temperature === null || p.temperature < SAFE_TEMP[0] || p.temperature > SAFE_TEMP[1])
    problems.push(`temperature must be ${SAFE_TEMP[0]}–${SAFE_TEMP[1]}°C`);
  if (p.doseGrams === null || p.doseGrams < SAFE_DOSE[0] || p.doseGrams > SAFE_DOSE[1])
    problems.push(`dose must be ${SAFE_DOSE[0]}–${SAFE_DOSE[1]}g`);
  if (p.yieldGrams === null || p.yieldGrams <= SAFE_YIELD[0] || p.yieldGrams > SAFE_YIELD[1])
    problems.push(`yield must be under ${SAFE_YIELD[1]}g`);

  for (const [id, key] of [["ovrTemp","temperature"],["ovrDose","doseGrams"],["ovrYield","yieldGrams"]]) {
    const changed = p[key] !== null && recommendedParams[key] != null
                    && Math.abs(p[key] - recommendedParams[key]) > 1e-9;
    $(id).classList.toggle("changed", changed);
    const was = {ovrTemp:"wasTemp", ovrDose:"wasDose", ovrYield:"wasYield"}[id];
    $(was).textContent = changed ? `recommended ${recommendedParams[key]}` : "";
  }
  $("ovrErr").textContent = problems.length ? problems.join(" · ") : "";
  $("modalConfirm").disabled = problems.length > 0;
  return problems.length === 0;
}
["ovrTemp","ovrDose","ovrYield"].forEach(id => {
  $(id).oninput = checkOverrides;
  // Re-run the dry-run preview on change, so the JSON shown is always the JSON
  // that would actually be sent — a stale preview beside an edited number is
  // exactly the kind of quiet mismatch this modal exists to prevent.
  $(id).onchange = () => { if (checkOverrides() && pending) refreshPushPreview(); };
});

async function openPush(name, source, params) {
  pending = {name, source, coffeeName:lastCoffeeName, coffeeRoaster:lastCoffeeRoaster, ...(params||{})};
  recommendedParams = {...(params || {})};
  $("ovrTemp").value = params && params.temperature != null ? params.temperature : "";
  $("ovrDose").value = params && params.doseGrams != null ? params.doseGrams : "";
  $("ovrYield").value = params && params.yieldGrams != null ? params.yieldGrams : "";
  $("ovrRemember").checked = false;
  $("ovrRemember").parentElement.style.display = lastSavedId ? "" : "none";
  $("ovrErr").textContent = "";
  checkOverrides();
  $("modalResult").innerHTML = ""; $("modalConfirm").disabled = false;
  sheet("pushSheet", true);
  await refreshPushPreview();
}

// The dry run. Re-run whenever a number changes, so what's displayed is always
// what would actually be sent.
async function refreshPushPreview() {
  const res = await fetch("/api/apply", {method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({...pending, ...overrideParams(), confirm:false})});
  const d = await res.json();
  if (!res.ok) {
    $("modalWillDo").textContent = d.error || "Could not load that profile.";
    $("modalProfile").textContent = ""; $("modalBounds").textContent = ""; $("modalConfirm").disabled = true;
  } else {
    $("modalWillDo").textContent = d.willDo;
    $("modalBounds").className = d.boundsOk ? "" : "err";
    $("modalBounds").textContent = d.bounds;
    $("modalProfile").textContent = JSON.stringify(d.profile, null, 2);
    if (!d.boundsOk || d.canPush === false) $("modalConfirm").disabled = true;
  }
}
$("modalConfirm").onclick = async () => {
  if (!checkOverrides()) return;
  $("modalConfirm").disabled = true;
  const remember = $("ovrRemember").checked && lastSavedId ? lastSavedId : null;
  const res = await fetch("/api/apply", {method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({...pending, ...overrideParams(), rememberFor: remember, confirm:true})});
  const d = await res.json();
  $("modalResult").innerHTML = `<pre class="${res.ok ? "" : "err"}" style="white-space:pre-wrap"
    dir="auto">${esc(d.message || d.error || "")}</pre>`;
  // Pushing the change is deciding. File the shot it came from.
  if (res.ok && pushedFromShot) { markHandled(pushedFromShot); pushedFromShot = null; }
  refresh();
  loadMachineProfiles();   // the machine's profile list just changed
};

// ── scan a bag ──────────────────────────────────────────────────────────
function scaleAndEncode(file) {
  return new Promise((resolve, reject) => {
    const rd = new FileReader();
    rd.onerror = reject;
    rd.onload = () => {
      const img = new Image();
      img.onerror = reject;
      img.onload = () => {
        const max = 1600; let w = img.width, h = img.height;
        if (w > max || h > max) { const s = Math.min(max/w, max/h); w = Math.round(w*s); h = Math.round(h*s); }
        const cv = document.createElement("canvas"); cv.width = w; cv.height = h;
        cv.getContext("2d").drawImage(img, 0, 0, w, h);
        resolve(cv.toDataURL("image/jpeg", 0.8).split(",")[1]);
      };
      img.src = rd.result;
    };
    rd.readAsDataURL(file);
  });
}
$("scanBtn").onclick = () => $("scanFile").click();
$("scanFile").onchange = async () => {
  const f = $("scanFile").files[0];
  if (!f) return;
  $("scanStatus").textContent = "Reading the bag…";
  try {
    const b64 = await scaleAndEncode(f);
    const res = await fetch("/api/extract", {method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({imageBase64:b64, mediaType:"image/jpeg"})});
    const data = await res.json();
    if (!res.ok) { $("scanStatus").innerHTML = `<span class="err">${esc(data.error || "Couldn't read that.")}</span>`; return; }
    let n = 0;
    ["name","roaster","area","altitude","variety","process","roastLevel","roastDate","notes"].forEach(k => {
      const v = (data.fields || {})[k], el = $(k);
      if (v == null || v === "" || !el) return;
      el.value = v; el.classList.remove("filled"); void el.offsetWidth; el.classList.add("filled"); n++;
    });
    $("scanStatus").textContent = n ? `Filled ${n} field(s) — check them before recommending.` : "Couldn't read that.";
  } catch (e) { $("scanStatus").innerHTML = `<span class="err">Couldn't read that.</span>`; }
  finally { $("scanFile").value = ""; }
};

// ── the shot screen ─────────────────────────────────────────────────────
const FLAGS = {truncated:"cut off at the safety cap", switchLeftOn:"brew switch left on",
               overPressure:"spent time over 12 bar"};
// How a shot ended. Information, not a fault — a flow-idle end is the ordinary
// stop-on-weight case, where the pump finished before the switch was flipped.
const ENDED = {flowIdle:"ended when the flow stopped, switch still on",
               maxDuration:"stopped at the safety cap", switchOff:""};
const stars = n => "★★★★★".slice(0, n || 0) + "☆☆☆☆☆".slice(0, 5 - (n || 0));

// Shot timestamps are stored in local time with an offset ("...T09:02:23+03:00").
// Slice, never parse: Date() would re-shift the handful of legacy naive stamps.
const fmtTs = ts => String(ts || "").slice(0, 16).replace("T", " ");
// Shots you've finished with. The newest shot sits open with its controls until
// you've diagnosed it and decided whether to push; then it collapses into the
// list like every other one, so the top of the page is only ever the thing that
// still wants a decision. Per-browser, and only a hint — losing it re-opens a
// card, which is harmless.
let handled = new Set();
try { handled = new Set(JSON.parse(localStorage.getItem("gpa-handled") || "[]")); } catch (e) {}
function markHandled(ts) {
  if (!ts) return;
  handled.add(ts);
  try { localStorage.setItem("gpa-handled", JSON.stringify([...handled].slice(-60))); } catch (e) {}
  shotSig = null;
  renderShots(lastShots);
}
function unmarkHandled(ts) {
  handled.delete(ts);
  try { localStorage.setItem("gpa-handled", JSON.stringify([...handled])); } catch (e) {}
  shotSig = null;
  renderShots(lastShots);
}
const fmtClock = ts => String(ts || "").slice(11, 16);
// What the cup weighed: what you typed, else what the machine measured, else
// nothing — never a 0 that only means "no reading".
const shotYield = s => {
  const g = (s && (s.yieldGrams || s.finalWeightGrams)) || null;
  return g ? g.toFixed(1) : "—";
};

function setHero(a, b, c, live, note, unit1) {
  $("h1").textContent = a; $("h2").textContent = b; $("h3").textContent = c;
  $("u1").textContent = unit1 || "seconds";
  $("hero").classList.toggle("live", !!live);
  $("heroNote").textContent = note || "";
}

async function refresh() {
  let d;
  try { d = await (await fetch("/api/machine")).json(); } catch (e) { return; }

  // machine address -> the iframe and the settings sheet
  if (d.host && d.host !== machineHost) { machineHost = d.host; frameLoaded = false; }
  if (!$("machineHost").value && d.host && document.activeElement !== $("machineHost"))
    $("machineHost").value = d.host;
  $("hostHint").textContent = d.online ? `Connected to ${d.host}.`
    : `Not reachable${d.lastError ? " — " + d.lastError : ""}.`;
  if ($("machine").classList.contains("on")) {
    $("machineFrame").style.display = d.online ? "" : "none";
    $("machineOff").style.display = d.online ? "none" : "";
    $("machineOff").innerHTML = d.online ? "" :
      `<div class="banner warn">Can't reach the machine at ${esc(d.host||"")}${d.lastError ? " — " + esc(d.lastError) : ""}</div>`;
    if (d.online) loadFrame();
  }

  // status strip
  const st = d.status || {}, dot = $("dot");
  const ready = st.temperature != null && st.targetTemperature &&
                st.temperature >= st.targetTemperature - 1.5;
  dot.className = "dot " + (d.capturing ? "hot" : d.online ? (ready ? "on" : "hot") : "off");
  $("temp").textContent = st.temperature != null ? `${st.temperature.toFixed(1)}°` : "—";
  $("statusLbl").textContent = !d.online ? "machine offline"
    : d.capturing ? "pulling a shot"
    : ready ? "ready" : (st.targetTemperature ? `heating to ${st.targetTemperature.toFixed(0)}°` : "on");

  // power
  const pw = d.power || {}, pb = $("powerBtn");
  if (pw.configured) {
    pb.style.display = ""; pb.textContent = pw.on ? "switch off" : "start machine";
    pb.disabled = false;
    if (pw.on && pw.idleOffInSeconds != null)
      $("statusLbl").textContent += ` · off in ${Math.ceil(pw.idleOffInSeconds/60)}m`;
  } else { pb.style.display = "none"; }
  $("plugInfo").textContent = pw.configured
    ? `${pw.name || "plug"} — ${pw.on ? "on" : "off"}, auto-off after ${Math.round((pw.idleTimeoutSeconds||0)/60)} min`
    : "Not set up. Run: recommend power setup";

  // warnings
  $("warnBox").innerHTML = (d.warnings || []).map(w =>
    `<div class="banner ${w.level === "bad" ? "bad" : "warn"}">${esc(w.text)}</div>`).join("");

  // active coffee
  const ac = d.activeCoffee;
  $("beanName").textContent = ac && ac.coffeeId ? (ac.coffeeName || ac.coffeeId) : "No coffee selected";
  $("beanProfile").textContent = ac && ac.profileName ? `· ${ac.profileName}` : "";
  $("beanName").style.color = ac && ac.coffeeId ? "" : "var(--warn)";

  // hero + shots
  const shots = d.recentShots || [];
  latestShot = shots[0] || null;
  if (d.capturing) {
    setHero(d.shotElapsedSeconds != null ? d.shotElapsedSeconds.toFixed(0) : "—",
            st.pressure != null ? st.pressure.toFixed(1) : "—",
            // A flat 0.0 is this machine's "no scale reading", not a weight.
            st.weight ? st.weight.toFixed(1) : "—", true,
            d.shotProfileName || "");
  } else if (latestShot) {
    setHero(latestShot.durationSeconds != null ? latestShot.durationSeconds.toFixed(0) : "—",
            latestShot.peakPressureBar != null ? latestShot.peakPressureBar.toFixed(1) : "—",
            shotYield(latestShot), false,
            "last shot · " + (latestShot.profileName || ""));
  } else {
    setHero("—", "—", "—", false, "no shots yet");
  }
  renderShots(shots);
}

// The 2s poll must not yank the rating controls out from under you: re-render
// only when the data actually changed, and never while a field inside has focus.
let shotSig = null;
let lastShots = [];
function renderShots(shots) {
  lastShots = shots;
  const sig = JSON.stringify([[...handled].length, shots.map(s =>
    [s.timestamp, s.rating, s.notes, s.grindSetting, s.yieldGrams, s.profileName,
     s.coffeeId, handled.has(s.timestamp), s.diagnosis && s.diagnosis.headline])]);
  const typing = document.activeElement &&
    (document.activeElement.closest("#shotList") || document.activeElement.closest("#lastShot"));
  if (sig === shotSig || typing) return;
  shotSig = sig;
  // The newest shot leads, unless you've filed it — then everything is a line.
  const lead = (shots[0] && !handled.has(shots[0].timestamp)) ? shots[0] : null;
  renderLastShot(lead);
  renderShotList(lead ? shots.slice(1) : shots);
}

// The most recent shot gets the rating controls up front — that's the loop.
function renderLastShot(s) {
  const box = $("lastShot");
  if (!s) { box.innerHTML = ""; return; }
  box.innerHTML = `<div class="panel" style="margin-top:18px">
      <div class="muted" style="margin-bottom:10px">
        ${esc(fmtTs(s.timestamp))} · ${esc(s.coffeeName || s.coffeeId || "")}
      </div>
      ${flagLine(s)}
      ${rateBlock(s)}
      ${endedLine(s)}
      ${verdictBlock(s, true)}
      <div class="chart" id="chart-${esc(s.timestamp)}"></div>
    </div>`;
  wireShot(box, s);
}

const flagLine = s => (s.anomalies || []).length
  ? `<div class="flags">⚠ ${esc((s.anomalies).map(a => FLAGS[a] || a).join(" · "))}</div>` : "";

// Not a warning: says how the shot closed, and what was cut off the end.
const endedLine = s => {
  const text = ENDED[s.endedOn];
  if (!text) return "";
  const cut = s.trimmedSamples ? ` · ${s.trimmedSamples} flat samples trimmed` : "";
  return `<div class="muted" style="font-size:11px; margin-top:4px">${esc(text + cut)}</div>`;
};

function rateBlock(s) {
  const ts = esc(s.timestamp || "");
  return `<div class="muted" style="margin-bottom:7px">How was it?</div>
    <div class="stars">${[1,2,3,4,5].map(n =>
      `<button class="star${s.rating === n ? " on" : ""}" data-ts="${ts}" data-rate="${n}">${n}</button>`).join("")}</div>
    <div class="rrow">
      <input class="notes" data-ts="${ts}" dir="auto" placeholder="sour? bitter? thin?" value="${esc(s.notes || "")}">
      <input class="grind" data-ts="${ts}" dir="ltr" placeholder="grind" value="${esc(s.grindSetting || "")}">
      <input class="yield num" data-ts="${ts}" dir="ltr" inputmode="decimal"
             placeholder="${s.finalWeightGrams ? "yield g" : "yield g — type it"}"
             value="${s.yieldGrams != null ? esc(s.yieldGrams) : ""}">
      <button class="btn primary rsave" data-ts="${ts}">Diagnose</button>
      <button class="btn rchart" data-ts="${ts}">curve</button>
    </div>
    <div class="profrow">
      <span class="lbl">on profile</span>
      <select class="prof" data-ts="${ts}" dir="auto">${profileOptions(s.profileName)}</select>
    </div>`;
}

// Filled by loadProfiles(); until then the select still offers the shot's own
// profile, so it is never empty and never silently loses what was recorded.
let profileNames = {machine: [], library: []};

function profileOptions(current) {
  const cur = current || "";
  const seen = new Set();
  const opt = (n, group) => {
    if (!n || seen.has(n)) return "";
    seen.add(n);
    return `<option value="${esc(n)}"${n === cur ? " selected" : ""}>${esc(n)}${group}</option>`;
  };
  let html = cur ? opt(cur, "") : `<option value="">— unknown —</option>`;
  html += profileNames.machine.map(n => opt(n, " · on the machine")).join("");
  html += profileNames.library.map(n => opt(n, "")).join("");
  return html;
}

async function loadProfiles() {
  try {
    const j = await (await fetch("/api/profiles")).json();
    profileNames = {machine: j.names || [], library: j.library || []};
  } catch (e) { /* offline: the shot's own profile is still offered */ }
}

function verdictBlock(s, lead) {
  const d = s.diagnosis;
  if (!d || !d.headline) return "";
  const ev = (d.evidence || []).map(e => `<li>${esc(e)}</li>`).join("");
  // Only recipe verdicts can be pushed. A grind change is yours to make at the
  // grinder — a button there would be theatre.
  const sug = d.suggested;
  const act = sug ? `<button class="btn primary applyFix"
      data-ts="${esc(s.timestamp)}">${esc(fixLabel(sug))}</button>` : "";
  // Only the featured card can be filed away — the rest are already lines.
  const done = lead ? `<button class="btn doneShot" data-ts="${esc(s.timestamp)}">${
      sug ? "Not this time" : "Got it"}</button>` : "";
  return `<div class="verdict">
      <h3>${esc(d.headline)}</h3><ul>${ev}</ul>
      ${d.secondary ? `<div class="then">Then, if that isn't enough: ${esc(d.secondary)}</div>` : ""}
      <div class="conf" style="margin-top:8px">${esc(d.confidence || "")} confidence</div>
      ${(act || done) ? `<div class="actrow">${act}${done}</div>` : ""}
    </div>`;
}
function fixLabel(sug) {
  if (sug.temperature != null)
    return `Push ${sug.from && sug.from.temperature ? sug.from.temperature + "° → " : ""}${sug.temperature}°`;
  if (sug.yieldGrams != null)
    return `Push ${sug.from && sug.from.yieldGrams ? sug.from.yieldGrams + "g → " : ""}${sug.yieldGrams}g out`;
  return "Push the change";
}

function renderShotList(arr) {
  const el = $("shotList");
  if (!arr.length) { el.innerHTML = `<div class="muted">Nothing earlier.</div>`; return; }
  el.innerHTML = arr.map(s => {
    const ts = esc(s.timestamp || "");
    const time = fmtClock(s.timestamp);
    const y = (s.yieldGrams || s.finalWeightGrams) || null;
    const nums = `${y ? y.toFixed(0) + "g" : "—"} / ${
                   s.durationSeconds != null ? s.durationSeconds.toFixed(0) + "s" : "—"}`;
    const brief = (s.diagnosis && s.diagnosis.headline) ? s.diagnosis.headline
                : (s.anomalies||[]).length ? "⚠ " + (s.anomalies).map(a => FLAGS[a]||a).join(" · ")
                : (s.profileName || "");
    return `<button class="row1" data-open="${ts}" aria-expanded="false">
        <span class="t num">${esc(time)}</span>
        <span class="n num">${esc(nums)}</span>
        <span class="st">${esc(s.rating ? stars(s.rating) : "")}</span>
        <span class="vd" dir="auto">${esc(brief)}</span>
        <span class="ch">›</span>
      </button>
      <div class="detail" id="d-${ts}" hidden>
        ${flagLine(s)}
        <div class="muted" style="margin-bottom:8px" dir="auto">${esc(s.coffeeName || s.coffeeId || "")} · ${esc(s.profileName || "")}</div>
        ${s.coffeeId === "_unassigned" ? `<button class="btn assignBtn" data-ts="${ts}" style="margin-bottom:10px">Assign to the active coffee</button>` : ""}
        ${rateBlock(s)}
        ${verdictBlock(s, false)}
        ${handled.has(s.timestamp) && arr[0] === s
          ? `<button class="btn reopenShot" data-ts="${ts}" style="margin-bottom:10px">Reopen this one</button>` : ""}
        <div class="chart" id="chart-${ts}"></div>
      </div>`;
  }).join("");
  el.querySelectorAll(".row1[data-open]").forEach(r => r.onclick = () => {
    const ts = r.getAttribute("data-open"), det = $("d-" + ts);
    const open = !det.hidden;
    det.hidden = open; r.setAttribute("aria-expanded", String(!open));
    expanded = open ? null : ts;
  });
  arr.forEach(s => wireShot(el, s));
  if (expanded && $("d-" + expanded)) {
    $("d-" + expanded).hidden = false;
    const r = el.querySelector(`.row1[data-open="${expanded}"]`);
    if (r) r.setAttribute("aria-expanded", "true");
  }
}

function wireShot(scope, s) {
  const ts = s.timestamp;
  scope.querySelectorAll(`.star[data-ts="${ts}"]`).forEach(b => b.onclick = () => {
    scope.querySelectorAll(`.star[data-ts="${ts}"]`).forEach(x => x.classList.remove("on"));
    b.classList.add("on");
  });
  scope.querySelectorAll(`.rsave[data-ts="${ts}"]`).forEach(b => b.onclick = () => rateShot(scope, ts, b));
  scope.querySelectorAll(`.rchart[data-ts="${ts}"]`).forEach(b => b.onclick = () => toggleChart(ts));
  scope.querySelectorAll(`.assignBtn[data-ts="${ts}"]`).forEach(b => b.onclick = () => assignShot(ts));
  scope.querySelectorAll(`.applyFix[data-ts="${ts}"]`).forEach(b => b.onclick = () => applyFix(s));
  scope.querySelectorAll(`.doneShot[data-ts="${ts}"]`).forEach(b => b.onclick = () => markHandled(ts));
  scope.querySelectorAll(`.reopenShot[data-ts="${ts}"]`).forEach(b => b.onclick = () => unmarkHandled(ts));
}

async function rateShot(scope, ts, btn) {
  const on = scope.querySelector(`.star[data-ts="${ts}"].on`);
  const body = {timestamp: ts,
    rating: on ? Number(on.getAttribute("data-rate")) : null,
    notes: (scope.querySelector(`.notes[data-ts="${ts}"]`) || {}).value ?? null,
    grindSetting: (scope.querySelector(`.grind[data-ts="${ts}"]`) || {}).value ?? null,
    yieldGrams: (scope.querySelector(`.yield[data-ts="${ts}"]`) || {}).value ?? null,
    profileName: (scope.querySelector(`.prof[data-ts="${ts}"]`) || {}).value ?? null};
  const label = btn.textContent; btn.disabled = true; btn.textContent = "…";
  try {
    const j = await (await fetch("/api/shots/rate", {method:"POST",
      headers:{"Content-Type":"application/json"}, body: JSON.stringify(body)})).json();
    if (j.error) alert(j.error);
  } catch (e) { alert(String(e)); }
  finally { btn.disabled = false; btn.textContent = label; shotSig = null; refresh(); }
}

// A recipe verdict can be pushed; the push flow (preview + confirm) is unchanged.
function applyFix(s) {
  const sug = s.diagnosis && s.diagnosis.suggested;
  if (!sug || !s.profileName) return;
  pushedFromShot = s.timestamp;
  lastCoffeeName = s.coffeeName || ""; lastCoffeeRoaster = "";
  openPush(s.profileName, s.profileSource || "community",
           {temperature: sug.temperature, yieldGrams: sug.yieldGrams});
}

async function assignShot(ts) {
  const id = $("activeSel").value || lastSavedId;
  if (!id) { sheet("beanSheet", true); return; }
  await fetch("/api/shots/assign", {method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({timestamp: ts, coffeeId: id})});
  shotSig = null;
  refresh();
}

async function toggleChart(ts) {
  const box = $("chart-" + ts);
  if (!box) return;
  if (box.innerHTML) { box.innerHTML = ""; return; }
  box.textContent = "…";
  try {
    const j = await (await fetch("/api/shots/trace", {method:"POST",
      headers:{"Content-Type":"application/json"}, body: JSON.stringify({timestamp: ts})})).json();
    box.innerHTML = j.trace ? shotChart(j.trace, j) : esc(j.error || "no trace");
  } catch (e) { box.textContent = String(e); }
}

// Two Y scales, because the numbers are not comparable: pressure and flow share
// a 0-12 left axis (bar and g/s land in the same range on this machine), weight
// gets its own right axis in grams. Both are labelled — an unlabelled curve is a
// shape, not a measurement.
function shotChart(tr, meta) {
  const t = tr.t || [];
  if (t.length < 2) return "";
  // Compact is the same renderer at card size — a second chart function would
  // be a second thing to keep honest.
  const small = meta && meta.compact;
  const W = 620, H = small ? 130 : 210, ML = 34, MR = small ? 12 : 36, MT = 12, MB = 26;
  const x0 = ML, x1 = W - MR, y0 = MT, y1 = H - MB;
  const t0 = t[0], tEnd = t[t.length - 1] || 1, span = (tEnd - t0) || 1;
  const X = v => x0 + (x1 - x0) * ((v - t0) / span);
  const Y = (v, hi) => y1 - (y1 - y0) * Math.min(1, Math.max(0, v / hi));

  const has = k => (tr[k] || []).some(v => v !== null && v !== undefined && v !== 0);
  const peak = k => Math.max(0, ...(tr[k] || []).filter(v => v !== null && v !== undefined));

  // Left axis holds bar and g/s; right axis holds grams, rounded to a round number.
  const LEFT_HI = Math.max(12, Math.ceil(Math.max(peak("pressure"), peak("flow")) / 3) * 3);
  // Only what is actually drawn on the right axis sets its scale — waterPumped
  // runs well above the yield and would squash the weight curve into the floor.
  const RIGHT_HI = Math.max(20, Math.ceil(peak("weight") / 20) * 20);

  const series = [
    {key:"pressure",       label:(meta && meta.commanded) ? "commanded pressure" : "pressure",
                                                 unit:"bar",  hi:LEFT_HI,  colour:"var(--accent)"},
    {key:"targetPressure", label:"target bar",   unit:"bar",  hi:LEFT_HI,  colour:"var(--accent)", dash:"4 3", faint:1},
    {key:"flow",           label:(meta && meta.commanded) ? "commanded flow"
                                  : (meta && meta.flowDerived) ? "flow (from weight)" : "flow",
                                                 unit:(meta && meta.commanded) ? "ml/s" : "g/s",
                                                 hi:LEFT_HI,  colour:"var(--good)"},
    {key:"targetFlow",     label:"target flow",  unit:"g/s",  hi:LEFT_HI,  colour:"var(--good)", dash:"4 3", faint:1},
    {key:"weight",         label:"weight",       unit:"g",    hi:RIGHT_HI, colour:"var(--ink)", right:1},
  ];

  let paths = "", legend = "";
  for (const sr of series) {
    if (!has(sr.key)) continue;          // absent, or a flat zero: not a measurement
    const vals = tr[sr.key];
    let d = "", pen = false;
    vals.forEach((v, i) => {
      if (v === null || v === undefined) { pen = false; return; }
      d += (pen ? "L" : "M") + X(t[i]).toFixed(1) + "," + Y(v, sr.hi).toFixed(1) + " ";
      pen = true;
    });
    paths += `<path d="${d}" fill="none" stroke="${sr.colour}" stroke-width="${sr.faint ? 1.1 : 1.8}"
      ${sr.dash ? `stroke-dasharray="${sr.dash}"` : ""} ${sr.faint ? 'opacity="0.45"' : ""}
      stroke-linejoin="round" stroke-linecap="round"/>`;
    legend += `<span><i style="background:${sr.colour}${sr.faint ? ";opacity:.45" : ""}"></i>${esc(sr.label)}
      <b>${peak(sr.key).toFixed(1)} ${esc(sr.unit)}</b></span>`;
  }
  if (!paths) return `<div class="muted" style="margin-top:10px">No curve — this shot recorded no readings.</div>`;

  // Four bands, so the left and right axes share their gridlines.
  const BANDS = 4;
  let grid = "", ticks = "";
  for (let i = 0; i <= BANDS; i++) {
    const y = y1 - (y1 - y0) * (i / BANDS);
    grid += `<line x1="${x0}" y1="${y.toFixed(1)}" x2="${x1}" y2="${y.toFixed(1)}"
      stroke="var(--line)" stroke-width="1"${i ? ' opacity="0.55"' : ""}/>`;
    ticks += `<text x="${x0 - 6}" y="${(y + 3.5).toFixed(1)}" text-anchor="end"
        class="ax">${(LEFT_HI * i / BANDS).toFixed(0)}</text>` +
      (small ? "" : `<text x="${x1 + 6}" y="${(y + 3.5).toFixed(1)}" text-anchor="start"
        class="ax">${(RIGHT_HI * i / BANDS).toFixed(0)}</text>`);
  }
  // Time ticks: every 10s, or every 5s on a short shot.
  const step = span <= 30 ? 5 : 10;
  for (let k = step; k <= span; k += step) {
    const px = X(t0 + k);
    grid += `<line x1="${px.toFixed(1)}" y1="${y0}" x2="${px.toFixed(1)}" y2="${y1}"
      stroke="var(--line)" stroke-width="1" opacity="0.45"/>`;
    ticks += `<text x="${px.toFixed(1)}" y="${y1 + 14}" text-anchor="middle" class="ax">${k}</text>`;
  }
  const axes = `<line x1="${x0}" y1="${y0}" x2="${x0}" y2="${y1}" stroke="var(--line)"/>` +
    (small ? "" : `<line x1="${x1}" y1="${y0}" x2="${x1}" y2="${y1}" stroke="var(--line)"/>`);
  const titles = `<text x="${x0 - 6}" y="${y0 - 3}" text-anchor="end" class="ax">${small ? "bar · ml/s" : "bar · g/s"}</text>` +
    (small ? "" : `<text x="${x1 + 6}" y="${y0 - 3}" text-anchor="start" class="ax">g</text>`) +
    `<text x="${((x0 + x1) / 2).toFixed(1)}" y="${H - 4}" text-anchor="middle" class="ax">seconds</text>`;

  return `<svg viewBox="0 0 ${W} ${H}" role="img"
      aria-label="Shot curve: pressure and flow against the left axis, weight against the right.">
      ${grid}${axes}${paths}${ticks}${titles}
    </svg><div class="legend">${legend}<span>${span.toFixed(1)}s total</span></div>`;
}

// ── power + settings ────────────────────────────────────────────────────
$("powerBtn").onclick = async () => {
  const b = $("powerBtn"), turningOn = b.textContent.indexOf("start") === 0;
  b.disabled = true; b.textContent = "…";
  try {
    const j = await (await fetch("/api/power", {method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({on: turningOn})})).json();
    if (j.error) alert(j.error);
  } catch (e) { alert(String(e)); }
  finally { b.disabled = false; refresh(); }
};
$("machineHostBtn").onclick = async () => {
  const host = $("machineHost").value.trim();
  if (!host) return;
  await fetch("/api/machine-host", {method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({host})});
  frameLoaded = false;
  refresh();
};

loadSaved();
loadProfiles();
refresh();
setInterval(refresh, 2000);
// The machine is usually off when the page loads; pick its profiles up
// once it comes on, then stop asking.
const profilePoll = setInterval(async () => {
  if (profileNames.machine.length) { clearInterval(profilePoll); return; }
  await loadProfiles();
  await loadMachineProfiles();
}, 30000);
showView("shot");   // always start where the work is
</script>
</body>
</html>
"""


# Names a home network hands out. Anything else needs GPA_ALLOWED_HOSTS.
_LOCAL_SUFFIXES = (".local", ".lan", ".home", ".home.arpa", ".internal", ".localhost")


def _is_local_name(host: str) -> bool:
    """Is this a name only someone on this network would type?

    Guards against DNS rebinding: a website can point its own domain at this
    box, and then its requests look same-origin. They still carry that domain.
    """
    host = host.lower().rstrip(".")
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    allowed = {h.strip().lower() for h in os.environ.get("GPA_ALLOWED_HOSTS", "").split(",") if h.strip()}
    return bool(host) and ("." not in host or host.endswith(_LOCAL_SUFFIXES) or host in allowed)


def refusal(headers) -> str | None:
    """Why a command must not run, or None if it may.

    There is no login: being on the network is the permission. But a browser on
    the network also runs other people's pages, and any of them can send a POST
    here. Without this, a web page could push a profile or switch a boiler on.

    A request with no Origin and no Sec-Fetch-Site didn't come from a browser
    page (curl, a script), so it is judged on Host alone.
    """
    host = (headers.get("Host") or "").strip().lower()
    try:
        name = urllib.parse.urlsplit(f"//{host}").hostname or ""
    except ValueError:
        name = ""
    if not _is_local_name(name):
        return (f"Refused: '{name}' isn't a local address. If it is yours, add it to "
                "GPA_ALLOWED_HOSTS.")
    origin = headers.get("Origin")
    if origin is not None:
        # Compared without the scheme so a TLS proxy in front still works.
        _, sep, rest = origin.strip().lower().partition("://")
        if not sep or rest != host:
            return "Refused: this request came from another website."
    elif (headers.get("Sec-Fetch-Site") or "same-origin").lower() not in ("same-origin", "none"):
        return "Refused: this request came from another website."
    return None


class _Handler(BaseHTTPRequestHandler):
    data_dir: pathlib.Path
    machine_host: str
    watcher: "capture.Watcher | None" = None
    power: "power.PowerGuard | None" = None

    def log_message(self, fmt, *args):  # quieter than the default
        log.debug("%s - %s", self.address_string(), fmt % args)

    def _send_json(self, obj, status=200):
        # ensure_ascii=False keeps Hebrew/Unicode readable over the wire.
        payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        if not length:
            return {}
        if length > _MAX_BODY_BYTES:
            raise ValueError("Request body too large.")
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            body = _PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            # No other site may frame this page and trick a click out of you.
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/api/coffees":
            self._send_json({"coffees": store.list_coffees(self.data_dir)})
        elif self.path == "/api/profiles":
            self._handle_profiles()
        elif self.path == "/api/machine":
            self._handle_machine()
        elif self.path == "/api/calibration":
            self._send_json(calibrate.coefficients(self.data_dir, write=True))
        elif self.path == "/api/machine-profiles":
            self._handle_machine_profiles()
        elif self.path == "/api/prefs":
            self._send_json(self._prefs_payload())
        else:
            self.send_error(404)

    def do_POST(self):
        why = refusal(self.headers)
        if why:
            log.warning("%s (%s from %s)", why, self.path, self.address_string())
            self.close_connection = True      # the body is left unread
            self._send_json({"error": why}, status=403)
            return
        try:
            if self.path == "/api/recommend":
                self._handle_recommend()
            elif self.path == "/api/apply":
                self._handle_apply()
            elif self.path == "/api/coffees/delete":
                self._handle_coffee_delete()
            elif self.path == "/api/extract":
                self._handle_extract()
            elif self.path == "/api/active-coffee":
                self._handle_active_coffee()
            elif self.path == "/api/shots/assign":
                self._handle_shot_assign()
            elif self.path == "/api/machine-host":
                self._handle_machine_host()
            elif self.path == "/api/power":
                self._handle_power()
            elif self.path == "/api/shots/rate":
                self._handle_shot_rate()
            elif self.path == "/api/shots/trace":
                self._handle_shot_trace()
            elif self.path == "/api/calibration":
                self._handle_calibration()
            elif self.path == "/api/simulate":
                self._handle_simulate()
            elif self.path == "/api/prefs":
                self._handle_prefs()
            else:
                self.send_error(404)
        except Exception as exc:  # never leak a stack trace to the browser
            log.exception("request failed")
            self._send_json({"error": f"Server error: {exc}"}, status=500)

    def _handle_recommend(self):
        self._touch_power()
        form = self._read_json()
        try:
            coffee = coffee_input.build_coffee(
                roast_level=form.get("roastLevel", ""),
                name=form.get("name", ""),
                roaster=form.get("roaster", ""),
                area=form.get("area", ""),
                altitude=coffee_input.parse_altitude(form.get("altitude", "")),
                variety=form.get("variety", ""),
                process=coffee_input.match_process(form.get("process", "")),
                roast_date=coffee_input.parse_roast_date(form.get("roastDate", "")),
                notes=form.get("notes", ""),
                is_blend=bool(form.get("isBlend")),
                robusta_percent=coffee_input.parse_percent(form.get("robustaPercent", "")),
            )
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=400)
            return

        # Remember this bean for next time (no-op if it has no name).
        store.save_coffee(self.data_dir, coffee)
        saved_id = store.record_slug(coffee["name"], coffee.get("roaster", "")) if coffee.get("name") else None

        profiles = engine.load_profiles(self.data_dir)
        rec = engine.recommend(coffee, profiles, self.data_dir)
        # Put the generated profile on disk under its own source, so pushing it
        # is the ordinary load-by-name path with the same preview, bounds check
        # and confirmation — there is no second way to reach the machine.
        if rec.get("generated"):
            machine.save_generated_profile(self.data_dir, rec["generated"]["profile"])
        self._send_json({"coffee": coffee, "recommendation": rec, "savedCoffeeId": saved_id})

    def _handle_coffee_delete(self):
        body = self._read_json()
        # Say whether it worked. Swallowing the result is how a delete button
        # that never deleted anything looked like a working one for a week.
        deleted = store.delete_coffee(self.data_dir, body.get("id", ""))
        self._send_json({"deleted": deleted, "coffees": store.list_coffees(self.data_dir)})

    def _handle_extract(self):
        body = self._read_json()
        image_b64 = body.get("imageBase64", "")
        media_type = body.get("mediaType", "image/jpeg")
        try:
            fields = vision.extract_coffee_from_image(image_b64, media_type)
        except (RuntimeError, ValueError) as exc:
            self._send_json({"error": str(exc)}, status=400)
            return
        self._send_json({"fields": fields})

    def _handle_machine(self):
        if self.watcher:
            snap = self.watcher.snapshot()
        else:
            snap = {"online": False, "capturing": False, "host": self.machine_host, "lastError": None}
        snap["recentShots"] = [shots.shot_summary(s) for s in shots.list_shots(self.data_dir)[:10]]
        # PowerGuard.snapshot() is redacted by construction — no local key here.
        snap["power"] = self.power.snapshot() if self.power else {"configured": False}
        # NOTE: deliberately no self.power.touch() — the page polls this every
        # 2s, so counting it as activity would disable the idle auto-off.
        self._send_json(snap)

    def _handle_profiles(self):
        """Profile names to choose between — the machine's, plus the local library.

        Read-only: a GET to /api/profiles/all, cached so this still answers with
        the machine switched off.
        """
        on_machine = machine.list_profiles(self.machine_host, self.data_dir)
        names = [p["name"] for p in on_machine]
        # Read the name out of each file rather than un-mangling the filename —
        # safe_filename is lossy ("IUIUIU_Classic__ZA_.json").
        library = set()
        for source in ("stock", "community"):
            d = self.data_dir / "profiles" / source
            for f in sorted(d.glob("*.json")) if d.exists() else []:
                try:
                    name = (json.loads(f.read_text()).get("name") or "").strip()
                except Exception:
                    continue
                if name:
                    library.add(name)
        self._send_json({"machine": on_machine, "names": names,
                         "library": sorted(library - set(names))})

    def _handle_shot_rate(self):
        """Attach a rating / notes / grind to a shot and diagnose it."""
        self._touch_power()
        body = self._read_json()
        ts = (body.get("timestamp") or "").strip()
        if not ts:
            self._send_json({"error": "No shot given."}, status=400)
            return
        updates = {}
        if body.get("rating") is not None:
            updates["rating"] = int(body["rating"])
        if body.get("notes") is not None:
            updates["notes"] = str(body["notes"]).strip() or None
        if body.get("grindSetting") is not None:
            updates["grindSetting"] = str(body["grindSetting"]).strip() or None
        if body.get("yieldGrams") is not None:
            raw_yield = str(body["yieldGrams"]).strip()
            try:
                updates["yieldGrams"] = round(float(raw_yield), 1) if raw_yield else None
            except ValueError:
                updates["yieldGrams"] = None
        # You may have brewed on a different profile than the one we suggested.
        # Correcting it here re-diagnoses against the profile that actually ran.
        chosen_profile = (body.get("profileName") or "").strip()
        if chosen_profile:
            updates["profileName"] = chosen_profile
            updates["profileSource"] = (
                machine.profile_source_of(self.data_dir, chosen_profile) or "machine"
            )
        shot = shots.annotate_shot(self.data_dir, ts, **updates)
        if shot is None:
            self._send_json({"error": "No shot with that timestamp."}, status=404)
            return

        # By name, in whichever library has it — a shot pulled on the machine's
        # own selection is sourced "machine", which no local library is named.
        profile = machine.resolve_profile(
            self.data_dir, shot.get("profileSource") or "", shot.get("profileName") or ""
        )
        history = [s for s in shots.list_shots(self.data_dir, shot.get("coffeeId"))
                   if s.get("timestamp") < ts]
        # The bean record qualifies a verdict: a blend can taste split without
        # anything being wrong with the puck, and an old bag explains astringency.
        coffee = store.load_by_shot_id(self.data_dir, shot.get("coffeeId"))
        result = diagnose.diagnose(shot, profile, history=history, coffee=coffee,
                                   data_dir=self.data_dir)
        stored = {
            "change": result["change"],
            "headline": result["headline"],
            "confidence": result["confidence"],
            "evidence": result["evidence"],
            "secondary": result["secondary"],
        }
        # Carry the concrete params through — this is what puts the push button
        # on a recipe verdict, and its absence is what keeps it off a grind one.
        if result.get("suggested"):
            stored["suggested"] = result["suggested"]
        shots.annotate_shot(self.data_dir, ts, diagnosis=stored)
        self._send_json({"diagnosis": result})

    def _prefs_payload(self) -> dict:
        current = prefs.load(self.data_dir)
        return {
            **current,
            "maxTemperatureOffsetC": prefs.MAX_TEMPERATURE_OFFSET_C,
            "maxRatioOffset": prefs.MAX_RATIO_OFFSET,
            "summary": prefs.describe(self.data_dir),
            # Which learned offsets your preference is currently standing in for.
            "supersedesCalibration": [
                field for field, offset in
                (("temperature", current["temperatureOffsetC"]), ("ratio", current["ratioOffset"]))
                if offset
            ],
        }

    def _handle_prefs(self):
        """Set the standing offsets. Bounded in prefs.py, never learned from."""
        body = self._read_json()
        if body.get("reset"):
            prefs.reset(self.data_dir)
        else:
            prefs.save(
                self.data_dir,
                temperatureOffsetC=body.get("temperatureOffsetC"),
                ratioOffset=body.get("ratioOffset"),
                enabled=body.get("enabled"),
            )
        self._send_json(self._prefs_payload())

    def _handle_simulate(self):
        """Every profile in the library, graded against one saved bean.

        Read-only, and it grades against exactly the target the recommendation is
        built from (engine.recipe_for) so the screen and the engine can't drift
        into answering different questions.
        """
        body = self._read_json()
        coffee = None
        if body.get("coffeeId"):
            record = store.load_by_shot_id(self.data_dir, body["coffeeId"])
            if record:
                # The stored record is used as-is rather than through
                # record_to_coffee, which re-tags the id with today's date. Shots
                # are filed under the bare slug, so the date-tagged form would
                # find no history at all.
                coffee = {k: v for k, v in record.items() if k not in ("savedAt", "file")}
        if coffee is None:
            try:
                coffee = coffee_input.build_coffee(
                    roast_level=body.get("roastLevel", ""),
                    name=body.get("name", ""),
                    roaster=body.get("roaster", ""),
                )
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=400)
                return
        if not coffee.get("roastLevel"):
            self._send_json({"error": "That bean has no roast level saved, so it "
                                      "can't be graded."}, status=400)
            return

        profiles = engine.load_profiles(self.data_dir)
        result = preview.compare(
            coffee, profiles, self.data_dir,
            raw_lookup=lambda p: machine.load_raw_profile(
                self.data_dir, p.get("source", "stock"), p.get("name", "")),
            reference=(body.get("reference") or None),
        )
        result["coffee"] = {"id": coffee.get("id"), "name": coffee.get("name"),
                            "roastLevel": coffee.get("roastLevel")}
        self._send_json(result)

    def _handle_calibration(self):
        """Switch calibration on or off. Nothing else here is writable.

        There is no endpoint that sets a coefficient: they are a pure function
        of the shot log, so the only meaningful control is whether they are
        consulted at all.
        """
        body = self._read_json()
        calibrate.set_enabled(self.data_dir, bool(body.get("enabled")))
        self._send_json(calibrate.coefficients(self.data_dir, write=True))

    def _handle_shot_trace(self):
        """One shot's curve, thinned for plotting. Read-only, local data only."""
        ts = (self._read_json().get("timestamp") or "").strip()
        shot = next((s for s in shots.list_shots(self.data_dir) if s.get("timestamp") == ts), None)
        if shot is None:
            self._send_json({"error": "No shot with that timestamp."}, status=404)
            return
        trace = diagnose.downsample_trace(shot.get("trace") or {})
        self._send_json({
            "trace": trace,
            "flowDerived": bool(trace.pop("flowDerived", False)),
            "source": shot.get("source") or {},
        })

    def _touch_power(self):
        """Mark deliberate activity so the idle auto-off backs off.

        Only real actions call this. The 2-second /api/machine poll must not, or
        an open browser tab would keep a mains boiler energised indefinitely.
        """
        if self.power:
            self.power.touch()

    def _handle_power(self):
        """Switch mains power to the machine. One click, no confirm (user's call);
        the 45-minute idle auto-off in PowerGuard is the compensating safeguard."""
        if not self.power or not self.power.snapshot()["configured"]:
            self._send_json({"error": "No smart plug configured. Run `recommend power setup`."},
                            status=400)
            return
        want = bool(self._read_json().get("on"))
        try:
            state = self.power.set(want)
        except power.PlugUnavailable as exc:
            self._send_json({"error": str(exc)}, status=502)
            return
        self._send_json({"on": state, **self.power.snapshot()})

    def _handle_machine_host(self):
        """Repoint the watcher at a new address without restarting the server.

        mDNS isn't resolvable everywhere, so being able to fix this from the
        phone that's standing next to the machine matters more than tidiness.
        """
        host = (self._read_json().get("host") or "").strip()
        if not host:
            self._send_json({"error": "No address given."}, status=400)
            return
        shots.set_machine_host(self.data_dir, host)
        type(self).machine_host = host
        if self.watcher:
            self.watcher.set_host(host)
        log.info("Machine address set to %s", host)
        self._send_json({"host": host})

    def _handle_active_coffee(self):
        self._touch_power()
        body = self._read_json()
        state = shots.set_active_coffee(
            self.data_dir,
            body.get("coffeeId", ""),
            body.get("coffeeName", ""),
            body.get("profileName", ""),
            body.get("profileSource", ""),
        )
        self._send_json({"activeCoffee": state})

    def _handle_shot_assign(self):
        self._touch_power()
        body = self._read_json()
        ok = shots.assign_shot(self.data_dir, body.get("timestamp", ""), body.get("coffeeId", ""))
        self._send_json({"ok": ok, "recentShots": [shots.shot_summary(s) for s in shots.list_shots(self.data_dir)[:10]]})

    def _handle_apply(self):
        self._touch_power()
        body = self._read_json()
        name = body.get("name", "")
        source = body.get("source", "")
        confirm = bool(body.get("confirm"))

        profile = machine.load_profile_file(self.data_dir, source, name)
        if profile is None:
            self._send_json(
                {"error": f"Profile '{name}' ({source}) not found in the synced library."},
                status=404,
            )
            return

        raw = machine.load_raw_profile(self.data_dir, source, name)
        new_name = machine.profile_name_for(body.get("coffeeName", ""), body.get("coffeeRoaster", "")) or name
        params = {
            "temperature": body.get("temperature"),
            "doseGrams": body.get("doseGrams"),
            "yieldGrams": body.get("yieldGrams"),
        }
        ok, bounds_msg = machine.check(profile)

        if not confirm:
            if raw is None:
                will = (
                    f"Can't push yet — the firmware version of '{name}' isn't stored locally. "
                    "Run `recommend sync` (re-sync) first."
                )
            else:
                body, summary = machine.build_push_body(raw, new_name, params)
                plan = self._push_plan(new_name, body)
                new_name = plan["name"]
                diff = machine.describe_diff(plan["diff"])
                if plan["action"] == "replace":
                    will = (f"Replaces '{plan['name']}' on {self.machine_host} — "
                            + (diff or "no measurable change")
                            + ". Same shot, new settings, so it overwrites rather than "
                              "leaving you two profiles with the same name.")
                elif plan["action"] == "newVersion":
                    will = (f"Creates '{plan['name']}' on {self.machine_host} — a different "
                            f"shot from '{plan['family'][-1]['name']}'"
                            + (f" ({diff})" if diff else "")
                            + ". Both stay on the machine.")
                else:
                    will = (
                        f"Import to {self.machine_host} as '{plan['name']}'"
                        + (f" — {summary}" if summary != "no parameter changes" else "")
                        + " and select it."
                    )
                # Always state the numbers actually being baked in. The
                # replace/newVersion wording describes the *shot*, and on its own
                # it would leave a temperature you just typed into the modal
                # unconfirmed anywhere on screen.
                if summary != "no parameter changes":
                    will += f" Sending {summary}."
            self._send_json(
                {
                    "profile": profile,
                    "bounds": bounds_msg,
                    "boundsOk": ok,
                    "newName": new_name,
                    "canPush": raw is not None,
                    "willDo": will,
                }
            )
            return

        if not ok:
            self._send_json({"message": bounds_msg}, status=200)
            return

        # Decide again at push time rather than trusting the name the browser
        # sends back: the machine may have changed since the preview, and this is
        # the call that actually writes to it.
        body, _ = machine.build_push_body(raw, new_name, params)
        plan = self._push_plan(new_name, body)
        result = machine.push_profile(self.machine_host, source, profile, raw, plan["name"],
                                      params, replace_ids=plan["replaceIds"])

        # Only after the push actually succeeded: remembering numbers that never
        # reached the machine would leave the bean pinned to a shot you didn't pull.
        remember = (body.get("rememberFor") or "").strip()
        if remember and result.get("status") == "pushed":
            saved = self._remember_for_bean(remember, params)
            if saved:
                result["remembered"] = saved
        result["action"] = plan["action"]
        result["name"] = plan["name"]
        self._send_json(result)

    def _remember_for_bean(self, coffee_id: str, params: dict) -> dict | None:
        """Pin these numbers to a saved bean, so the next recommendation opens there.

        Additive: three optional properties on the coffee record and nothing else
        touched. `engine._apply_overrides` reads them back as Stage 2c.
        """
        record = store.load_by_shot_id(self.data_dir, coffee_id)
        if record is None:
            return None
        pinned = {}
        if params.get("temperature") is not None:
            record["preferredTemperatureC"] = params["temperature"]
            pinned["temperature"] = params["temperature"]
        dose, yield_g = params.get("doseGrams"), params.get("yieldGrams")
        if dose:
            record["preferredDoseGrams"] = dose
            pinned["doseGrams"] = dose
        if dose and yield_g:
            # Stored as the ratio, not the yield: the ratio is what survives a
            # change of dose, and it is the form the engine reasons in.
            record["preferredRatio"] = engine._format_ratio(yield_g / dose)
            pinned["ratio"] = record["preferredRatio"]
        if not pinned:
            return None
        store.save_coffee(self.data_dir, record)
        return pinned

    def _push_plan(self, base_name: str, body: dict) -> dict:
        """Replace-or-new-version for this push, degrading to a plain create.

        An unreachable machine must not block a push preview, so a failure here
        falls back to the old behaviour — import under the base name.
        """
        try:
            return machine.plan_push(self.machine_host, base_name, body, self.data_dir)
        except Exception:
            log.exception("couldn't plan the push")
            return {"action": "create", "name": base_name, "replaceIds": [],
                    "version": 1, "diff": {"params": [], "structural": []}, "family": []}

    def _handle_machine_profiles(self):
        """Machine profiles grouped by bean, with what separates each version.

        The machine keeps a flat list of names and no history, so without this
        two profiles for the same bag are indistinguishable a month later.
        """
        fams: dict = {}
        for p in machine.list_profiles(self.machine_host, self.data_dir):
            base, version = machine.split_version(p["name"])
            fams.setdefault(base, []).append({**p, "version": version})

        out = []
        for base, members in sorted(fams.items()):
            members.sort(key=lambda m: (m["version"], m["id"]))
            versions, previous = [], None
            for m in members:
                body = machine.fetch_profile_body(self.machine_host, m["id"])
                entry = {"id": m["id"], "name": m["name"], "selected": m["selected"],
                         "version": m["version"], "diff": ""}
                if previous is not None and body is not None and previous[1] is not None:
                    entry["diff"] = machine.describe_diff(machine.diff_bodies(previous[1], body))
                    entry["diffFrom"] = previous[0]
                versions.append(entry)
                previous = (m["name"], body)
            duplicate = len({m["name"] for m in members}) < len(members)
            out.append({"base": base, "versions": versions, "duplicate": duplicate})
        self._send_json({"families": out})


def _fill_library(data_dir: pathlib.Path, watcher: "capture.Watcher",
                  stop: threading.Event, interval: float = 30.0) -> None:
    """Keep trying until both halves of the profile library have something in
    them. The machine may only be switched on tomorrow, so this waits for it."""
    next_community = 0.0
    while not stop.is_set():
        snap = watcher.snapshot()
        # Not during a shot: the machine has better things to do.
        reachable = snap["online"] and not snap["capturing"]
        skip = time.monotonic() < next_community
        if not skip:
            next_community = time.monotonic() + sync.COMMUNITY_RETRY_S
        ready = sync.fill_missing(data_dir, watcher.host if reachable else None, skip)
        if all(ready.values()):
            return
        stop.wait(interval)


def serve(host: str, port: int, data_dir: pathlib.Path, machine_host: str) -> None:
    """Start the local web UI (blocks until Ctrl-C)."""
    _Handler.data_dir = data_dir
    _Handler.machine_host = machine_host

    # Shot start/end/save and connection failures are logged at INFO; without
    # this the watcher runs completely silently and an unreachable machine looks
    # identical to an idle one. httpx logs every poll, so it stays at WARNING.
    logging.getLogger("advisor").setLevel(logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)

    # Background shot-capture watcher — records brews from the live machine.
    watcher = capture.Watcher(data_dir, machine_host)
    watcher.start()
    _Handler.watcher = watcher

    stopping = threading.Event()
    threading.Thread(target=_fill_library, args=(data_dir, watcher, stopping),
                     name="gaggiuino-library", daemon=True).start()

    # Mains power control via the smart plug, if one has been set up. The guard
    # cuts power after an idle period; it never switches anything at shutdown,
    # so restarting the service mid-session leaves the machine alone.
    guard = power.build_guard(data_dir)
    guard.start()
    _Handler.power = guard
    if guard.snapshot()["configured"]:
        print(f"Smart plug configured ({guard.plug.name}); auto-off after "
              f"{guard.idle_timeout / 60:.0f} min idle.")

    httpd = ThreadingHTTPServer((host, port), _Handler)
    url = f"http://{host}:{port}"
    print(f"Gaggiuino Profile Advisor — web UI running at {url}")
    print(f"Watching {machine_host} for shots in the background.")
    print("Open that address in your browser. Press Ctrl-C to stop.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping.")
    finally:
        stopping.set()
        watcher.stop()
        guard.stop()
        httpd.server_close()
