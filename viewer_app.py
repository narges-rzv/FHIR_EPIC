# viewer_app.py
import os
import json
import html
import re
from pathlib import Path
from flask import Flask, request, redirect, url_for, send_file, abort, render_template_string, session, Response
from jinja2 import DictLoader
from datetime import datetime, timezone


app = Flask(__name__)
app.secret_key = "dev-only-change-me"  # needed for session

# Default starting point (change if you like)
DEFAULT_ROOT = str(Path.cwd() / "downloads")

# ---- Utilities ----
def get_root():
    root = session.get("root_dir") or DEFAULT_ROOT
    root = os.path.abspath(root)
    return root

def set_root(new_root):
    p = os.path.abspath(new_root)
    if not os.path.isdir(p):
        raise ValueError(f"Not a directory: {new_root}")
    session["root_dir"] = p

def safe_join(root, relpath):
    root = os.path.abspath(root)
    target = os.path.abspath(os.path.join(root, relpath or ""))
    if os.path.commonpath([root, target]) != root:
        abort(403)
    return target

def list_dir(root, subdir=""):
    root = os.path.abspath(root)
    current = safe_join(root, subdir)
    if not os.path.isdir(current):
        abort(404)
    entries = []
    for name in sorted(os.listdir(current), key=str.lower):
        full = os.path.join(current, name)
        rel = os.path.relpath(full, root)
        entries.append({
            "name": name,
            "rel": rel,
            "is_dir": os.path.isdir(full),
            "size": os.path.getsize(full) if os.path.isfile(full) else None
        })
    return entries

def ext_of(path):
    return Path(path).suffix.lower()

_HTML_SIG = re.compile(r"<\s*(html|body|div|span|p|table|section|article)\b", re.I)
_HTML_TAG = re.compile(r"<\s*([a-zA-Z][\w:-]*)\b", re.I)
_COMMON_TAGS = {
    # catch the usual suspects + br/hr which many notes use exclusively
    "html","head","body","div","span","p","br","hr","table","thead","tbody","tr","td","th",
    "ul","ol","li","section","article","header","footer","h1","h2","h3","h4","h5","h6",
    "pre","code","em","strong","b","i","u","a","img","iframe"
}
def _multi_unescape(s: str, times: int = 3) -> str:
    out = s
    for _ in range(times):
        new = html.unescape(out)
        if new == out:
            break
        out = new
    return out

def looks_like_html(text: str) -> bool:
    """
    Be lenient:
    - Unescape entities up to 3 times (handles &amp;lt;div&amp;gt;)
    - HTML if we see any common tag (including <br>)
    """
    raw = _multi_unescape(text)
    # quick win for <br>-only content
    if "<br" in raw.lower() or "<hr" in raw.lower():
        return True
    m = _HTML_TAG.search(raw)
    return bool(m and m.group(1).lower() in _COMMON_TAGS)

# ==== DIGEST HELPERS ====

_RANGE_SEP = re.compile(r"\s+[–-]\s+")  # matches "start – end" or "start - end"

def _pick_start_of_range(date_str: str) -> str:
    if not isinstance(date_str, str):
        return date_str
    parts = _RANGE_SEP.split(date_str.strip())
    return parts[0] if parts else date_str

def _parse_iso_like(dt_str: str):
    """
    Best-effort parser for common FHIR date/time strings.
    Always returns a TZ-AWARE datetime in UTC when parsing succeeds.
    Supports:
      YYYY, YYYY-MM, YYYY-MM-DD,
      YYYY-MM-DDTHH:MM[:SS][.fff][Z|±HH:MM]
    """
    if not dt_str:
        return None

    # If we ever get a range like "start – end", take the start
    s = _pick_start_of_range(str(dt_str)).strip()

    # Normalize space to 'T' (some feeds give "YYYY-MM-DD HH:MM")
    if " " in s and "T" not in s:
        s = s.replace(" ", "T", 1)

    # Normalize trailing Z
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"

    def _ensure_aware_utc(d: datetime) -> datetime:
        # Make every datetime tz-aware in UTC
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        else:
            d = d.astimezone(timezone.utc)
        return d

    # Try the built-in ISO parser first
    try:
        d = datetime.fromisoformat(s)
        return _ensure_aware_utc(d)
    except Exception:
        pass

    # Date-only variants
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return _ensure_aware_utc(datetime.fromisoformat(s))
    if re.fullmatch(r"\d{4}-\d{2}", s):
        return _ensure_aware_utc(datetime.fromisoformat(s + "-01"))
    if re.fullmatch(r"\d{4}", s):
        return _ensure_aware_utc(datetime.fromisoformat(s + "-01-01"))

    # Strip overly long fractional seconds if present (keep at most 6)
    m = re.match(r"(.*\.\d{1,6})(\d+)([+-].*)$", s)
    if m:
        s = m.group(1) + m.group(3)

    # Try a few common layouts
    formats = [
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%dT%H:%M%z",
        "%Y-%m-%dT%H:%M:%S",   # naive
        "%Y-%m-%dT%H:%M",      # naive
        "%Y-%m-%d",            # date only
    ]
    for fmt in formats:
        try:
            d = datetime.strptime(s, fmt)
            return _ensure_aware_utc(d)
        except Exception:
            continue

    return None

def _sort_key_from_date(date_str, order="desc"):
    dt = _parse_iso_like(date_str)
    if dt is None:
        # Put undated entries at the end for both orders
        return (1, datetime.min.replace(tzinfo=timezone.utc))
    return (0, dt)

def _norm(s):  # safe short text
    if s is None:
        return ""
    if isinstance(s, (int, float)):
        return str(s)
    return str(s).strip()

def _d(v):
    # pick a reasonable date field and make it short
    for k in ["effectiveDateTime","issued","authoredOn","occurrenceDateTime",
              "recordedDate","onsetDateTime","performedDateTime","date"]:
        if isinstance(v, dict) and v.get(k):
            return v.get(k)
    if isinstance(v, dict) and v.get("period"):
        p = v["period"]
        return f"{p.get('start','?')} – {p.get('end','?')}"
    return None

def _codeable_codings(cc):
    """Return [(system, code, display)] from CodeableConcept or list."""
    out = []
    if not cc: return out
    if isinstance(cc, list):
        for sub in cc: out += _codeable_codings(sub)
        return out
    codings = cc.get("coding", [])
    for c in codings:
        out.append((c.get("system",""), c.get("code",""), c.get("display","")))
    # if no codings, still try text
    if not codings and cc.get("text"):
        out.append(("", "", cc["text"]))
    return out

def _first_code(cc):
    cs = _codeable_codings(cc)
    return cs[0] if cs else ("","","")

def _qty(q):
    if not isinstance(q, dict): return _norm(q)
    v = q.get("value"); u = q.get("unit") or q.get("code") or q.get("system","")
    if v is None: return ""
    return f"{v} {u}".strip()

def _obs_value(obs):
    for k in ["valueQuantity","valueString","valueCodeableConcept","valueInteger","valueBoolean"]:
        if k in obs:
            if k == "valueQuantity": return _qty(obs[k])
            if k == "valueCodeableConcept":
                _,_,disp = _first_code(obs[k]); return disp or obs[k].get("text","")
            return _norm(obs[k])
    # components?
    comps = obs.get("component",[])
    if comps:
        parts = []
        for c in comps:
            _,_,name = _first_code(c.get("code",{}))
            val = _obs_value(c)
            parts.append(f"{name or 'component'}: {val}")
        return "; ".join([p for p in parts if p])
    return ""

def _row(cells):
    tds = "".join(f"<td>{html.escape(_norm(x))}</td>" for x in cells)
    return f"<tr>{tds}</tr>"

def _ref_parts(ref: str):
    """Return (resourceType, id) from 'ResourceType/id' or (None, None)."""
    if not isinstance(ref, str):
        return (None, None)
    if "/" in ref:
        rt, rid = ref.split("/", 1)
        return (rt, rid)
    return (None, None)

def _make_resolver(obj):
    """
    Build a resolver for references in a Bundle (by fullUrl or by 'Resource/id').
    Returns a function like resolve(ref_str) -> resource dict or None.
    """
    index = {}
    if isinstance(obj, dict) and obj.get("resourceType") == "Bundle":
        for e in obj.get("entry", []):
            res = e.get("resource")
            if not isinstance(res, dict):
                continue
            # by resourceType/id
            rt = res.get("resourceType")
            rid = res.get("id")
            if rt and rid:
                index[(rt, rid)] = res
            # by fullUrl
            fu = e.get("fullUrl")
            if fu:
                index[fu] = res

    def resolve(ref: str):
        if not ref:
            return None
        # absolute fullUrl?
        if ref in index:
            return index[ref]
        # relative 'Resource/id'?
        rt, rid = _ref_parts(ref)
        if rt and rid:
            return index.get((rt, rid))
        return None

    return resolve

def _digest_one(res, resolve=None):
    """Return list of [date, type, system, code, display, value/summary] rows for a single resource."""
    rt = res.get("resourceType","")
    rows = []

    # Observation (labs, vitals, social history)
    if rt == "Observation":
        date = res.get("issued") or res.get("effectiveDateTime") or _d(res)
        sys, code, disp = _first_code(res.get("code",{}))
        val = _obs_value(res)
        rows.append([date, "Observation", sys, code, disp, val])
        return rows

    # DiagnosticReport
    if rt == "DiagnosticReport":
        date = res.get("issued") or res.get("effectiveDateTime") or _d(res)
        sys, code, disp = _first_code(res.get("code",{}))
        concl = res.get("conclusion","")
        if not concl and res.get("result"): concl = f"{len(res['result'])} result(s)"
        rows.append([date, "DiagnosticReport", sys, code, disp, concl])
        return rows

    # Condition
    if rt == "Condition":
        date = res.get("recordedDate") or res.get("onsetDateTime") or _d(res)
        sys, code, disp = _first_code(res.get("code",{}))
        status = (res.get("clinicalStatus",{}) or {}).get("text") or (res.get("clinicalStatus",{}).get("coding",[{}])[0].get("code",""))
        rows.append([date, "Condition", sys, code, disp, status])
        return rows

    # MedicationRequest (orders) — handle medicationCodeableConcept, medicationReference.display,
    # contained Medication via '#id', and referenced Medication via resolver(Bundle)
    if rt == "MedicationRequest":
        date = res.get("authoredOn") or _d(res)

        med_cc  = res.get("medicationCodeableConcept")
        med_ref = res.get("medicationReference")

        sys = code = disp = ""
        # 1) medicationCodeableConcept
        if med_cc:
            sys, code, disp = _first_code(med_cc)
            if not disp:
                disp = med_cc.get("text","")

        # 2) medicationReference
        if not disp and med_ref:
            # a) if a display is present on the reference, use it
            disp = med_ref.get("display","") or disp
            ref = med_ref.get("reference")

            # b) contained Medication '#id'
            if ref and ref.startswith("#"):
                cid = ref[1:]
                for c in res.get("contained", []):
                    if isinstance(c, dict) and c.get("resourceType") == "Medication" and c.get("id") == cid:
                        ms, mc, md = _first_code(c.get("code",{}))
                        sys = sys or ms
                        code = code or mc
                        if not disp:
                            disp = md or c.get("code",{}).get("text","")
                        break

            # c) referenced Medication in Bundle (via resolver)
            elif ref and resolve:
                mres = resolve(ref)
                if isinstance(mres, dict) and mres.get("resourceType") == "Medication":
                    ms, mc, md = _first_code(mres.get("code",{}))
                    sys = sys or ms
                    code = code or mc
                    if not disp:
                        disp = md or mres.get("code",{}).get("text","")

        # dosage summary
        dsum = []
        for di in res.get("dosageInstruction",[]):
            if di.get("text"):
                dsum.append(di["text"])
            else:
                dose = _qty((di.get("doseAndRate") or [{}])[0].get("doseQuantity",{}))
                freq = di.get("timing",{}).get("code",{}).get("text") or ""
                route = (di.get("route",{}).get("coding") or [{}])[0].get("display","")
                piece = " ".join([p for p in [dose, route, freq] if p])
                if piece: dsum.append(piece)
        val = "; ".join(dsum) or res.get("status","")

        rows.append([date, "MedicationRequest", sys, code, disp, val])
        return rows

    # Medication
    if rt == "Medication":
        date = _d(res) or ""
        sys, code, disp = _first_code(res.get("code",{}))
        rows.append([date, "Medication", sys, code, disp, res.get("status","")])
        return rows

    # Procedure
    if rt == "Procedure":
        date = res.get("performedDateTime") or _d(res)
        sys, code, disp = _first_code(res.get("code",{}))
        rows.append([date, "Procedure", sys, code, disp, res.get("status","")])
        return rows

    # Immunization
    if rt == "Immunization":
        date = res.get("occurrenceDateTime") or _d(res)
        sys, code, disp = _first_code(res.get("vaccineCode",{}))
        rows.append([date, "Immunization", sys, code, disp, res.get("status","")])
        return rows

    # AllergyIntolerance
    if rt == "AllergyIntolerance":
        date = res.get("recordedDate") or _d(res)
        sys, code, disp = _first_code(res.get("code",{}))
        crit = res.get("criticality","")
        rows.append([date, "Allergy", sys, code, disp, crit])
        return rows

    # Encounter
    if rt == "Encounter":
        date = _d(res) or ""
        sys, code, disp = _first_code((res.get("type") or [{}])[0])
        summary = f"{res.get('status','')} {res.get('class',{}).get('code','')}".strip()
        rows.append([date, "Encounter", sys, code, disp, summary])
        return rows

    # CarePlan, Goal, Device, DocumentReference
    if rt == "CarePlan":
        date = _d(res) or ""
        sys, code, disp = _first_code((res.get("category") or [{}])[0])
        rows.append([date, "CarePlan", sys, code, disp or res.get("title",""), res.get("status","")])
        return rows

    if rt == "Goal":
        date = _d(res) or ""
        desc = (res.get("description") or {}).get("text","")
        rows.append([date, "Goal", "", "", "", desc])
        return rows

    if rt == "Device":
        date = _d(res) or ""
        sys, code, disp = _first_code(res.get("type",{}))
        rows.append([date, "Device", sys, code, disp, res.get("status","")])
        return rows

    if rt == "DocumentReference":
        date = res.get("date") or _d(res)
        sys, code, disp = _first_code(res.get("type",{}))
        kinds = ", ".join(a.get("attachment",{}).get("contentType","") for a in res.get("content",[]))
        rows.append([date, "DocumentReference", sys, code, disp, kinds])
        return rows

    # Fallback
    date = _d(res) or ""
    sys, code, disp = _first_code(res.get("code",{}) or res.get("type",{}))
    rows.append([date, rt or "Resource", sys, code, disp, ""])
    return rows


def digest_resource_or_bundle(obj):
    """Return HTML table for a single resource or a Bundle."""
    rows = []
    resolve = _make_resolver(obj)  # NEW
    if isinstance(obj, dict) and obj.get("resourceType") == "Bundle":
        for e in obj.get("entry", []):
            res = e.get("resource", {})
            if isinstance(res, dict):
                rows += _digest_one(res, resolve=resolve)  # pass resolver
    elif isinstance(obj, dict):
        rows += _digest_one(obj, resolve=resolve)
    else:
        return "<p>Not a FHIR resource.</p>"

    head = "<tr><th>Date/Time</th><th>Type</th><th>System</th><th>Code</th><th>Display</th><th>Value / Summary</th></tr>"
    body = "".join(_row(r) for r in rows)
    return f"""
    <table style="width:100%; border-collapse:collapse">
      <thead style="background:#fafafa">{head}</thead>
      <tbody>{body}</tbody>
    </table>
    """


# ---- Templates (inline to keep single-file) ----
BASE_HTML = """
<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Local FHIR Data Viewer</title>
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <style>
    body { font-family: system-ui, -apple-system, Segoe UI, Roboto, Arial, sans-serif; margin: 24px; }
    header { display:flex; gap:16px; align-items:center; flex-wrap:wrap; }
    h1 { font-size: 20px; margin: 0; }
    .root { font-weight: 600; }
    form.inline { display:inline-flex; gap:8px; align-items:center; flex-wrap:wrap; }
    input[type=text] { padding:8px; min-width: 360px; }
    button { padding:8px 12px; cursor:pointer; }
    .crumbs a { text-decoration:none; color:#0366d6; }
    .crumbs span { color:#666; }
    .grid { margin-top:16px; border:1px solid #ddd; border-radius:8px; overflow:hidden; }
    .row { display:grid; grid-template-columns: 28px 1fr 120px 120px; gap:12px; padding:10px 12px; border-top:1px solid #eee; align-items:center; }
    .row.head { background:#fafafa; font-weight:600; border-top:none; }
    .row a { color:#0366d6; text-decoration:none; }
    .badge { font-size: 12px; color:#555; }
    pre { background:#0b1021; color:#d6deeb; padding:16px; border-radius:8px; overflow:auto; }
    iframe { width:100%; height:70vh; border:1px solid #ddd; border-radius:8px; }
    .actions a { margin-right:10px; }
  </style>
</head>
<body>
<header>
  <h1>Local FHIR Data Viewer</h1>
  <div>Root: <span class="root">{{ root }}</span></div>
  <form class="inline" method="post" action="{{ url_for('set_root_route') }}">
    <label for="root_dir">Set root:</label>
    <input type="text" id="root_dir" name="root_dir" placeholder="/path/to/downloads" value="{{ root }}">
    <button type="submit">Use folder</button>
    <a href="{{ url_for('index') }}?dir="><button type="button">Go to root</button></a>
  </form>
</header>
<hr>
{% block content %}{% endblock %}
</body>
</html>
"""

INDEX_HTML = """
{% extends "base.html" %}
{% block content %}
<div class="crumbs">
  {% for seg, link in crumbs %}
    {% if link %}
      <a href="{{ link }}">{{ seg }}</a>
      {% if not loop.last %}<span>/</span>{% endif %}
    {% else %}
      <span>{{ seg }}</span>
    {% endif %}
  {% endfor %}
</div>

<div class="grid">
  <div class="row head">
    <div>#</div><div>Name</div><div>Type</div><div>Size</div>
  </div>
  {% if parent_link %}
  <div class="row">
    <div>⬆️</div>
    <div><a href="{{ parent_link }}">.. (parent)</a></div>
    <div class="badge">dir</div>
    <div></div>
  </div>
  {% endif %}
  {% for e in entries %}
    <div class="row">
      <div>{{ loop.index }}</div>
      <div>
        {% if e.is_dir %}
          <a href="{{ url_for('index') }}?dir={{ e.rel }}">{{ e.name }}/</a>
        {% else %}
          <a href="{{ url_for('view_file') }}?path={{ e.rel }}">{{ e.name }}</a>
        {% endif %}
      </div>
      <div class="badge">{{ "dir" if e.is_dir else "file" }}</div>
      <div>{{ "" if e.is_dir else e.size }}</div>
    </div>
  {% endfor %}
</div>
{% endblock %}
"""

VIEW_HTML = """
{% extends "base.html" %}
{% block content %}
<p><a href="{{ url_for('index') }}?dir={{ parent_rel }}">← Back</a></p>
<h3>{{ relpath }}</h3>
<div class="actions">
  {% if raw_link %}<a href="{{ raw_link }}" target="_blank">Open raw</a>{% endif %}
  {% if download_link %}<a href="{{ download_link }}">Download</a>{% endif %}
  {% if render_link %}<a href="{{ render_link }}" target="_blank">Render as HTML</a>{% endif %}
  {% if digest_link %}<a href="{{ digest_link }}" target="_blank">Digest</a>{% endif %}
</div>

{% if kind == "json" %}
  <pre>{{ pretty_json }}</pre>

{% elif kind == "text" %}
  <pre>{{ text_content }}</pre>

{% elif kind == "html" %}
  <iframe src="{{ raw_link }}"></iframe>

{% elif kind == "html-from-text" %}
  <iframe src="{{ render_link }}"></iframe>

{% elif kind == "image" or kind == "pdf" or kind == "other-binary" %}
  <p>Binary content. Use the links above to open or download.</p>

{% else %}
  <p>Unknown file type. Try "Open raw" or "Download".</p>
{% endif %}
{% endblock %}
"""

# ✅ Inline templates loader
app.jinja_loader = DictLoader({
    "base.html": BASE_HTML,
    "index.html": INDEX_HTML,
    "view.html": VIEW_HTML
})

# ---- Routes ----
@app.route("/", methods=["GET"])
def index():
    root = get_root()
    subdir = request.args.get("dir", "")
    entries = list_dir(root, subdir)

    parts = [p for p in Path(subdir).parts] if subdir else []
    crumbs = [("root", url_for("index") + "?dir=")]
    acc = []
    for i, seg in enumerate(parts):
        acc.append(seg)
        if i < len(parts) - 1:
            crumbs.append((seg, url_for("index") + "?dir=" + "/".join(acc)))
        else:
            crumbs.append((seg, None))

    parent_link = None
    if subdir:
        parent_rel = str(Path(subdir).parent)
        parent_link = url_for("index") + "?dir=" + (parent_rel if parent_rel != "." else "")

    return render_template_string(
        INDEX_HTML,
        root=root,
        entries=entries,
        crumbs=crumbs,
        parent_link=parent_link
    )

@app.route("/set-root", methods=["POST"])
def set_root_route():
    new_root = request.form.get("root_dir", "").strip()
    try:
        set_root(new_root)
    except Exception as e:
        abort(400, str(e))
    return redirect(url_for("index"))

@app.route("/view")
def view_file():
    root = get_root()
    relpath = request.args.get("path", "")
    full = safe_join(root, relpath)
    if not os.path.isfile(full):
        abort(404)

    parent_rel = str(Path(relpath).parent)
    raw_link = url_for("raw_file") + "?path=" + relpath
    download_link = url_for("download_file") + "?path=" + relpath
    ext = ext_of(full)

    if ext == ".json":
        with open(full, "r", encoding="utf-8", errors="ignore") as f:
            try:
                obj = json.load(f)
                pretty = json.dumps(obj, indent=2, ensure_ascii=False)
            except Exception:
                f.seek(0)
                pretty = f.read()
                obj = None
        digest_link = url_for("digest_view") + "?path=" + relpath if obj is not None else None
        return render_template_string(
            VIEW_HTML,
            root=root,
            relpath=relpath,
            parent_rel=parent_rel if parent_rel != "." else "",
            kind="json",
            pretty_json=pretty,
            raw_link=raw_link,
            download_link=download_link,
            render_link=None,
            digest_link=digest_link  # NEW
        )

    elif ext in (".txt", ".xml"):
        with open(full, "r", encoding="utf-8", errors="replace") as f:
            txt = f.read()
        render_link = url_for("render_file") + "?path=" + relpath
        if looks_like_html(txt):
            # auto-render inside an iframe
            return render_template_string(
                VIEW_HTML,
                root=root,
                relpath=relpath,
                parent_rel=parent_rel if parent_rel != "." else "",
                kind="html-from-text",
                raw_link=None,
                download_link=download_link,
                render_link=render_link
            )
        # show plain text, but still provide a "Render as HTML" button up top
        return render_template_string(
            VIEW_HTML,
            root=root,
            relpath=relpath,
            parent_rel=parent_rel if parent_rel != "." else "",
            kind="text",
            text_content=html.escape(txt),
            raw_link=url_for("raw_file") + "?path=" + relpath,
            download_link=download_link,
            render_link=render_link
        )
    elif ext in (".html", ".htm"):
        return render_template_string(
            VIEW_HTML,
            root=root,
            relpath=relpath,
            parent_rel=parent_rel if parent_rel != "." else "",
            kind="html",
            raw_link=raw_link,
            download_link=download_link,
            render_link=None
        )

    elif ext in (".png", ".jpg", ".jpeg", ".gif", ".pdf", ".webp"):
        kind = "image" if ext != ".pdf" else "pdf"
        return render_template_string(
            VIEW_HTML,
            root=root,
            relpath=relpath,
            parent_rel=parent_rel if parent_rel != "." else "",
            kind=kind,
            raw_link=raw_link,
            download_link=download_link,
            render_link=None
        )

    else:
        return render_template_string(
            VIEW_HTML,
            root=root,
            relpath=relpath,
            parent_rel=parent_rel if parent_rel != "." else "",
            kind="other-binary",
            raw_link=raw_link,
            download_link=download_link,
            render_link=None
        )

@app.route("/raw")
def raw_file():
    root = get_root()
    relpath = request.args.get("path", "")
    full = safe_join(root, relpath)
    if not os.path.isfile(full):
        abort(404)
    ext = ext_of(full)
    if ext in (".html", ".htm"):
        return send_file(full, mimetype="text/html")
    elif ext == ".json":
        return send_file(full, mimetype="application/json")
    elif ext in (".txt", ".xml"):
        return send_file(full, mimetype="text/plain")
    elif ext == ".pdf":
        return send_file(full, mimetype="application/pdf")
    elif ext in (".png", ".jpg", ".jpeg", ".gif", ".webp"):
        return send_file(full)
    else:
        return send_file(full)

@app.route("/render")
def render_file():
    """Serve a .txt/.xml file as HTML (for clinical notes that contain HTML markup)."""
    root = get_root()
    relpath = request.args.get("path", "")
    full = safe_join(root, relpath)
    if not os.path.isfile(full):
        abort(404)
    with open(full, "r", encoding="utf-8", errors="replace") as f:
        txt = f.read()
    # If content was entity-escaped (e.g., &lt;div&gt;), unescape first.
    #content = html.unescape(txt)
    content = _multi_unescape(txt)
    # If it's an HTML fragment (no <html>), wrap it for proper rendering.
    if "<html" not in content.lower():
        wrapped = f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <style>
    body {{ font-family: system-ui, -apple-system, Segoe UI, Roboto, Arial, sans-serif; margin: 16px; }}
    .note-container {{ max-width: 900px; margin: 0 auto; line-height: 1.45; }}
  </style>
</head>
<body>
  <div class="note-container">
  {content}
  </div>
</body>
</html>"""
    else:
        wrapped = content
    return Response(wrapped, mimetype="text/html")

@app.route("/download")
def download_file():
    root = get_root()
    relpath = request.args.get("path", "")
    full = safe_join(root, relpath)
    if not os.path.isfile(full):
        abort(404)
    return send_file(full, as_attachment=True, download_name=os.path.basename(full))

@app.route("/digest")
def digest_view():
    """Render a simplified clinical summary view for a JSON file."""
    root = get_root()
    relpath = request.args.get("path","")
    sort_order = request.args.get("sort", "desc")  # 'asc' or 'desc'
    full = safe_join(root, relpath)
    if not os.path.isfile(full) or not full.lower().endswith(".json"):
        abort(404)
    try:
        with open(full, "r", encoding="utf-8", errors="ignore") as f:
            obj = json.load(f)
    except Exception:
        return "<p>Unable to parse JSON.</p>", 400

    # Digest into rows: [date, type, system, code, display, value]
    rows = []
    if isinstance(obj, dict) and obj.get("resourceType") == "Bundle":
        for e in obj.get("entry", []):
            resolve = _make_resolver(obj)  # NEW

            rows = []
            if isinstance(obj, dict) and obj.get("resourceType") == "Bundle":
                for e in obj.get("entry", []):
                    res = e.get("resource", {})
                    if isinstance(res, dict):
                        rows += _digest_one(res, resolve=resolve)  # pass resolver
                    elif isinstance(obj, dict):
                        rows += _digest_one(obj, resolve=resolve)


            res = e.get("resource", {})
            if isinstance(res, dict):
                rows += _digest_one(res)
    elif isinstance(obj, dict):
        rows += _digest_one(obj)

    # True datetime sort (handles ISO, Z, partial dates, ranges)
    rows_sorted = sorted(
        rows,
        key=lambda r: _sort_key_from_date(r[0], order=sort_order),
        reverse=(sort_order == "desc")
    )

    head = "<tr><th>Date/Time</th><th>Type</th><th>System</th><th>Code</th><th>Display</th><th>Value / Summary</th></tr>"
    body = "".join(_row(r) for r in rows_sorted)
    html_table = f"""
    <table style="width:100%; border-collapse:collapse">
      <thead style="background:#fafafa">{head}</thead>
      <tbody>{body}</tbody>
    </table>
    """

    toggle_sort = "asc" if sort_order == "desc" else "desc"
    sort_link = url_for("digest_view") + f"?path={relpath}&sort={toggle_sort}"

    page = f"""
    <!doctype html><html><head>
      <meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
      <title>Digest – {html.escape(relpath)}</title>
      <style>
        body {{ font-family: system-ui, -apple-system, Segoe UI, Roboto, Arial, sans-serif; margin: 16px; }}
        table, th, td {{ border:1px solid #ddd; }}
        th, td {{ padding:8px; vertical-align:top; }}
        tbody tr:nth-child(odd) {{ background:#fbfbfb; }}
        code {{ background:#f6f8fa; padding:2px 4px; border-radius:4px; }}
        .toolbar a {{ margin-right: 12px; }}
      </style>
    </head><body>
      <p><a href="{url_for('view_file')}?path={relpath}">← Back to file</a></p>
      <div class="toolbar">
        <a href="{sort_link}">Sort by date ({'oldest first' if sort_order=='desc' else 'newest first'})</a>
      </div>
      <h3>Digest: {html.escape(relpath)}</h3>
      {html_table}
    </body></html>
    """
    return page

if __name__ == "__main__":
    try:
        os.makedirs(DEFAULT_ROOT, exist_ok=True)
    except Exception:
        pass
    print("Open http://localhost:5000")
    app.run(host="127.0.0.1", port=5000, debug=True)

