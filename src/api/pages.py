"""Server-rendered operator pages for Musicstream.

No build step, external assets, or frontend framework: the browser carries the
authenticated session cookie and same-origin mutation requests use the CSRF
marker required by :mod:`src.api.auth`.
"""
from __future__ import annotations

import html
from typing import Any, Optional

# (label, route, confirmation message or None). These remain the complete
# operator action set that was previously exposed by OperationsPanel.
OPS: list[tuple[str, list[tuple[str, str, Optional[str]]]]] = [
    ("Sync and discovery", [
        ("Sync", "/api/musicstream/sync", None),
        ("Saved albums", "/api/musicstream/saved-albums-sync", None),
        ("Followed artists", "/api/musicstream/followed-artists-sync", None),
        ("Liked artists", "/api/musicstream/liked-artists-expand", None),
        ("Discover weekly", "/api/musicstream/discover-weekly", None),
        ("Full backfill", "/api/musicstream/full-backfill", "Run the full Spotify backfill? This can take a long time."),
    ]),
    ("Recovery and integrity", [
        ("Requeue stale", "/api/musicstream/tracks/requeue-stale", "Requeue stale downloading tracks?"),
        ("Reset failed", "/api/musicstream/tracks/reset-failed", "Reset all failed tracks to pending?"),
        ("Upgrade pass", "/api/musicstream/upgrade-pass", "Requeue eligible downloads for the quality upgrade pass?"),
        ("Integrity", "/api/musicstream/integrity", "Run a full integrity scan in the background?"),
        ("Validate metadata", "/admin/validate-invalid-tracks", None),
        ("Inspect invalid", "/admin/cleanup-invalid-tracks?dry_run=true", None),
    ]),
    ("Storage and care", [
        ("Backup", "/api/musicstream/backup", None),
        ("Reconcile disk (dry run)", "/api/musicstream/reconcile-disk?dry_run=true", None),
        ("Inspect orphans", "/admin/cleanup-orphans?dry_run=true", None),
    ]),
]

_CSS = """
:root{color-scheme:light dark;--canvas:#f8f4ec;--surface:#fffdf8;--raised:#eee7dc;--ink:#252018;--muted:#655b50;--amber:#8a5700;--on-amber:#fffaf2;--positive:#166b3d;--danger:#b32d24;--border:#887d70;--focus:#005f73;--line:1px solid var(--border);--serif:Iowan Old Style,Georgia,serif;--sans:ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif}
@media(prefers-color-scheme:dark){:root{--canvas:#171511;--surface:#211d17;--raised:#2d2820;--ink:#f8f2e8;--muted:#c5b9a8;--amber:#e7ad45;--on-amber:#261a08;--positive:#8bd49d;--danger:#ffaaa0;--border:#786d5f;--focus:#ffe0a3}}
*{box-sizing:border-box}html{background:var(--canvas);scroll-behavior:smooth}body{margin:0;background:var(--canvas);color:var(--ink);font:400 15px/1.47 var(--sans)}button,input,select{font:inherit}button,a,input,select{min-height:2.75rem}a{color:inherit;text-decoration-color:var(--amber);text-decoration-thickness:1px;text-underline-offset:.22em}a:hover{text-decoration-thickness:2px}button{border:var(--line);border-radius:2px;background:transparent;color:var(--ink);padding:.56rem .82rem;cursor:pointer;text-align:left;transition:background-color .2s ease,color .2s ease,border-color .2s ease}button:hover{background:var(--raised)}button:disabled{cursor:wait;opacity:.62}button.primary{border-color:var(--amber);background:var(--amber);color:var(--on-amber);font-weight:700}button.danger{color:var(--danger);border-color:currentColor}.skip{position:absolute;left:1rem;top:-4rem;background:var(--amber);color:var(--on-amber);padding:.5rem .75rem;z-index:2}.skip:focus{top:1rem}.shell{width:min(1120px,calc(100% - 2rem));margin-inline:auto}.topbar{border-bottom:var(--line);padding:1.25rem 0 .75rem}.topbar .shell{display:flex;gap:1rem;align-items:baseline;justify-content:space-between;flex-wrap:wrap}.brand{font:600 1.5rem/1 var(--serif);text-decoration:none}.brand:hover{color:var(--amber)}nav{display:flex;gap:.35rem;flex-wrap:wrap}nav a{border-bottom:2px solid transparent;padding:.35rem .1rem;text-decoration:none}nav a[aria-current=true]{border-color:var(--amber)}main{padding:2.5rem 0 4rem}.view{animation:view-in .28s ease-out}.view[hidden]{display:none}h1,h2,h3,p{margin:0}h1{font:600 clamp(1.75rem,4vw,2.5rem)/1.1 var(--serif);letter-spacing:-.025em}h2{font:600 1.4rem/1.2 var(--serif);letter-spacing:-.01em}h3{font:700 .78rem/1.2 var(--sans);letter-spacing:.08em;text-transform:uppercase}.lede{color:var(--muted);margin-top:.6rem;max-width:65ch}.section{border-top:var(--line);padding:2rem 0}.section+.section{margin-top:2rem}.metric-grid,.split,.operation-grid{display:grid;gap:1.25rem}.metric-grid{grid-template-columns:repeat(3,minmax(0,1fr));margin:2rem 0}.metric{border-bottom:var(--line);padding-bottom:.9rem}.metric strong{display:block;font:600 clamp(1.65rem,3vw,2.4rem)/1 var(--serif);font-variant-numeric:tabular-nums}.metric span,.muted{color:var(--muted);font-size:.87rem}.progress{height:.7rem;background:var(--raised);margin-top:.8rem;overflow:hidden}.progress i{display:block;width:var(--progress);height:100%;background:var(--amber);transform-origin:left;transition:transform .36s ease-out}.split{grid-template-columns:repeat(2,minmax(0,1fr));border-top:var(--line);border-bottom:var(--line)}.split>section{padding:1.25rem 0}.split>section+section{border-left:var(--line);padding-left:1.25rem}.status-line{display:flex;gap:.55rem;align-items:baseline;flex-wrap:wrap}.dot{color:var(--positive)}.list{list-style:none;padding:0;margin:1rem 0 0}.list li{border-top:var(--line);padding:.7rem 0}.list button{display:flex;width:100%;gap:.75rem;justify-content:space-between;border:0;border-radius:0;padding:.25rem 0}.operation-grid{grid-template-columns:repeat(3,minmax(0,1fr));margin-top:1rem}.operation-grid section{border-top:var(--line);padding-top:.9rem}.operation-grid div{display:grid;gap:.5rem;margin-top:.8rem}.result{min-height:1.5rem;margin-top:1.25rem;color:var(--muted)}.result[data-kind=success]{color:var(--positive)}.result[data-kind=error]{color:var(--danger)}.toolbar,form{display:flex;gap:.75rem;align-items:end;flex-wrap:wrap;margin-top:1.25rem}.field{display:grid;gap:.32rem;min-width:min(100%,14rem)}label{font-weight:700}input,select{border:var(--line);border-radius:2px;background:var(--surface);color:var(--ink);padding:.55rem .65rem}input[type=search]{min-width:min(100%,24rem)}.table-wrap{overflow-x:auto;margin-top:1.25rem}table{border-collapse:collapse;width:100%;min-width:38rem;text-align:left}th,td{border-bottom:var(--line);padding:.72rem .5rem;vertical-align:top}th{color:var(--muted);font-size:.78rem;letter-spacing:.06em;text-transform:uppercase}td:last-child{text-align:right}.empty{border-top:var(--line);color:var(--muted);padding:1rem 0}.login{width:min(42rem,calc(100% - 2rem));margin:clamp(3rem,12vh,8rem) auto}.login .section{margin-top:2rem}.login form{align-items:stretch}.login .field{flex:1}.check{display:flex;gap:.45rem;align-items:center;font-weight:400}.check input{min-height:1rem}.detail{white-space:pre-wrap;overflow-wrap:anywhere;background:var(--raised);padding:1rem;margin-top:1rem}.hidden{display:none!important}:focus-visible{outline:2px solid var(--focus);outline-offset:3px}@media(max-width:720px){.shell{width:min(100% - 1.5rem,1120px)}.topbar{padding-top:1rem}.metric-grid,.split,.operation-grid{grid-template-columns:1fr}.split>section+section{border-left:0;border-top:var(--line);padding-left:0}.metric-grid{gap:.8rem}main{padding-top:1.75rem}table{min-width:32rem}}@media(prefers-reduced-motion:reduce){html{scroll-behavior:auto}*,*::before,*::after{animation-duration:1ms!important;transition-duration:1ms!important}}@keyframes view-in{from{opacity:.45;transform:translateY(.3rem)}to{opacity:1;transform:none}}
.topbar form{margin:0}.progress i{width:100%;transform:scaleX(var(--progress));transition:transform .36s ease-out}
""".strip()

_JS = """
const views=['overview','library','health','metrics','artwork','history'];
const text=value=>value===null||value===undefined||value===''?'—':String(value);
const stamp=value=>value?new Date(value).toLocaleString():'—';
function region(id,message,kind='info'){const node=document.getElementById(id);node.textContent=message;node.dataset.kind=kind;}
async function apiBody(path,options={}){const response=await fetch(path,options);let body={};try{body=await response.json();}catch(_){ }if(!response.ok||body.error)throw new Error(body.error||`Request failed (HTTP ${response.status})`);return body;}
async function api(path,options={}){const body=await apiBody(path,options);return body.data===undefined?body:body.data;}
async function mutate(button,path,label,resultId='op-result',method='POST'){const confirmation=button.dataset.confirm;if(confirmation&&!confirm(confirmation))return;button.disabled=true;region(resultId,`${label} is running…`);try{const data=await api(path,{method,headers:{'X-Requested-With':'fetch'}});region(resultId,data.status?`${label}: ${data.status}.`:`${label} started.`,'success');await pollJobs();}catch(error){region(resultId,`${label} failed: ${error.message}`,'error');}finally{button.disabled=false;}}
function show(node,message,kind='info'){node.replaceChildren();const p=document.createElement('p');p.className=kind==='error'?'empty result':'empty';p.textContent=message;node.append(p);}
function jobList(node,items){node.replaceChildren();if(!items.length){show(node,'No manual jobs yet.');return;}const list=document.createElement('ul');list.className='list';for(const job of items){const li=document.createElement('li'),button=document.createElement('button'),left=document.createElement('span'),right=document.createElement('span');button.type='button';button.dataset.jobId=job.job_id;left.textContent=job.kind;right.className='muted';right.textContent=`${job.status} · ${stamp(job.queued_at)}`;button.append(left,right);li.append(button);list.append(li);}node.append(list);}
async function pollStats(){try{const data=await api('/api/musicstream/stats');const pct=Math.max(0,Math.min(100,Number(data.progress_pct||0)));const bar=document.getElementById('bar-fill');bar.style.setProperty('--progress',String(pct/100));bar.parentElement.setAttribute('aria-valuenow',pct.toFixed(1));document.getElementById('pct').textContent=`${pct.toFixed(1)}% complete`;document.getElementById('counts').textContent=`${text(data.downloaded)} downloaded · ${text(data.pending)} pending · ${text(data.failed)} failed · ${text(data.active)} active`;region('overview-error','');}catch(error){region('overview-error',`Progress unavailable: ${error.message}`,'error');}}
async function pollJobs(){try{const data=await api('/api/musicstream/jobs?limit=3');jobList(document.getElementById('jobs'),data.items||[]);region('jobs-error','');}catch(error){region('jobs-error',`Runs unavailable: ${error.message}`,'error');}}
async function loadQueue(){const target=document.getElementById('queue-items'),status=document.getElementById('queue-status').value;show(target,'Loading queue…');try{const tracks=await api(`/api/musicstream/tracks?status=${encodeURIComponent(status)}&limit=5`);target.replaceChildren();if(!tracks.length){show(target,`No ${status} tracks.`);return;}const list=document.createElement('ul');list.className='list';for(const track of tracks){const li=document.createElement('li');li.textContent=`${text(track.artist)} — ${text(track.title)} · ${text(track.method)} · ${stamp(track.updated_at)}`;list.append(li);}target.append(list);}catch(error){show(target,`Queue unavailable: ${error.message}`,'error');}}
function renderLibrary(items){const target=document.getElementById('library-results');target.replaceChildren();if(!items.length){show(target,'No tracks match these filters.');return;}const wrap=document.createElement('div'),table=document.createElement('table'),head=document.createElement('thead'),row=document.createElement('tr');for(const label of ['Track','Artist','Album','Status','Format','Action']){const cell=document.createElement('th');cell.scope='col';cell.textContent=label;row.append(cell);}head.append(row);table.append(head);const body=document.createElement('tbody');for(const track of items){const tr=document.createElement('tr');for(const value of [track.title,track.artist,track.album,track.status,track.format]){const cell=document.createElement('td');cell.textContent=text(value);tr.append(cell);}const action=document.createElement('td'),button=document.createElement('button');button.type='button';button.dataset.trackId=track.id;button.dataset.trackAction=track.blocked?'unblock':'block';button.className=track.blocked?'':'danger';button.textContent=track.blocked?'Unblock':'Block';action.append(button);tr.append(action);body.append(tr);}table.append(body);wrap.className='table-wrap';wrap.append(table);target.append(wrap);}
let libraryPage=1;
async function loadLibrary(reset=false){if(reset)libraryPage=1;const form=document.getElementById('library-form'),target=document.getElementById('library-results'),data=new FormData(form),params=new URLSearchParams();for(const [key,value] of data.entries())if(value)params.set(key,value);params.set('page_size','50');params.set('page',String(libraryPage));show(target,'Loading library…');try{const result=await api(`/api/musicstream/library?${params}`);renderLibrary(result.items||[]);document.getElementById('library-summary').textContent=`${text(result.total)} tracks · page ${text(result.page)}`;document.getElementById('library-prev').disabled=libraryPage<=1;document.getElementById('library-next').disabled=libraryPage*result.page_size>=result.total;}catch(error){show(target,`Library unavailable: ${error.message}`,'error');}}
async function loadHealth(){const target=document.getElementById('health-results');show(target,'Loading health and runs…');try{const [health,timeline,jobs]=await Promise.all([api('/health/deep'),api('/api/musicstream/health/timeline?limit=5'),api('/api/musicstream/jobs?limit=20')]);target.replaceChildren();const summary=document.createElement('p');summary.className='status-line';summary.textContent=`Health: ${text(health.status)}${health.reasons?.length?` · ${health.reasons.join(', ')}`:''}`;target.append(summary);const snapshots=document.createElement('ul');snapshots.className='list';for(const item of timeline.items||[]){const li=document.createElement('li');li.textContent=`${stamp(item.snapshot_at)} · ${text(item.status)}`;snapshots.append(li);}target.append(snapshots);const runs=document.createElement('div');runs.id='health-jobs';jobList(runs,jobs.items||[]);target.append(runs);}catch(error){show(target,`Health unavailable: ${error.message}`,'error');}}
async function loadJob(id){const target=document.getElementById('job-detail');show(target,'Loading run detail…');try{const job=await api(`/api/musicstream/jobs/${encodeURIComponent(id)}`);target.replaceChildren();const detail=document.createElement('pre');detail.className='detail';detail.textContent=JSON.stringify(job,null,2);target.append(detail);}catch(error){show(target,`Run detail unavailable: ${error.message}`,'error');}}
async function loadMetrics(){const target=document.getElementById('metrics-results');show(target,'Loading provider metrics…');try{const response=await apiBody('/api/musicstream/metrics'),result=response.data||[],limiter=response.meta?.provider_limiter;target.replaceChildren();if(limiter){const line=document.createElement('p');line.className='muted';line.textContent=`Limiter: ${limiter.mode} · ${Object.entries(limiter.providers||{}).map(([name,row])=>`${name} gap ${row.current_gap_s}s · ${row.in_flight}/${row.max_inflight} inflight`).join(' · ')||'no provider activity'}`;target.append(line);}if(!result.length){show(target,'No provider attempts recorded.');return;}const list=document.createElement('ul');list.className='list';for(const row of result){const li=document.createElement('li');li.textContent=`${text(row.method)} · ${text(row.success)} success · ${text(row.fail)} failed · ${text(row.rate)}%`;list.append(li);}target.append(list);}catch(error){show(target,`Metrics unavailable: ${error.message}`,'error');}}
async function loadArtwork(){const target=document.getElementById('artwork-results');show(target,'Loading artwork report…');try{const report=await api('/api/artwork-report');target.replaceChildren();const summary=document.createElement('p');summary.textContent=`${text(report.database?.coverage_percentage)}% coverage · ${text(report.database?.missing_cover_art)} tracks missing cover art`;target.append(summary);for(const [label,rows] of [['Albums',report.missing_by_album],['Artists',report.missing_by_artist]]){const list=document.createElement('ul');list.className='list';const heading=document.createElement('li');heading.textContent=`Missing by ${label}`;list.append(heading);for(const row of rows||[]){const li=document.createElement('li');li.textContent=`${text(row.album||row.artist)} · ${text(row.count)}`;list.append(li);}target.append(list);}}catch(error){show(target,`Artwork report unavailable: ${error.message}`,'error');}}
let historyCursor=null;
async function loadHistory(append=false){if(append&&!historyCursor)return;const target=document.getElementById('history-results');if(!append)show(target,'Loading listening history…');try{const suffix=append&&historyCursor?`&cursor=${encodeURIComponent(historyCursor)}`:'';const result=await api(`/api/musicstream/listenbrainz-history?limit=50${suffix}`);if(!append)target.replaceChildren();const list=append?target.querySelector('ul'):document.createElement('ul');if(!append)list.className='list';if(!(result.items||[]).length&&!append){show(target,'No listens in the last 30 days.');}else{for(const item of result.items||[]){const li=document.createElement('li');li.textContent=`${stamp(item.listened_at)} · ${text(item.artist_name)} — ${text(item.track_name)}`;list.append(li);}if(!append)target.append(list);}historyCursor=result.next_cursor||null;document.getElementById('history-more').hidden=!historyCursor;document.getElementById('history-sync').textContent=result.sync?`Last sync: ${text(result.sync.status)} · ${text(result.sync.events_imported)} imported`:'No history sync has run yet.';}catch(error){show(target,`Listen history unavailable: ${error.message}`,'error');}}
async function refreshArtwork(form){const data=new FormData(form),mode=data.get('mode'),limit=data.get('limit'),dryRun=data.get('dry_run')?'1':'0';if(dryRun==='0'&&!confirm('Refresh artwork on disk? This applies changes to the media library.'))return;const button=form.querySelector('button');button.disabled=true;try{const result=await api(`/api/artwork-refresh?mode=${encodeURIComponent(mode)}&limit=${encodeURIComponent(limit)}&dry_run=${dryRun}`,{method:'POST',headers:{'X-Requested-With':'fetch'}});region('artwork-action',`Artwork refresh finished: ${JSON.stringify(result)}.`,'success');await loadArtwork();}catch(error){region('artwork-action',`Artwork refresh failed: ${error.message}`,'error');}finally{button.disabled=false;}}
function openView(){const view=location.hash.slice(1)||'overview';const active=views.includes(view)?view:'overview';for(const name of views){document.getElementById(name).hidden=name!==active;const link=document.querySelector(`[data-view="${name}"]`);if(link)link.setAttribute('aria-current',String(name===active));}if(active==='library')loadLibrary();if(active==='health')loadHealth();if(active==='metrics')loadMetrics();if(active==='artwork')loadArtwork();if(active==='history')loadHistory();}
document.addEventListener('click',async event=>{const operation=event.target.closest('button[data-route]');if(operation){await mutate(operation,operation.dataset.route,operation.textContent.trim());return;}const track=event.target.closest('button[data-track-id]');if(track){const blocking=track.dataset.trackAction==='block',title=blocking?'Block this track? It will stay out of downloads until you unblock it.':'Unblock this track and return it to pending downloads?';if(!confirm(title))return;await mutate(track,`/api/musicstream/tracks/${track.dataset.trackId}/${track.dataset.trackAction}`,track.textContent.trim(),'library-action');await loadLibrary();return;}const job=event.target.closest('button[data-job-id]');if(job)await loadJob(job.dataset.jobId);});
document.getElementById('library-form').addEventListener('submit',event=>{event.preventDefault();loadLibrary(true);});
document.getElementById('library-prev').addEventListener('click',()=>{libraryPage=Math.max(1,libraryPage-1);loadLibrary();});
document.getElementById('library-next').addEventListener('click',()=>{libraryPage+=1;loadLibrary();});
document.getElementById('queue-refresh').addEventListener('click',loadQueue);document.getElementById('queue-status').addEventListener('change',loadQueue);
document.getElementById('artwork-form').addEventListener('submit',event=>{event.preventDefault();refreshArtwork(event.currentTarget);});
document.getElementById('history-sync-button').addEventListener('click',async event=>{await mutate(event.currentTarget,'/api/musicstream/listenbrainz-history/sync','Listen history sync','history-action');await loadHistory();});
document.getElementById('history-delete').addEventListener('click',async event=>{event.currentTarget.dataset.confirm='Delete all stored ListenBrainz history? This cannot be undone.';await mutate(event.currentTarget,'/api/musicstream/listenbrainz-history','Delete listen history','history-action','DELETE');await loadHistory();});
document.getElementById('history-more').addEventListener('click',()=>loadHistory(true));
window.addEventListener('hashchange',openView);openView();pollStats();pollJobs();loadQueue();setInterval(pollStats,30000);setInterval(pollJobs,10000);
""".strip()


def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value))


def _operation_html() -> str:
    groups = []
    for heading, actions in OPS:
        buttons = "\n".join(
            f'<button type="button" data-route="{_esc(route)}"'
            + (f' data-confirm="{_esc(confirm)}"' if confirm else "")
            + f">{_esc(label)}</button>"
            for label, route, confirm in actions
        )
        groups.append(f"<section><h3>{_esc(heading)}</h3><div>{buttons}</div></section>")
    return "\n".join(groups)


def _job_html(jobs: list[dict[str, Any]]) -> str:
    if not jobs:
        return '<p class="empty">No manual jobs yet.</p>'
    rows = "\n".join(
        f'<li><button type="button" data-job-id="{_esc(job.get("job_id"))}">'
        f'<span>{_esc(job.get("kind"))}</span>'
        f'<span class="muted">{_esc(job.get("status"))} · {_esc(job.get("queued_at"))}</span>'
        "</button></li>"
        for job in jobs
    )
    return f'<ul class="list">{rows}</ul>'


def render_login(*, next_path: str = "/", error: str = "") -> str:
    error_html = (
        f'<p class="result" data-kind="error" role="alert">{_esc(error)}</p>' if error else ""
    )
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Musicstream login</title>
<style>{_CSS}</style></head><body><a class="skip" href="#login">Skip to login</a>
<header class="topbar"><div class="shell"><a class="brand" href="/">Musicstream</a><span class="muted">Operator access</span></div></header>
<main id="login" class="login"><h1>Access the collection console</h1>
<p class="lede">Use the daemon token for this local operator session.</p>{error_html}
<section class="section" aria-labelledby="daemon-login"><h2 id="daemon-login">Daemon login</h2>
<form method="post" action="/auth/token"><input type="hidden" name="next" value="{_esc(next_path)}">
<div class="field"><label for="token">Daemon API token</label><input id="token" type="password" name="token" autocomplete="current-password" required></div>
<button class="primary" type="submit">Sign in</button></form></section>
<section class="section" aria-labelledby="spotify-login"><h2 id="spotify-login">Spotify account</h2>
<p class="lede">Reconnect Spotify when its authorization needs human attention.</p>
<p class="toolbar"><a href="/auth/spotify/login">Re-authenticate Spotify</a></p></section>
</main></body></html>"""


def render_glance(
    *,
    stats: dict[str, Any],
    burn: dict[str, Any],
    health_status: str,
    auth: dict[str, Any],
    jobs: list[dict[str, Any]],
    banner: str = "",
    banner_is_error: bool = False,
) -> str:
    pct = max(0.0, min(100.0, float(stats.get("progress_pct") or 0)))
    progress = pct / 100
    eta = burn.get("eta_days_at_recent_rate")
    eta_line = f"~{eta:.1f} days" if isinstance(eta, (int, float)) else "Unavailable"
    hours = auth.get("token_hours_left")
    auth_line = _esc(auth.get("status", "unknown")) + (
        f" · token {hours:.1f}h left" if isinstance(hours, (int, float)) else ""
    )
    banner_html = (
        f'<p class="result" data-kind="{"error" if banner_is_error else "success"}" role="status">{_esc(banner)}</p>'
        if banner else ""
    )
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Musicstream operator console</title>
<style>{_CSS}</style></head><body><a class="skip" href="#main">Skip to content</a>
<header class="topbar"><div class="shell"><a class="brand" href="#overview">Musicstream</a>
<nav aria-label="Primary"><a data-view="overview" href="#overview">Overview</a><a data-view="library" href="#library">Library</a><a data-view="health" href="#health">Health</a><a data-view="metrics" href="#metrics">Metrics</a><a data-view="artwork" href="#artwork">Artwork</a><a data-view="history" href="#history">History</a></nav>
<form method="post" action="/auth/logout"><button type="submit">Log out</button></form></div></header>
<main id="main" class="shell">
<section id="overview" class="view" aria-labelledby="overview-title"><h1 id="overview-title">Collection status</h1>{banner_html}
<div class="metric-grid"><div class="metric"><strong id="pct">{pct:.1f}% complete</strong><span>Archive completion</span></div><div class="metric"><strong>{_esc(burn.get("rate_per_hour_recent"))}/hour</strong><span>Recent download rate</span></div><div class="metric"><strong>{_esc(eta_line)}</strong><span>Estimated remaining time</span></div></div>
<div class="progress" role="progressbar" aria-label="Archive completion" aria-valuemin="0" aria-valuemax="100" aria-valuenow="{pct:.1f}"><i id="bar-fill" style="--progress:{progress:.4f}"></i></div>
<p id="counts" class="muted">{_esc(stats.get("downloaded"))} downloaded · {_esc(stats.get("pending"))} pending · {_esc(stats.get("failed"))} failed · {_esc(stats.get("active"))} active</p><p id="overview-error" class="result" role="status"></p>
<div class="split section"><section aria-labelledby="health-title"><h2 id="health-title">Health</h2><p class="status-line"><span class="dot">●</span><span>{_esc(health_status)}</span></p><p class="muted">Spotify: {auth_line} · <a href="/auth/spotify/login">re-authenticate</a></p></section>
<section aria-labelledby="runs-title"><h2 id="runs-title">Recent runs</h2><div id="jobs">{_job_html(jobs)}</div><p id="jobs-error" class="result" role="status"></p></section></div>
<section class="section" aria-labelledby="queue-title"><h2 id="queue-title">Queue snapshot</h2><div class="toolbar"><div class="field"><label for="queue-status">Status</label><select id="queue-status"><option value="failed">Failed</option><option value="pending">Pending</option><option value="downloading">Downloading</option><option value="downloaded">Downloaded</option></select></div><button id="queue-refresh" type="button">Refresh queue</button></div><div id="queue-items"></div></section>
<section class="section" aria-labelledby="operations-title"><h2 id="operations-title">Operations</h2><div class="operation-grid">{_operation_html()}</div><p id="op-result" class="result" role="status" aria-live="polite"></p></section></section>
<section id="library" class="view" hidden aria-labelledby="library-title"><h1 id="library-title">Library</h1><p class="lede">Search the local collection and manage blocked tracks.</p><form id="library-form" class="toolbar"><div class="field"><label for="library-q">Search</label><input id="library-q" type="search" name="q"></div><div class="field"><label for="library-artist">Artist</label><input id="library-artist" name="artist"></div><div class="field"><label for="library-album">Album</label><input id="library-album" name="album"></div><div class="field"><label for="library-status">Status</label><select id="library-status" name="status"><option value="">Any</option><option>pending</option><option>downloaded</option><option>failed</option></select></div><div class="field"><label for="library-format">Format</label><input id="library-format" name="format" placeholder="mp3"></div><button class="primary" type="submit">Search library</button></form><p id="library-summary" class="result" role="status"></p><p id="library-action" class="result" role="status"></p><div id="library-results"></div><div class="toolbar"><button id="library-prev" type="button">Previous page</button><button id="library-next" type="button">Next page</button></div></section>
<section id="health" class="view" hidden aria-labelledby="health-view-title"><h1 id="health-view-title">Health and runs</h1><p class="lede">Recent service state, snapshots, and detailed manual-job results.</p><div id="health-results"></div><div id="job-detail"></div></section>
<section id="metrics" class="view" hidden aria-labelledby="metrics-title"><h1 id="metrics-title">Provider metrics</h1><p class="lede">Historical download outcomes by provider method.</p><div id="metrics-results"></div></section>
<section id="artwork" class="view" hidden aria-labelledby="artwork-title"><h1 id="artwork-title">Artwork</h1><p class="lede">Inspect artwork coverage and run a bounded refresh.</p><div id="artwork-results"></div><form id="artwork-form" class="toolbar"><div class="field"><label for="artwork-mode">Mode</label><select id="artwork-mode" name="mode"><option value="missing">Missing only</option><option value="all">All tracks</option></select></div><div class="field"><label for="artwork-limit">Limit</label><input id="artwork-limit" name="limit" type="number" min="1" value="10"></div><label class="check"><input name="dry_run" type="checkbox" checked> Dry run</label><button class="primary" type="submit">Refresh artwork</button></form><p id="artwork-action" class="result" role="status"></p></section>
<section id="history" class="view" hidden aria-labelledby="history-title"><h1 id="history-title">Listen history</h1><p class="lede">The last 30 days of ListenBrainz history.</p><div class="toolbar"><button id="history-sync-button" class="primary" type="button">Sync now</button><a href="/api/musicstream/listenbrainz-history/export?format=json">Export JSON</a><a href="/api/musicstream/listenbrainz-history/export?format=csv">Export CSV</a><button id="history-delete" class="danger" type="button">Delete all</button></div><p id="history-sync" class="result" role="status"></p><p id="history-action" class="result" role="status"></p><div id="history-results"></div><button id="history-more" type="button" hidden>Load more</button></section>
</main><script>{_JS}</script></body></html>"""
