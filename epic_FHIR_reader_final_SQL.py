import requests
import urllib.parse
from flask import Flask, request
import json
import sys
import base64, os, re, datetime, sqlite3
from typing import Optional
from flask import Response
import queue
from flask_cors import CORS

# === EPIC App Config (unchanged) ===
CLIENT_ID = ""
from client_id import CLIENT_ID  # keep your import
print(CLIENT_ID)
REDIRECT_URI = "http://localhost:3000"  # must EXACTLY match what's registered
# Use your existing FHIR endpoints:
FHIR_BASE = "https://epicfhir.nyumc.org/FHIRPRD/api/FHIR/R4"
AUTH_URL  = "https://epicfhir.nyumc.org/FHIRPRD/oauth2/authorize"
TOKEN_URL = "https://epicfhir.nyumc.org/FHIRPRD/oauth2/token"
AUD = FHIR_BASE

encounter_date_map = {}
# === App & Verbose flag ===
app = Flask(__name__)
CORS(app, resources={r"/events": {"origins": "*"}})

VERBOSE = True #("--verbose" in sys.argv)

status_queue = queue.Queue()

def send_status(msg):
    status_queue.put(msg)
    print("STATUS:", msg)

def vprint(*args, **kwargs):
    if VERBOSE:
        print(*args, **kwargs)

# === DB ===
DB_PATH = "fhir_data.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS patients (
    id INTEGER PRIMARY KEY,
    mrn TEXT,
    full_name TEXT,
    dob TEXT,
    gender TEXT,
    marital_status TEXT,
    race TEXT,
    ethnicity TEXT,
    deceased BOOLEAN,
    deceased_date TEXT,
    UNIQUE(mrn, full_name, dob)
);

CREATE TABLE IF NOT EXISTS allergies (
    id INTEGER PRIMARY KEY,
    patient_id INTEGER,
    substance TEXT,
    reaction TEXT,
    status TEXT,
    effective_date TEXT,
    FOREIGN KEY(patient_id) REFERENCES patients(id),
    UNIQUE(patient_id, substance, effective_date)
);

CREATE TABLE IF NOT EXISTS problems (
    id INTEGER PRIMARY KEY,
    patient_id INTEGER,
    problem_name TEXT,
    status TEXT,
    onset_date TEXT,
    recorded_date TEXT,
    asserted_date TEXT,
    resolved_date TEXT,
    snomed_code TEXT,
    icd10_code TEXT,
    encounter_id TEXT,
    FOREIGN KEY(patient_id) REFERENCES patients(id),
    FOREIGN KEY(encounter_id) REFERENCES encounters(encounter_id),
    UNIQUE(patient_id, problem_name, onset_date)
);

CREATE TABLE IF NOT EXISTS medications (
    id INTEGER PRIMARY KEY,
    patient_id INTEGER,
    medication_name TEXT,      -- from medicationReference.display or medicationCodeableConcept.text
    rxnorm_code TEXT,          -- from Medication.coding (system=http://www.nlm.nih.gov/research/umls/rxnorm)
    ndc_code TEXT,             -- from Medication.coding (system=http://hl7.org/fhir/sid/ndc)
    instructions TEXT,         -- dosageInstruction.text or assembled summary
    route TEXT,                -- route.text ("Oral")
    dose_value TEXT,           -- numeric dose (first relevant doseQuantity.value)
    dose_unit TEXT,            -- "mg", "tablet", etc.
    status TEXT,               -- MedicationRequest.status ("active", etc.)
    start_date TEXT,           -- MedicationRequest.authoredOn or boundsPeriod.start
    end_date TEXT,             -- dispenseRequest.validityPeriod.end, if available
    provider TEXT,             -- requester.display
    FOREIGN KEY(patient_id) REFERENCES patients(id),
    UNIQUE(patient_id, medication_name, start_date)
);


CREATE TABLE IF NOT EXISTS immunizations (
    id INTEGER PRIMARY KEY,
    patient_id INTEGER,
    vaccine_name TEXT,
    date_administered TEXT,
    cvx_code TEXT,
    vaccine_display TEXT,
    FOREIGN KEY(patient_id) REFERENCES patients(id),
    UNIQUE(patient_id, vaccine_name, date_administered)
);

CREATE TABLE IF NOT EXISTS vitals (
    id INTEGER PRIMARY KEY,
    patient_id INTEGER,
    vital_sign TEXT,            -- parent vital type (e.g., "Blood pressure")
    component_code TEXT,        -- subcomponent LOINC code (e.g., "8480-6")
    component_display TEXT,     -- subcomponent label (e.g., "Systolic blood pressure")
    value TEXT,
    unit TEXT,
    effective_date TEXT,
    FOREIGN KEY(patient_id) REFERENCES patients(id),
    UNIQUE(patient_id, vital_sign, component_code, effective_date)
);


CREATE TABLE IF NOT EXISTS results (
    id INTEGER PRIMARY KEY,
    patient_id INTEGER,
    test_name TEXT,             -- Observation.code.text (e.g., "HEPATITIS B SURFACE ANTIBODY")
    loinc_code TEXT,            -- from Observation.code.coding (system=http://loinc.org)
    value TEXT,                 -- numeric or text value
    unit TEXT,                  -- unit (mIU/mL, etc.)
    reference_range TEXT,       -- Observation.referenceRange[].text
    interpretation TEXT,        -- optional field if present (e.g., "Positive", "High")
    status TEXT,                -- Observation.status (final, preliminary, etc.)
    effective_date TEXT,        -- Observation.effectiveDateTime or effectivePeriod.start
    issued_date TEXT,           -- Observation.issued (reporting date)
    encounter_id TEXT,          -- link to Encounter.id (for cross-reference)
    FOREIGN KEY(patient_id) REFERENCES patients(id),
    UNIQUE(patient_id, test_name, effective_date)
);


CREATE TABLE IF NOT EXISTS procedures (
    id INTEGER PRIMARY KEY,
    patient_id INTEGER,
    procedure_name TEXT,
    date TEXT,
    provider TEXT,
    FOREIGN KEY(patient_id) REFERENCES patients(id),
    UNIQUE(patient_id, procedure_name, date)
);

CREATE TABLE IF NOT EXISTS encounters (
    id INTEGER PRIMARY KEY,
    patient_id INTEGER,           -- local FK to patients table
    encounter_id TEXT UNIQUE,     -- FHIR Encounter.id
    encounter_identifier TEXT,    -- encounter.identifier.value
    encounter_type TEXT,          -- e.g., "Office Visit"
    class_code TEXT,              -- e.g., "AMB", "IMP"
    class_display TEXT,           -- e.g., "Ambulatory", "Inpatient"
    reason TEXT,                  -- encounter.reasonCode[0].text or reasonReference.display
    period_start TEXT,            -- encounter.period.start (ISO datetime)
    period_end TEXT,              -- encounter.period.end (ISO datetime)
    location TEXT,                -- first location display (optional)
    service_provider TEXT,        -- serviceProvider.display (optional)
    status TEXT,                  -- encounter.status
    FOREIGN KEY(patient_id) REFERENCES patients(id),
    UNIQUE(patient_id, encounter_id)
);

-- updated per your request
CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY,
    patient_id INTEGER,
    note_type TEXT,
    note_date TEXT,
    note_title TEXT,
    note_content TEXT,   -- plain text content if available; else 'NA'
    provider TEXT,
    data_type TEXT,      -- e.g. text/plain, application/pdf, text/xml
    file_path TEXT,      -- saved local path for text (dup) or binaries
    FOREIGN KEY(patient_id) REFERENCES patients(id),
    UNIQUE(patient_id, note_date, note_title)
);
"""

def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.executescript(SCHEMA)
    conn.commit()
    return conn

# === Helpers from your original file (kept) ===

def safe_json(resp):
    try:
        return resp.json()
    except ValueError:
        vprint("\n--- Non-JSON response body (first 800 chars) ---")
        vprint(resp.text[:800])
        raise

def _slug(s):
    return re.sub(r'[^A-Za-z0-9._-]+', '-', (s or '')).strip('-')[:120]

# === Fetch/Preview (kept structure; printing gated by VERBOSE) ===
def get_and_print(headers, label, url):
    if VERBOSE:
        print(f"\n=== {label} ===\nGET {url}")
    r = requests.get(url, headers=headers)
    if VERBOSE:
        print("Status:", r.status_code)
    if r.status_code != 200:
        if VERBOSE:
            print(r.text[:800])
        return None
    js = safe_json(r)
    if VERBOSE:
        # small preview like original
        preview = js if isinstance(js, dict) and js.get("resourceType") != "Bundle" else js.get("entry", [])[:3]
        print(json.dumps(preview, indent=2)[:2000])
    
    if label == 'Encounter (patient chart)':
        for e in js.get("entry", []):
            res = e.get("resource", {})
            if res.get("resourceType") == "Encounter":
                eid = res.get("id")
                start = (res.get("period") or {}).get("start")
                if eid and start:
                    encounter_date_map[eid] = start
    return js

# === Insert helpers ===

def first_or_none(seq, default=None):
    try:
        return seq[0] if seq else default
    except Exception:
        return default

def code_display(cc: dict) -> Optional[str]:
    if not isinstance(cc, dict):
        return None
    if cc.get("text"):
        return cc.get("text")
    cds = cc.get("coding") or []
    c = first_or_none(cds, {})
    return c.get("display") or c.get("code")

def get_patient_id(conn, mrn, dob):
    row = conn.execute("SELECT id FROM patients WHERE mrn=? AND dob=?", (mrn, dob)).fetchone()
    return row[0] if row else None

def insert_patient(conn, js) -> Optional[int]:
    if not js or js.get("resourceType") != "Patient":
        return None
    identifiers = js.get("identifier") or []
    mrn = None
    for ident in identifiers:
        if ident.get("value"):
            mrn = ident.get("value"); break
    name = first_or_none(js.get("name") or [{}], {})
    given = " ".join(name.get("given") or [])
    family = name.get("family") or ""
    full_name = " ".join([x for x in [given, family] if x]).strip()
    dob = js.get("birthDate")
    gender = js.get("gender")
    marital_status = code_display(js.get("maritalStatus", {}))
    # race/ethnicity might be in US-Core extensions; keep None if absent
    race = None
    ethnicity = None
    deceased_bool = js.get("deceasedBoolean") or False
    deceased_date = js.get("deceasedDateTime")

    conn.execute("""
        INSERT OR IGNORE INTO patients
        (mrn, full_name, dob, gender, marital_status, race, ethnicity, deceased, deceased_date)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (mrn, full_name, dob, gender, marital_status, race, ethnicity, bool(deceased_bool), deceased_date))
    conn.commit()
    pid = get_patient_id(conn, mrn, dob)
    return pid

def insert_allergy(conn, pid, r):
    substance = code_display(r.get("code", {}))
    reaction = None
    rx = first_or_none(r.get("reaction") or [])
    if rx:
        reaction = code_display({"coding": rx.get("manifestation", [])})
    status = (r.get("clinicalStatus") or {}).get("text")
    effective = r.get("recordedDate")
    conn.execute("""INSERT OR IGNORE INTO allergies
        (patient_id, substance, reaction, status, effective_date)
        VALUES (?, ?, ?, ?, ?)""",
        (pid, substance, reaction, status, effective))

def insert_encounter(conn, pid, r):
    """
    Insert a FHIR Encounter resource into the encounters table.
    Compatible with Epic's Encounter (R4) API specification.
    """

    if not r or r.get("resourceType") != "Encounter":
        return

    # --- Core IDs ---
    encounter_id = r.get("id")
    # Use the first identifier value if present (Epic often has visit number here)
    encounter_identifier = None
    for ident in (r.get("identifier") or []):
        if ident.get("value"):
            encounter_identifier = ident.get("value")
            break

    # --- Type and Class ---
    encounter_type = None
    types = r.get("type") or []
    if types:
        t0 = types[0]
        encounter_type = t0.get("text") or (
            (t0.get("coding") or [{}])[0].get("display")
        )

    cls = r.get("class") or {}
    class_code = cls.get("code")
    class_display = cls.get("display")

    # --- Reason ---
    reason = None
    reasons = r.get("reasonCode") or []
    if reasons:
        reason = reasons[0].get("text") or (
            (reasons[0].get("coding") or [{}])[0].get("display")
        )
    if not reason:
        # sometimes Epic provides reasonReference instead
        reason_refs = r.get("reasonReference") or []
        if reason_refs and isinstance(reason_refs[0], dict):
            reason = reason_refs[0].get("display")

    # --- Period start/end ---
    period = r.get("period") or {}
    period_start = period.get("start")
    period_end = period.get("end")

    # --- Location ---
    location = None
    locs = r.get("location") or []
    if locs and isinstance(locs[0], dict):
        location_ref = locs[0].get("location", {})
        if isinstance(location_ref, dict):
            location = location_ref.get("display")

    # --- Service provider ---
    service_provider = None
    sp = r.get("serviceProvider") or {}
    if isinstance(sp, dict):
        service_provider = sp.get("display")

    # --- Status ---
    status = r.get("status")

    # --- Insert ---
    conn.execute(
        """
        INSERT OR IGNORE INTO encounters
        (patient_id, encounter_id, encounter_identifier, encounter_type,
         class_code, class_display, reason, period_start, period_end,
         location, service_provider, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (pid, encounter_id, encounter_identifier, encounter_type, class_code, class_display, reason,
            period_start, period_end,location, service_provider,status))

def insert_problem(conn, pid, r, encounter_date_map=None):
    """
    Insert a Condition (Problem) resource into the problems table,
    including SNOMED/ICD10 codes and linking to Encounter if available.
    If no onset/recorded date is found, infer it from the linked Encounter.
    """

    if not r or r.get("resourceType") != "Condition":
        return

    # --- Name ---
    problem_name = code_display(r.get("code", {}))

    # --- Status ---
    status = (r.get("clinicalStatus") or {}).get("text")
    if not status:
        status = (r.get("verificationStatus") or {}).get("text")

    # --- Dates ---
    onset = (
        r.get("onsetDateTime")
        or (r.get("onsetPeriod") or {}).get("start")
        or r.get("onsetString")
    )
    recorded = r.get("recordedDate")

    # assertedDate may appear as an extension
    asserted = None
    for ext in (r.get("extension") or []):
        if ext.get("url") == "http://hl7.org/fhir/StructureDefinition/condition-assertedDate":
            asserted = (
                ext.get("valueDateTime")
                or ext.get("valueDate")
                or ext.get("valueString")
            )
            break

    resolved = (
        r.get("abatementDateTime")
        or (r.get("abatementPeriod") or {}).get("end")
        or r.get("abatementString")
    )

    # --- Encounter linkage ---
    encounter_id = None
    enc_ref = ((r.get("encounter") or {}).get("reference") or "").split("/")[-1]
    if enc_ref:
        encounter_id = enc_ref

    # --- Backfill date if missing ---
    if not onset and not recorded:
        if encounter_date_map and encounter_id in encounter_date_map:
            recorded = encounter_date_map[encounter_id]

    # --- Codes ---
    snomed_code = None
    icd10_code = None
    for coding in (r.get("code", {}).get("coding") or []):
        system = (coding.get("system") or "").lower()
        code_val = coding.get("code")
        if not code_val:
            continue
        if "snomed" in system or system.endswith("snomedct"):
            snomed_code = code_val
        elif "icd-10" in system or "icd10" in system:
            icd10_code = code_val

    # --- Insert ---
    conn.execute(
        """
        INSERT OR IGNORE INTO problems
        (patient_id, problem_name, status, onset_date, recorded_date, asserted_date,
         resolved_date, snomed_code, icd10_code, encounter_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            pid,
            problem_name,
            status,
            onset,
            recorded,
            asserted,
            resolved,
            snomed_code,
            icd10_code,
            encounter_id
        ))


def insert_med(conn, pid, r, med_code_map=None):
    """
    Insert a MedicationRequest resource into the medications table.
    Handles Epic's use of medicationReference and nested doseAndRate.
    Optionally uses med_code_map to resolve RxNorm/NDC codes from Medication resources.
    """

    if not r or r.get("resourceType") != "MedicationRequest":
        return

    # --- Medication name and reference ---
    med_ref = (r.get("medicationReference") or {}).get("reference")
    med_display = (r.get("medicationReference") or {}).get("display")
    med_cc = r.get("medicationCodeableConcept") or {}

    medication_name = med_display or med_cc.get("text")
    rxnorm_code = None
    ndc_code = None

    # If we have a Medication bundle lookup (from "Medication (referenced)")
    if med_ref and med_code_map:
        ref_id = med_ref.split("/")[-1]
        if ref_id in med_code_map:
            m = med_code_map[ref_id]
            medication_name = medication_name or m.get("name")
            rxnorm_code = m.get("rxnorm")
            ndc_code = m.get("ndc")

    # If still no codes, check inline medicationCodeableConcept
    for c in (med_cc.get("coding") or []):
        system = (c.get("system") or "").lower()
        code = c.get("code")
        if not code:
            continue
        if "rxnorm" in system:
            rxnorm_code = code
            medication_name = medication_name or c.get("display")
        elif "ndc" in system:
            ndc_code = code

    # --- Dosage and route ---
    instructions = None
    route = None
    dose_value = None
    dose_unit = None

    di_list = r.get("dosageInstruction") or []
    if di_list:
        di = di_list[0]
        instructions = di.get("text")
        route = (di.get("route") or {}).get("text")
        if not route:
            rc = (di.get("route") or {}).get("coding") or []
            if rc:
                route = rc[0].get("display")

        # Extract first valid doseQuantity
        dr_list = di.get("doseAndRate") or []
        for dr in dr_list:
            dq = dr.get("doseQuantity") or {}
            if dq.get("value"):
                dose_value = dq.get("value")
                dose_unit = dq.get("unit") or dq.get("code")
                break

        # fallback: if multiple doseAndRate entries, concatenate later
        if not instructions and dr_list:
            parts = []
            for dr in dr_list:
                dq = dr.get("doseQuantity") or {}
                if dq.get("value"):
                    parts.append(f"{dq.get('value')} {dq.get('unit')}")
            if parts:
                instructions = ", ".join(parts)

    # --- Dates and provider ---
    start_date = r.get("authoredOn")
    end_date = (r.get("dispenseRequest") or {}).get("validityPeriod", {}).get("end")
    status = r.get("status")
    provider = (r.get("requester") or {}).get("display")

    # --- Insert ---
    conn.execute(
        """
        INSERT OR IGNORE INTO medications
        (patient_id, medication_name, rxnorm_code, ndc_code,
         instructions, route, dose_value, dose_unit,
         status, start_date, end_date, provider)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            pid,
            medication_name,
            rxnorm_code,
            ndc_code,
            instructions,
            route,
            str(dose_value) if dose_value else None,
            dose_unit,
            status,
            start_date,
            end_date,
            provider
        )
    )


def insert_immunization(conn, pid, r):
    """
    Insert an Immunization resource into the immunizations table,
    storing CVX code and human‐readable vaccine description.
    """
    # vaccineCode is a CodeableConcept
    vc = r.get("vaccineCode", {}) or {}
    vaccine_name = code_display(vc)
    # Extract CVX code and display
    cvx_code = None
    vaccine_display = None
    for cd in (vc.get("coding") or []):
        system = (cd.get("system") or "").lower()
        code_val = cd.get("code")
        if code_val:
            # Many US systems use CVX from http://hl7.org/fhir/sid/cvx
            if "cvx" in system or system.endswith("cvx"):
                cvx_code = code_val
            # Capture display if available
            if cd.get("display"):
                vaccine_display = cd.get("display")
    # Also fallback to text
    if not vaccine_display:
        vaccine_display = vc.get("text")

    date_administered = r.get("occurrenceDateTime") or r.get("occurrenceString") or r.get("occurrencePeriod", {}).get("start")

    conn.execute("""INSERT OR IGNORE INTO immunizations
        (patient_id, vaccine_name, date_administered, cvx_code, vaccine_display)
        VALUES (?, ?, ?, ?, ?)""",
        (pid, vaccine_name, date_administered, cvx_code, vaccine_display))


def insert_lab_result(conn, pid, r):
    """
    Insert an Observation (Lab Result) into the results table.
    Compatible with Epic FHIR R4 Observation (laboratory) structure.
    """

    if not r or r.get("resourceType") != "Observation":
        return

    # --- Basic test name ---
    code_block = r.get("code") or {}
    test_name = code_block.get("text")

    # --- Extract LOINC code ---
    loinc_code = None
    for c in (code_block.get("coding") or []):
        system = (c.get("system") or "").lower()
        if "loinc" in system:
            loinc_code = c.get("code")
            # Use display as name if test_name missing
            if not test_name:
                test_name = c.get("display")
            break
    # Fallback: use display text from Epic-specific system
    if not test_name:
        for c in (code_block.get("coding") or []):
            if c.get("display"):
                test_name = c.get("display")
                break

    # --- Result values ---
    value = None
    unit = None
    if "valueQuantity" in r:
        val_obj = r["valueQuantity"]
        value = val_obj.get("value")
        unit = val_obj.get("unit") or val_obj.get("code")
    elif "valueString" in r:
        value = r["valueString"]
    elif "valueCodeableConcept" in r:
        value = (r["valueCodeableConcept"].get("text") or
                 ((r["valueCodeableConcept"].get("coding") or [{}])[0].get("display")))

    # --- Reference range ---
    reference_range = None
    ref_list = r.get("referenceRange") or []
    if ref_list:
        reference_range = ref_list[0].get("text") or (
            f"{ref_list[0].get('low', {}).get('value', '')}-{ref_list[0].get('high', {}).get('value', '')}"
        )

    # --- Interpretation ---
    interpretation = None
    interps = r.get("interpretation") or []
    if interps and isinstance(interps, list):
        interpretation = (interps[0].get("text") or
                          ((interps[0].get("coding") or [{}])[0].get("display")))

    # --- Dates ---
    effective_date = (r.get("effectiveDateTime") or
                      (r.get("effectivePeriod") or {}).get("start"))
    issued_date = r.get("issued")

    # --- Status ---
    status = r.get("status")

    # --- Encounter link ---
    encounter_id = None
    enc_ref = ((r.get("encounter") or {}).get("reference") or "").split("/")[-1]
    if enc_ref:
        encounter_id = enc_ref

    # --- Insert into DB ---
    conn.execute(
        """
        INSERT OR IGNORE INTO results
        (patient_id, test_name, loinc_code, value, unit, reference_range,
         interpretation, status, effective_date, issued_date, encounter_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            pid,
            test_name,
            loinc_code,
            str(value) if value is not None else None,
            unit,
            reference_range,
            interpretation,
            status,
            effective_date,
            issued_date,
            encounter_id
        )
    )


def insert_vital_or_result(conn, pid, r):
    """
    Insert either a Vital Sign or Lab Observation into the proper table.
    Handles composite vital Observations (e.g., BP with components).
    """

    if not r or r.get("resourceType") != "Observation":
        return

    # --- Basic metadata ---
    code_text = code_display(r.get("code", {}))
    eff = r.get("effectiveDateTime") or (r.get("effectivePeriod") or {}).get("start")
    cats = r.get("category") or []
    cat_codes = [code_display(c) for c in cats]

    is_vital = any("vital" in (c or "").lower() for c in cat_codes)
    is_lab = any("laboratory" in (c or "").lower() or "lab" in (c or "").lower() for c in cat_codes)

    # --- Handle Vitals ---
    if is_vital:
        inserted_any = False

        # Case 1: Composite vital with components (e.g., blood pressure)
        for comp in (r.get("component") or []):
            comp_code_block = comp.get("code", {})
            comp_display = comp_code_block.get("text")
            comp_code = None
            for c in (comp_code_block.get("coding") or []):
                system = (c.get("system") or "").lower()
                if "loinc" in system:
                    comp_code = c.get("code")
                    if not comp_display:
                        comp_display = c.get("display")
                    break

            vq = comp.get("valueQuantity") or {}
            val = vq.get("value")
            unit = vq.get("unit") or vq.get("code")

            conn.execute(
                """INSERT OR IGNORE INTO vitals
                   (patient_id, vital_sign, component_code, component_display, value, unit, effective_date)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    pid,
                    code_text,
                    comp_code,
                    comp_display,
                    str(val) if val is not None else None,
                    unit,
                    eff
                )
            )
            inserted_any = True

        # Case 2: Simple vital (no components)
        if not inserted_any:
            q = r.get("valueQuantity") or {}
            val = q.get("value")
            unit = q.get("unit") or q.get("code")

            conn.execute(
                """INSERT OR IGNORE INTO vitals
                   (patient_id, vital_sign, component_code, component_display, value, unit, effective_date)
                   VALUES (?, ?, NULL, NULL, ?, ?, ?)""",
                (
                    pid,
                    code_text,
                    str(val) if val is not None else None,
                    unit,
                    eff
                )
            )

    elif is_lab:
        insert_lab_result(conn, pid, r)
        
    else:
        # if neither labeled as vital nor lab, default to vitals table if numeric
        if r.get("valueQuantity"):
            conn.execute("""INSERT OR IGNORE INTO vitals
                (patient_id, vital_sign, value, unit, effective_date)
                VALUES (?, ?, ?, ?, ?)""",
                (pid, code_text, str(val) if val is not None else None, unit, eff))

def insert_result_from_report(conn, pid, r):
    # DiagnosticReport — store summary conclusion; individual Observations already captured elsewhere
    name = code_display(r.get("code", {}))
    eff = r.get("effectiveDateTime") or r.get("effectivePeriod", {}).get("start")
    conclusion = r.get("conclusion")
    conn.execute("""INSERT OR IGNORE INTO results
        (patient_id, test_name, value, unit, reference_range, interpretation, effective_date)
        VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (pid, name, None, None, None, conclusion, eff))

def insert_procedure(conn, pid, r):
    name = code_display(r.get("code", {}))
    date = r.get("performedDateTime") or r.get("performedPeriod", {}).get("start")
    provider = None
    conn.execute("""INSERT OR IGNORE INTO procedures
        (patient_id, procedure_name, date, provider)
        VALUES (?, ?, ?, ?)""",
        (pid, name, date, provider))


from striprtf.striprtf import rtf_to_text
from bs4 import BeautifulSoup
import re

def clean_rtf_text(raw_text: str) -> str:
    try:
        return rtf_to_text(raw_text)
    except Exception as e:
        print(f"⚠️ striprtf failed: {e}")
        return raw_text

def clean_html_text(raw_text: str) -> str:
    """
    Clean and normalize HTML or pseudo-HTML content.
    Removes tags, styles, scripts, and excessive whitespace,
    preserving meaningful visible text.
    """
    if not raw_text:
        return ""

    # quick exit if it doesn't look like HTML
    if "<" not in raw_text or ">" not in raw_text:
        return raw_text

    try:
        # Parse leniently
        soup = BeautifulSoup(raw_text, "html.parser")

        # Remove scripts, styles, hidden elements
        for tag in soup(["script", "style", "meta", "link", "head", "noscript"]):
            tag.decompose()

        # Get visible text
        text = soup.get_text(separator=" ", strip=True)

        # Normalize repeated whitespace and weird control chars
        text = re.sub(r"\s+", " ", text)
        text = text.replace("\xa0", " ").strip()

        # Remove leftover inline artifacts (e.g., "style=" snippets)
        text = re.sub(r"style\s*=\s*\"[^\"]*\"", "", text, flags=re.I)
        text = re.sub(r"data-[\w-]+=\"[^\"]*\"", "", text, flags=re.I)

        # Strip anything that looks like an empty bracket artifact
        text = re.sub(r"<[^>]+>", "", text)

        return text
    except Exception as e:
        print(f"⚠️ HTML cleaning failed: {e}")
        # fallback: crude regex-based strip
        text = re.sub(r"<[^>]+>", " ", raw_text)
        return re.sub(r"\s+", " ", text).strip()

def insert_note(conn, pid, note_type, note_date, note_title, note_content, provider, data_type, file_path):
    note_content = clean_rtf_text(note_content)
    note_content = clean_html_text(note_content)
    print(f"⚠️ ⚠️ ⚠️  note content: {note_content}")
    conn.execute("""INSERT OR IGNORE INTO notes
        (patient_id, note_type, note_date, note_title, note_content, provider, data_type, file_path)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (pid, note_type, note_date, note_title, note_content, provider, data_type, file_path))

# === DocumentReference helpers (modified to write files + DB rows) ===

def ensure_dir(p):
    os.makedirs(p, exist_ok=True)

def save_text_file(base_dir, when, dtype, idx, text) -> str:
    ensure_dir(base_dir)
    fname = f"{when}_{re.sub(r'[^A-Za-z0-9_]+','-', dtype)}_{idx}.txt"
    fpath = os.path.join(base_dir, fname)
    with open(fpath, "w", encoding="utf-8") as f:
        f.write(text)
    return fpath

def save_binary_file(base_dir, when, dtype, idx, ext, data: bytes) -> str:
    ensure_dir(base_dir)
    fname = f"{when}_{re.sub(r'[^A-Za-z0-9_]+','-', dtype)}_{idx}{ext}"
    fpath = os.path.join(base_dir, fname)
    with open(fpath, "wb") as f:
        f.write(data)
    return fpath

def materialize_docs_from_docrefs(headers, bundle, patient_id, conn, base=FHIR_BASE, outdir="downloads"):
    """
    Preserves your original two-stage logic, but now writes files AND inserts into SQL 'notes'.
    If text: store both file and content; if non-text: content='NA' but keep data_type and file_path.
    """
    ensure_dir(outdir)
    if not bundle or bundle.get("resourceType") != "Bundle":
        return
    for e in bundle.get("entry", []):
        dr = e.get("resource", {})
        if dr.get("resourceType") != "DocumentReference":
            continue

        when = (dr.get("date") or dr.get("indexed") or "unknown").replace(":", "").replace("T","_")[:19]
        note_type = "unknown"
        # prefer CodeableConcept text if present
        if dr.get("type", {}).get("text"):
            note_type = dr["type"]["text"]
        elif dr.get("type", {}).get("coding"):
            c = dr["type"]["coding"][0]
            note_type = c.get("display") or f"{c.get('system','')}_{c.get('code','')}"

        note_title = dr.get("description") or note_type
        provider = None  # could be derived via author reference if needed

        for i, c in enumerate(dr.get("content", []), start=1):
            att = c.get("attachment", {}) or {}
            ctype = att.get("contentType") or "application/octet-stream"
            # Case A: inline base64 data
            if "data" in att:
                raw = base64.b64decode(att["data"])
                if ctype.startswith("text/"):
                    text = raw.decode(errors="replace")
                    if VERBOSE:
                        print("\n--- NOTE (inline) ---\n", text[:2000])
                    fpath = save_text_file(outdir, when, note_type, i, text)
                    text = cleanup_text_from_note(fpath)
                    insert_note(conn, patient_id, note_type, when, note_title, text, provider, ctype, fpath)
                else:
                    ext = ".pdf" if ctype == "application/pdf" else (".xml" if ctype in ("application/xml","text/xml") else ".bin")
                    fpath = save_binary_file(outdir, when, note_type, i, ext, raw)
                    text = cleanup_text_from_note(fpath)
                    insert_note(conn, patient_id, note_type, when, note_title, "NA", provider, ctype, fpath)
                continue

            # Case B: fetch Binary via URL
            url = att.get("url")
            if not url:
                continue
            bin_url = url if url.startswith("http") else f"{base}/{url.lstrip('/')}"
            r = requests.get(bin_url, headers={**headers, "Accept": ctype})
            if VERBOSE:
                print(f"\n=== Binary fetch === {bin_url} | status {r.status_code} | type {ctype}")
            if r.status_code != 200:
                if VERBOSE:
                    print(r.text[:800])
                continue
            data = r.content
            if ctype.startswith("text/"):
                text = data.decode(errors="replace")
                if VERBOSE:
                    print("\n--- NOTE ---\n", text[:2000])
                fpath = save_text_file(outdir, when, note_type, i, text)
                print(f"fpath is {fpath}")


                insert_note(conn, patient_id, note_type, when, note_title, text, provider, ctype, fpath)
            else:
                ext = ".pdf" if ctype == "application/pdf" else (".xml" if ctype in ("application/xml","text/xml") else ".bin")
                fpath = save_binary_file(outdir, when, note_type, i, ext, data)
                print(f"fpath is {fpath}")

                insert_note(conn, patient_id, note_type, when, note_title, "NA", provider, ctype, fpath)

def fetch_binaries_from_docrefs(headers, bundle, patient_id, conn):
    """
    Your original function followed DocumentReference -> Binary via attachment.url (and printed).
    We keep that behavior but now also write files + insert notes as above.
    """
    if not bundle or bundle.get("resourceType") != "Bundle":
        return
    for e in bundle.get("entry", []):
        res = e.get("resource", {})
        if res.get("resourceType") != "DocumentReference":
            continue
        # Reuse materialization path for consistency (attachment handled there)
        # Just call materialize_docs_from_docrefs on a single-DR bundle
        mini = {"resourceType": "Bundle", "entry": [e]}
        materialize_docs_from_docrefs(headers, mini, patient_id, conn)

# === Bundle dispatcher ===

def dispatch_bundle_to_tables(conn, patient_id, js):
    if not js or js.get("resourceType") != "Bundle":
        return
    for ent in js.get("entry") or []:
        r = ent.get("resource") or {}
        rt = r.get("resourceType")
        if rt == "AllergyIntolerance":
            insert_allergy(conn, patient_id, r)
        elif rt == "Condition":
            insert_problem(conn, patient_id, r, encounter_date_map)
        elif rt == "MedicationRequest":
            insert_med(conn, patient_id, r)
        elif rt == "Immunization":
            insert_immunization(conn, patient_id, r)
        elif rt == "Observation":
            insert_vital_or_result(conn, patient_id, r)
        elif rt == "DiagnosticReport":
            insert_result_from_report(conn, patient_id, r)
        elif rt == "Procedure":
            insert_procedure(conn, patient_id, r)
        elif rt == "Encounter":
            insert_encounter(conn, patient_id, r)
        # Encounters/CarePlan/others are fetched but not inserted (keeping your schema unchanged)
    conn.commit()

# === Flask route (kept) ===

@app.route("/")
def receive_code():

    code = request.args.get("code")
    send_status("Received authorization code")
    
    if not code:
        return "No code received in URL"

    if VERBOSE:
        print("\n=== Received authorization code ===")
        print(code)

    # Exchange code for token
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT_URI,
        "client_id": CLIENT_ID
    }
    tok = requests.post(TOKEN_URL, data=data)
    send_status("Exchanging token with Epic")

    if VERBOSE:
        print("\n=== Token response status ===", tok.status_code)
        print("Headers:", dict(tok.headers))

    tok.raise_for_status()
    token_json = safe_json(tok)
    if VERBOSE:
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

    # DB
    conn = init_db()

    # Read-by-id: Patient/{patient_id}
    pat_url = f"{FHIR_BASE}/Patient/{patient_id}"
    patient_json = get_and_print(headers, "Patient by id", pat_url)
    pid = insert_patient(conn, patient_json)
    if VERBOSE:
        print("DB patient_id:", pid)

    # Quick checks from your code (kept, but no JSON saving)
    cond = requests.get(f"{FHIR_BASE}/Condition?patient={patient_id}", headers=headers)
    if VERBOSE:
        print('patient conditions', json.dumps(safe_json(cond), indent=2))
    obs = requests.get(f"{FHIR_BASE}/Observation?patient={patient_id}&category=laboratory", headers=headers)
    if VERBOSE:
        print('patient labs', json.dumps(safe_json(obs), indent=2))

    # Process these two into DB
    try:
        dispatch_bundle_to_tables(conn, pid, safe_json(cond))
        dispatch_bundle_to_tables(conn, pid, safe_json(obs))
    except Exception as e:
        if VERBOSE:
            print("Initial cond/obs ingest error:", e)

    if VERBOSE:
        print("\n=== Condition status ===", cond.status_code)
        print("\n=== Observation status ===", obs.status_code)

    # --- Additional R4 resource pulls (kept as in your original) ---
    FETCHES = [
        ("AllergyIntolerance (all)", f"{FHIR_BASE}/AllergyIntolerance?patient={patient_id}"),

        ("Encounter (patient chart)", f"{FHIR_BASE}/Encounter?patient={patient_id}"),

        ("Medication (referenced)",    f"{FHIR_BASE}/Medication?patient={patient_id}"),
        ("MedicationRequest (orders)", f"{FHIR_BASE}/MedicationRequest?patient={patient_id}"),

        ("Condition (problem-list-item)",   f"{FHIR_BASE}/Condition?patient={patient_id}&category=problem-list-item"),
        ("Condition (encounter-diagnosis)", f"{FHIR_BASE}/Condition?patient={patient_id}&category=encounter-diagnosis"),
        ("Condition (health-concern)",      f"{FHIR_BASE}/Condition?patient={patient_id}&category=health-concern"),

        ("CarePlan (longitudinal)", f"{FHIR_BASE}/CarePlan?patient={patient_id}"),

        ("CareTeam", f"{FHIR_BASE}/CareTeam?patient={patient_id}"),

        ("Device (implants)", f"{FHIR_BASE}/Device?patient={patient_id}"),

        ("DiagnosticReport (results)", f"{FHIR_BASE}/DiagnosticReport?patient={patient_id}"),

        ("DocumentReference (clinical-notes)", f"{FHIR_BASE}/DocumentReference?patient={patient_id}&category=clinical-note"),
        ("DocumentReference (generated-CCDA)", f"{FHIR_BASE}/DocumentReference?patient={patient_id}&type=http://loinc.org|34133-9"),
        ("DocumentReference (labs)", f"{FHIR_BASE}/DocumentReference?patient={patient_id}&category=labs"),

        ("Goal (patient)", f"{FHIR_BASE}/Goal?patient={patient_id}"),

        ("Immunization", f"{FHIR_BASE}/Immunization?patient={patient_id}"),

        ("Observation (Labs)", f"{FHIR_BASE}/Observation?patient={patient_id}&category=laboratory"),
        ("Observation (social-history)", f"{FHIR_BASE}/Observation?patient={patient_id}&category=social-history"),
        ("Observation (vital-signs)",    f"{FHIR_BASE}/Observation?patient={patient_id}&category=vital-signs"),

        ("PractitionerRole (by patient)", f"{FHIR_BASE}/PractitionerRole?patient={patient_id}"),

        ("Procedure (orders & surgeries)", f"{FHIR_BASE}/Procedure?patient={patient_id}"),

        ("Provenance", f"{FHIR_BASE}/Provenance?patient={patient_id}"),

        ("RelatedPerson (proxy)", f"{FHIR_BASE}/RelatedPerson?patient={patient_id}"),

        # Broad pulls retained
        ("Location (search)", f"{FHIR_BASE}/Location?_count=10"),
        ("Organization (search)", f"{FHIR_BASE}/Organization?_count=10"),
    ]

    docref_bundles = []
    send_status("Downloading and processing:")

    for label, url in FETCHES:
        send_status(f"requesting {label} from EPIC")

        js = get_and_print(headers, label, url)
        # ingest into DB
        dispatch_bundle_to_tables(conn, pid, js)

        # keep docrefs for binary follow-up
        if js and isinstance(js, dict) and js.get("resourceType") == "Bundle" and label.startswith("DocumentReference"):
            docref_bundles.append(js)

        send_status(f"Done collecting all {label}!")
        
    send_status(f"Downloading notes, total count: {str(len(docref_bundles))}")
    # Follow DocumentReference -> Binary for notes/CCDA/labs content (kept)
    for b in docref_bundles:
        materialize_docs_from_docrefs(headers, b, pid, conn)
        fetch_binaries_from_docrefs(headers, b, pid, conn)

    # If Patient.managingOrganization exists, read it (and any Locations it references) — kept
    try:
        org_ref = (patient_json or {}).get("managingOrganization", {}).get("reference")
        if org_ref:
            org_url = org_ref if org_ref.startswith("http") else f"{FHIR_BASE}/{org_ref}"
            _ = get_and_print(headers, "Organization (managingOrganization)", org_url)
            # optional: could store org metadata elsewhere if schema extended
    except Exception as e:
        if VERBOSE:
            print("Org/Location follow error:", e)

    send_status("Done!")
    conn.commit()
    conn.close()

    return f"""
    <html>
      <body style="font-family: sans-serif; text-align:center; padding-top:40px;">
        <script>
          // Notify the opener (React) that we're done
          if (window.opener) {{
            window.opener.postMessage({{
              status: "ok",
              db_name: "{DB_PATH}"
            }}, "*");
          }}

          // Optional visible confirmation for a second
          document.write("<h3>FHIR data successfully stored in {DB_PATH}.<br>Closing...</h3>");

          // Automatically close popup after 1 second
          setTimeout(() => window.close(), 1000);
        </script>
      </body>
    </html>
    """

    # return "<h3>FHIR data successfully stored in SQLite (with notes saved to files + paths in DB).</h3>"
# @app.route("/events")
# def stream_events():
#     """Server-Sent Events endpoint for live status updates."""
#     def event_stream():
#         # Keep listening for new status messages forever
#         while True:
#             msg = status_queue.get()
#             yield f"data: {msg}\n\n"  # newline twice = "end of event"
#     return Response(event_stream(), mimetype="text/event-stream")

@app.route("/events")
def stream_events():
    """SSE endpoint: keeps streaming messages."""
    def event_stream():
        # Immediately yield a connected message
        yield "data: Connected to /events\n\n"
        while True:
            msg = status_queue.get()
            yield f"data: {msg}\n\n"
    return Response(event_stream(), mimetype="text/event-stream")

# @app.route("/test_sse")
# def test_sse():
#     send_status("Step 1: connected")
#     send_status("Step 2: processing")
#     send_status("Step 3: done")
#     return "Sent a few messages!"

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
