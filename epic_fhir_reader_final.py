import requests
import urllib.parse
from flask import Flask, request
import json
import sys
import base64, os, re, datetime

# === EPIC App Config ===
CLIENT_ID = ""
from client_id import CLIENT_ID
print(CLIENT_ID)
REDIRECT_URI = "http://localhost:3000"  # must EXACTLY match what's registered
FHIR_BASE = "https://epicfhir.nyumc.org/FHIRPRD/api/FHIR/R4"
AUTH_URL = "https://epicfhir.nyumc.org/FHIRPRD/oauth2/authorize"
TOKEN_URL = "https://epicfhir.nyumc.org/FHIRPRD/oauth2/token"
AUD = FHIR_BASE

app = Flask(__name__)

def safe_json(resp):
    try:
        return resp.json()
    except ValueError:
        print("\n--- Non-JSON response body (first 800 chars) ---")
        print(resp.text[:800])
        raise

def _slug(s):
    return re.sub(r'[^A-Za-z0-9._-]+', '-', (s or '')).strip('-')[:120]

def save_json_stream(label, js, patient_id, outdir="downloads/json"):
    """
    Save a JSON resource/bundle to disk with a clean filename:
    downloads/json/{patient}/{YYYYMMDD}/{label}-{timestamp}.json
    """
    if js is None:
        return
    # timestamped, grouped by patient and date for cleanliness
    ts = datetime.datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    day = datetime.datetime.utcnow().strftime("%Y%m%d")
    patient_folder = _slug(str(patient_id) or "unknown")
    label_slug = _slug(label)
    path = os.path.join(outdir, patient_folder, day)
    os.makedirs(path, exist_ok=True)
    fname = os.path.join(path, f"{label_slug}-{ts}.json")
    with open(fname, "w", encoding="utf-8") as f:
        json.dump(js, f, ensure_ascii=False, indent=2)
    print(f"[saved] {fname}")

def get_and_print(headers, label, url):
    print(f"\n=== {label} ===\nGET {url}")
    r = requests.get(url, headers=headers)
    print("Status:", r.status_code)
    if r.status_code != 200:
        print(r.text[:800])
        return None
    js = safe_json(r)
    # Print a small preview
    preview = js if isinstance(js, dict) and js.get("resourceType") != "Bundle" else js.get("entry", [])[:3]
    print(json.dumps(preview, indent=2)[:2000])
    return js

def materialize_docs_from_docrefs(headers, bundle, base=FHIR_BASE, outdir="downloads"):
    os.makedirs(outdir, exist_ok=True)
    if not bundle or bundle.get("resourceType") != "Bundle":
        return
    for e in bundle.get("entry", []):
        dr = e.get("resource", {})
        if dr.get("resourceType") != "DocumentReference":
            continue
        # Useful metadata for naming
        when = (dr.get("date") or dr.get("indexed") or "unknown").replace(":", "").replace("T","_")[:19]
        dtype = "unknown"
        # prefer LOINC/CodeableConcept text if present
        if dr.get("type", {}).get("text"):
            dtype = dr["type"]["text"]
        elif dr.get("type", {}).get("coding"):
            c = dr["type"]["coding"][0]
            dtype = c.get("display") or f"{c.get('system','')}_{c.get('code','')}"
        for i, c in enumerate(dr.get("content", []), start=1):
            att = c.get("attachment", {}) or {}
            ctype = att.get("contentType") or "application/octet-stream"
            # Case A: inline base64 data
            if "data" in att:
                raw = base64.b64decode(att["data"])
                fname = f"{outdir}/{when}_{re.sub(r'[^A-Za-z0-9_]+','-', dtype)}_{i}"
                if ctype.startswith("text/"):
                    text = raw.decode(errors="replace")
                    print("\n--- NOTE (inline) ---\n", text[:2000])
                    with open(fname + ".txt", "w", encoding="utf-8") as f:
                        f.write(text)
                else:
                    ext = ".pdf" if ctype == "application/pdf" else ".bin"
                    with open(fname + ext, "wb") as f:
                        f.write(raw)
                    print(f"Saved inline doc to {fname+ext} ({ctype})")
                continue
            # Case B: fetch Binary via URL
            url = att.get("url")
            if not url:
                continue
            bin_url = url if url.startswith("http") else f"{base}/{url.lstrip('/')}"
            r = requests.get(bin_url, headers={**headers, "Accept": ctype})
            print(f"\n=== Binary fetch === {bin_url} | status {r.status_code} | type {ctype}")
            if r.status_code != 200:
                print(r.text[:800]); continue
            data = r.content
            fname = f"{outdir}/{when}_{re.sub(r'[^A-Za-z0-9_]+','-', dtype)}_{i}"
            if ctype.startswith("text/"):
                text = data.decode(errors="replace")
                print("\n--- NOTE ---\n", text[:2000])
                with open(fname + ".txt", "w", encoding="utf-8") as f:
                    f.write(text)
            elif ctype == "application/pdf":
                with open(fname + ".pdf", "wb") as f: f.write(data)
                print(f"Saved PDF to {fname}.pdf")
            elif ctype in ("application/xml","text/xml"):
                with open(fname + ".xml", "wb") as f: f.write(data)
                print(f"Saved XML (e.g., CCDA) to {fname}.xml")
            else:
                with open(fname + ".bin", "wb") as f: f.write(data)
                print(f"Saved binary to {fname}.bin")

def fetch_binaries_from_docrefs(headers, bundle):
    """Follow DocumentReference.content[*].attachment.url to fetch Binary (notes/CCDA/labs)."""
    if not bundle or bundle.get("resourceType") != "Bundle":
        return
    for e in bundle.get("entry", []):
        res = e.get("resource", {})
        if res.get("resourceType") != "DocumentReference":
            continue
        for c in res.get("content", []):
            att = c.get("attachment", {})
            url = att.get("url")
            if url:
                # Epic typically returns absolute or relative Binary URLs
                bin_url = url if url.startswith("http") else f"{FHIR_BASE}/{url.lstrip('/')}"
                get_and_print(headers, "Binary (from DocumentReference)", bin_url)

@app.route("/")
def receive_code():
    code = request.args.get("code")
    if not code:
        return "No code received in URL"

    print("\n=== Received authorization code ===")
    print(code)

    # --- Exchange code for token ---
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT_URI,
        "client_id": CLIENT_ID
    }
    tok = requests.post(TOKEN_URL, data=data)
    print("\n=== Token response status ===", tok.status_code)
    print("Headers:", dict(tok.headers))
    tok.raise_for_status()
    token_json = safe_json(tok)
    print("\n=== Token JSON ===")
    print(json.dumps(token_json, indent=2))

    access_token = token_json.get("access_token")
    patient_id = token_json.get("patient")  # patient-facing flow includes this

    if not access_token:
        return "<h3>No access token received.</h3>"
    if not patient_id:
        return "<h3>No 'patient' id in token. Ensure patient-facing flow + patient/* scopes.</h3>"

    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/fhir+json"
    }

    # --- Read-by-id: Patient/{patient_id} ---
    pat_url = f"{FHIR_BASE}/Patient/{patient_id}"
    patient_json = get_and_print(headers, "Patient by id", pat_url)
    save_json_stream("Patient by id", patient_json, patient_id)

    # --- Your existing quick checks ---
    cond = requests.get(f"{FHIR_BASE}/Condition?patient={patient_id}", headers=headers)
    print('patient conditions', json.dumps(safe_json(cond), indent=2))
    obs  = requests.get(f"{FHIR_BASE}/Observation?patient={patient_id}&category=laboratory", headers=headers)
    print('patient labs', json.dumps(safe_json(obs), indent=2))
    try:
        save_json_stream("Condition (all)", safe_json(cond), patient_id)
        save_json_stream("Observation (laboratory)", safe_json(obs), patient_id)
    except Exception as e:
        print("Save JSON (cond/obs) error:", e)
    print("\n=== Condition status ===", cond.status_code)
    print("\n=== Observation status ===", obs.status_code)

    # --- Additional R4 resource pulls (patient-scoped where applicable) ---
    # Keep it simple: one or a few canonical queries per resource.
    FETCHES = [
        # Allergies
        ("AllergyIntolerance (all)", f"{FHIR_BASE}/AllergyIntolerance?patient={patient_id}"),

        # Conditions by category (problems, encounter dx, health concerns)
        ("Condition (problem-list-item)", f"{FHIR_BASE}/Condition?patient={patient_id}&category=problem-list-item"),
        ("Condition (encounter-diagnosis)", f"{FHIR_BASE}/Condition?patient={patient_id}&category=encounter-diagnosis"),
        ("Condition (health-concern)", f"{FHIR_BASE}/Condition?patient={patient_id}&category=health-concern"),

        # CarePlan (Epic has a longitudinal patient-level CarePlan)
        ("CarePlan (longitudinal)", f"{FHIR_BASE}/CarePlan?patient={patient_id}"),

        # CareTeam
        ("CareTeam", f"{FHIR_BASE}/CareTeam?patient={patient_id}"),

        # Devices (implants)
        ("Device (implants)", f"{FHIR_BASE}/Device?patient={patient_id}"),

        # DiagnosticReports (results)
        ("DiagnosticReport (results)", f"{FHIR_BASE}/DiagnosticReport?patient={patient_id}"),

        # DocumentReference buckets (will follow Binary links below)
        ("DocumentReference (clinical-notes)", f"{FHIR_BASE}/DocumentReference?patient={patient_id}&category=clinical-note"),
        # CCDA (commonly via type LOINC 34133-9; include to catch generated CCDAs)
        ("DocumentReference (generated-CCDA)", f"{FHIR_BASE}/DocumentReference?patient={patient_id}&type=http://loinc.org|34133-9"),
        ("DocumentReference (labs)", f"{FHIR_BASE}/DocumentReference?patient={patient_id}&category=labs"),

        # Encounters
        ("Encounter (patient chart)", f"{FHIR_BASE}/Encounter?patient={patient_id}"),

        # Goals (both care plan and patient are accessed via patient search)
        ("Goal (patient)", f"{FHIR_BASE}/Goal?patient={patient_id}"),

        # Immunizations
        ("Immunization", f"{FHIR_BASE}/Immunization?patient={patient_id}"),

        # Medication Orders / Meds
        ("MedicationRequest (orders)", f"{FHIR_BASE}/MedicationRequest?patient={patient_id}"),
        # Medication itself is usually referenced by MedicationRequest; include a broad search (may be empty)
        ("Medication (referenced)", f"{FHIR_BASE}/Medication?patient={patient_id}"),

        # Observations beyond labs
        ("Observation (social-history)", f"{FHIR_BASE}/Observation?patient={patient_id}&category=social-history"),
        ("Observation (vital-signs)", f"{FHIR_BASE}/Observation?patient={patient_id}&category=vital-signs"),

        # Organizations related to the patient (via managingOrganization)
        # We’ll try to read the managingOrganization if present
        # (handled after loop)

        # Practitioner / PractitionerRole: often available via fhirUser or from Encounter references; may be empty here
        ("PractitionerRole (by patient)", f"{FHIR_BASE}/PractitionerRole?patient={patient_id}"),

        # Procedures (orders/surgeries)
        ("Procedure (orders & surgeries)", f"{FHIR_BASE}/Procedure?patient={patient_id}"),

        # Provenance (some Epic tenants support patient param)
        ("Provenance", f"{FHIR_BASE}/Provenance?patient={patient_id}"),

        # RelatedPerson (proxy)
        ("RelatedPerson (proxy)", f"{FHIR_BASE}/RelatedPerson?patient={patient_id}"),

        # Location and Organization are not strictly patient-scoped; best-effort broad pulls:
        ("Location (search)", f"{FHIR_BASE}/Location?_count=10"),
        ("Organization (search)", f"{FHIR_BASE}/Organization?_count=10"),
    ]

    docref_bundles = []
    for label, url in FETCHES:
        js = get_and_print(headers, label, url)
        save_json_stream(label, js, patient_id)
        if js and isinstance(js, dict) and js.get("resourceType") == "Bundle" and label.startswith("DocumentReference"):
            docref_bundles.append(js)

    # Follow DocumentReference -> Binary for notes/CCDA/labs content
    for b in docref_bundles:
        materialize_docs_from_docrefs(headers, b)
        fetch_binaries_from_docrefs(headers, b)

    # If Patient.managingOrganization exists, read it (and any Locations it references)
    try:
        org_ref = (patient_json or {}).get("managingOrganization", {}).get("reference")
        if org_ref:
            org_url = org_ref if org_ref.startswith("http") else f"{FHIR_BASE}/{org_ref}"
            org_js = get_and_print(headers, "Organization (managingOrganization)", org_url)
            # Try common location references from Organization
            if isinstance(org_js, dict):
                for ext in org_js.get("extension", []):
                    for v in ("valueReference", "valueUrl"):
                        ref = ext.get(v)
                        if isinstance(ref, dict) and ref.get("reference", "").startswith("Location/"):
                            loc_url = f"{FHIR_BASE}/{ref['reference']}"
                            get_and_print(headers, "Location (from Organization extension)", loc_url)
    except Exception as e:
        print("Org/Location follow error:", e)

    return f"<h3>FHIR Patient JSON:</h3><pre>{json.dumps(patient_json, indent=2)}</pre>"

if __name__ == "__main__":
    # Print the OAuth2 URL to open
    params = {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "aud": AUD,
    }
    url = f"{AUTH_URL}?{urllib.parse.urlencode(params)}"
    print("\n*** Open this URL in your browser ***\n")
    print(url)
    print("\n*** Waiting for the code via browser redirect ***\n")
    app.run(port=3000)
