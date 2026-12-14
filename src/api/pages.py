"""Minimal server-rendered pages (T3.1v2): glance, ops buttons, login.

No build step, no external assets, no framework JS: inline CSS plus a
small vanilla-JS poller. The browser carries auth in the HttpOnly
`session` cookie (see src/api/auth.py); fetch() sends it automatically
on same-origin requests, and ops POSTs add X-Requested-With: fetch.
"""
from __future__ import annotations

import html
from typing import Any, Optional

# (label, route, confirm message or None) - mirrors the former React
# OperationsPanel button set (frontend/src/components/OperationsPanel.tsx).
OPS: list[tuple[str, str, Optional[str]]] = [
    ("Sync", "/api/musicstream/sync", None),
    ("Full backfill", "/api/musicstream/full-backfill", "Run the full Spotify backfill? This can take a long time."),
    ("Saved albums", "/api/musicstream/saved-albums-sync", None),
    ("Followed artists", "/api/musicstream/followed-artists-sync", None),
    ("Liked artists", "/api/musicstream/liked-artists-expand", None),
    ("Integrity", "/api/musicstream/integrity", "Run a full integrity scan in the background?"),
    ("Backup", "/api/musicstream/backup", None),
    ("Requeue stale", "/api/musicstream/tracks/requeue-stale", "Requeue stale downloading tracks?"),
    ("Reset failed", "/api/musicstream/tracks/reset-failed", "Reset all failed tracks to pending?"),
    ("Upgrade pass", "/api/musicstream/upgrade-pass", "Requeue eligible downloads for the quality upgrade pass?"),
    ("Discover weekly", "/api/musicstream/discover-weekly", None),
    ("Validate metadata", "/admin/validate-invalid-tracks", None),
    ("Inspect orphans", "/admin/cleanup-orphans?dry_run=true", None),
    ("Inspect invalid", "/admin/cleanup-invalid-tracks?dry_run=true", None),
    ("Reconcile disk (dry run)", "/api/musicstream/reconcile-disk?dry_run=true", None),
]

_CSS = """
body{font-family:system-ui,sans-serif;background:#0b1220;color:#e2e8f0;margin:2rem auto;max-width:56rem;padding:0 1rem}
h1{font-size:1.25rem} h2{font-size:.85rem;text-transform:uppercase;letter-spacing:.1em;color:#94a3b8}
.bar{height:1.1rem;background:#1e293b;border-radius:.5rem;overflow:hidden}
.bar>i{display:block;height:100%;background:#22d3ee}
button{background:#1e293b;color:#e2e8f0;border:1px solid #334155;border-radius:.4rem;padding:.45rem .8rem;margin:.15rem;cursor:pointer}
button:hover{background:#273449} a{color:#22d3ee}
.muted{color:#94a3b8;font-size:.85rem} .err{color:#f87171} .ok{color:#4ade80}
input[type=password]{padding:.5rem;border-radius:.4rem;border:1px solid #334155;background:#0f172a;color:#e2e8f0}
form{display:flex;gap:.5rem;flex-wrap:wrap;align-items:center}
""".strip()

_JS = """
async function pollStats(){
  try{
    const r=await fetch('/api/musicstream/stats'); const j=await r.json(); const d=j.data||{};
    const pct=Math.max(0,Math.min(100,Number(d.progress_pct||0)));
    document.getElementById('bar-fill').style.width=pct+'%';
    document.getElementById('pct').textContent=pct.toFixed(1)+'% complete';
    document.getElementById('counts').textContent=
      'downloaded '+(d.downloaded??'-')+' / total '+(d.total_tracks??'-')+
      ' | pending '+(d.pending??'-')+' failed '+(d.failed??'-')+' active '+(d.active??'-');
  }catch(e){}
}
async function pollJobs(){
  try{
    const r=await fetch('/api/musicstream/jobs?limit=3'); const j=await r.json();
    const items=(j.data&&j.data.items)||[];
    document.getElementById('jobs').textContent=items.length?
      items.map(x=>x.kind+' '+x.status+' ('+x.queued_at+')').join(' | '):'No manual jobs yet.';
  }catch(e){}
}
document.addEventListener('click',async(ev)=>{
  const b=ev.target.closest('button[data-route]'); if(!b) return;
  const msg=b.getAttribute('data-confirm');
  if(msg && !confirm(msg)) return;
  const out=document.getElementById('op-result'); out.textContent=b.textContent+' ...';
  try{
    const r=await fetch(b.getAttribute('data-route'),{method:'POST',headers:{'X-Requested-With':'fetch'}});
    const j=await r.json().catch(()=>({}));
    out.textContent=b.textContent+': HTTP '+r.status+(j.error?' - '+j.error:' '+(j.data&&j.data.status?j.data.status:'started'));
  }catch(e){out.textContent=b.textContent+' failed: '+e;}
  pollJobs();
});
setInterval(pollStats,30000); setInterval(pollJobs,10000); pollStats(); pollJobs();
""".strip()


def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value))


def render_login(*, next_path: str = "/", error: str = "") -> str:
    err = f'<p class="err">{_esc(error)}</p>' if error else ""
    return f"""<!doctype html><html><head><meta charset="utf-8"><title>musicstream login</title>
<style>{_CSS}</style></head><body>
<h1>musicstream</h1>
{err}
<h2>Daemon login</h2>
<form method="post" action="/auth/token">
<input type="hidden" name="next" value="{_esc(next_path)}">
<input type="password" name="token" placeholder="DAEMON_API_TOKEN" autocomplete="current-password" required>
<button type="submit">Log in</button>
</form>
<h2>Spotify</h2>
<p><a href="/auth/spotify/login"><button type="button">Re-login to Spotify</button></a></p>
<p class="muted">Spotify re-login does not need the daemon token (OAuth bootstrap).</p>
</body></html>"""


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
    eta = burn.get("eta_days_at_recent_rate")
    eta_line = f"ETA ~{eta:.1f} days at recent rate" if isinstance(eta, (int, float)) else ""
    hours = auth.get("token_hours_left")
    auth_line = (
        f"Spotify: {_esc(auth.get('status', 'unknown'))}"
        + (f", token {hours:.1f}h left" if isinstance(hours, (int, float)) else "")
    )
    banner_html = ""
    if banner:
        cls = "err" if banner_is_error else "ok"
        banner_html = f'<p class="{cls}">{_esc(banner)}</p>'
    jobs_line = (
        " | ".join(f"{_esc(j.get('kind'))} {_esc(j.get('status'))} ({_esc(j.get('queued_at'))})" for j in jobs)
        or "No manual jobs yet."
    )
    buttons = "\n".join(
        f'<button type="button" data-route="{_esc(route)}"'
        + (f' data-confirm="{_esc(confirm)}"' if confirm else "")
        + f">{_esc(label)}</button>"
        for label, route, confirm in OPS
    )
    return f"""<!doctype html><html><head><meta charset="utf-8"><title>musicstream</title>
<style>{_CSS}</style></head><body>
<h1>musicstream glance</h1>
{banner_html}
<div class="bar"><i id="bar-fill" style="width:{pct:.1f}%"></i></div>
<p><span id="pct">{pct:.1f}% complete</span> <span class="muted" id="counts">downloaded {_esc(stats.get('downloaded'))} / total {_esc(stats.get('total_tracks'))} | pending {_esc(stats.get('pending'))} failed {_esc(stats.get('failed'))} active {_esc(stats.get('active'))}</span></p>
<p class="muted">{_esc(eta_line)} | Health: {_esc(health_status)} | {auth_line}
<a href="/auth/spotify/login">Re-login to Spotify</a> |
<form method="post" action="/auth/logout" style="display:inline"><button type="submit">Log out</button></form></p>
<h2>Last jobs</h2><p id="jobs" class="muted">{jobs_line}</p>
<h2>Daily ops</h2>
<div>{buttons}</div>
<p id="op-result" class="muted"></p>
<script>{_JS}</script>
</body></html>"""
