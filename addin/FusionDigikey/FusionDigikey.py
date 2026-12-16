"""FusionDigikey add-in.

Button "Import DigiKey part" (library editor): pick the DigiKey / Ultra Librarian
zip or .lbr, confirm the part number, and the add-in
  1. unzips it (zip only),
  2. runs the matching repo script with the venv: component.py, capacitor.py or
     inductor.py on the download, or resistor.py on just the part number (templates),
  3. COPYs the resulting device set into the library that is open,
  4. checks the device set and every attribute made it into the library,
  5. opens the 3D package editor, inserts the STEP and checks it sits centred on the pads
     (you check pin 1, click Finish, choose Save).
It never saves the library: you review and save it yourself.

Dev job folder: while jobs/ENABLED exists, any jobs/*.json dropped in is run on
Fusion's main thread and answered in jobs/<name>.result.json. This lets a tool
outside Fusion drive tests even while the library editor is active.
"""

import adsk.core
import hashlib
import json
import os
import re
import subprocess
import threading
import time
import traceback
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime

ADDIN_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.abspath(os.path.join(ADDIN_DIR, "..", ".."))
VENV_PY = os.path.join(REPO_DIR, "env", "Scripts", "python.exe")
WORK_DIR = os.path.join(REPO_DIR, "work")
JOBS_DIR = os.path.join(ADDIN_DIR, "jobs")
LOG_PATH = os.path.join(ADDIN_DIR, "log.txt")

CMD_ID = "b3FusionDigikeyImport"
JOB_EVENT_ID = "b3FusionDigikeyJob"
REAL_LIBRARY_PREFIX = "B3"  # dev jobs refuse these libraries unless allow_real

_app = None
_ui = None
_handlers = []
_controls = []
_job_event = None
_stop_flag = threading.Event()
_watcher = None


# ---------------------------------------------------------------- logging

def log(msg):
    line = "%s  %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


# ---------------------------------------------------------------- helpers

def active_library_doc():
    doc = _app.activeDocument
    if doc is None or "LibraryDocument" not in doc.objectType:
        return None
    return doc


def library_snapshot(doc):
    """{'packages': {name: id}, 'symbols': {name: id}} of an open library."""
    lib = doc.library
    return {
        "packages": {lib.packages.item(i).name: lib.packages.item(i).id for i in range(lib.packages.count)},
        "symbols": {lib.symbols.item(i).name: lib.symbols.item(i).id for i in range(lib.symbols.count)},
    }


def names_in_file(lbr, tag):
    root = ET.parse(lbr).getroot()
    return sorted({e.get("name") for e in root.iter(tag)})


def library_deviceset_names(doc):
    """Device set names in an open library, via the read-only electron API."""
    try:
        lib = doc.library
        return {lib.deviceSets.item(i).name for i in range(lib.deviceSets.count)}
    except Exception as e:
        log("could not read device sets: %s" % e)
        return None


DOWNLOADS = os.path.join(os.path.expanduser("~"), "Downloads")
RECENT_HOURS = 24         # only downloads this new are considered
STEP_PAIR_MINUTES = 30    # a separate STEP download must be this close to the library download
PART_EXTS = (".zip", ".lbr", ".stp", ".step")


def _zip_contents(path):
    """(has_lbr, has_step, names) for a zip; ignores unreadable zips."""
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
    except Exception:
        return False, False, []
    low = [n.lower() for n in names]
    return (any(n.endswith(".lbr") for n in low),
            any(n.endswith((".stp", ".step")) for n in low), names)


def find_downloads(pn, folder=DOWNLOADS):
    """Pick the library download and the STEP download for a part from Downloads.

    Returns {"lbr": path|None, "step": path|None, "note": str}."""
    now = time.time()
    cands = []
    for fn in os.listdir(folder):
        path = os.path.join(folder, fn)
        if not fn.lower().endswith(PART_EXTS) or not os.path.isfile(path):
            continue
        mtime = os.path.getmtime(path)
        if now - mtime > RECENT_HOURS * 3600:
            continue
        low = fn.lower()
        if low.endswith(".zip"):
            has_lbr, has_step, names = _zip_contents(path)
        else:
            has_lbr, has_step, names = low.endswith(".lbr"), low.endswith((".stp", ".step")), [fn]
        if not (has_lbr or has_step):
            continue
        key = re.sub(r"[^a-z0-9]", "", (pn or "").lower())
        text = re.sub(r"[^a-z0-9]", "", (fn + " " + " ".join(names)).lower())
        cands.append({"path": path, "mtime": mtime, "lbr": has_lbr, "step": has_step,
                      "pn_match": bool(key) and _pn_in(key, text)})
    cands.sort(key=lambda c: c["mtime"], reverse=True)

    # Only a download whose name/contents carry the part number is ever auto-picked:
    # falling back to "newest" once imported the wrong part (R47 zip for a 1R0 PN).
    other = [c for c in cands if c["lbr"] and not c["pn_match"]]
    lib = [c for c in cands if c["lbr"] and c["pn_match"]]
    lib = lib[0] if lib else None
    step = None
    if lib and lib["step"]:
        step = lib
    else:
        steps = [c for c in cands if c["step"] and c is not lib]
        if lib:
            steps = [c for c in steps if c["pn_match"]
                     or abs(c["mtime"] - lib["mtime"]) <= STEP_PAIR_MINUTES * 60]
        else:
            steps = [c for c in steps if c["pn_match"]]
        steps = sorted(steps, key=lambda c: (not c["pn_match"], -c["mtime"]))
        step = steps[0] if steps else None

    def describe(c, what):
        if not c and what == "Library" and other:
            return ("Library: NO download for %s in Downloads.\n"
                    "(Newest is %s: a different part, not used.)"
                    % (pn, os.path.basename(other[0]["path"])))
        if not c:
            return "%s: none found in Downloads (last %d h)" % (what, RECENT_HOURS)
        mins = int((now - c["mtime"]) / 60)
        return "%s: %s (%d min ago)" % (what, os.path.basename(c["path"]), mins)

    note = describe(lib, "Library") + "<br>" + (
        "3D: same file" if lib and step is lib else describe(step, "3D"))
    return {"lbr": lib["path"] if lib else None,
            "step": step["path"] if step and step is not lib else None,
            "note": note}


def unpack(sources):
    """Unzip/collect the given files. Return (lbr_path, step_paths, work_folder)."""
    if isinstance(sources, str):
        sources = [sources]
    stem = os.path.splitext(os.path.basename(sources[0]))[0]
    dest = os.path.join(WORK_DIR, "%s_%s" % (stem, datetime.now().strftime("%Y%m%d_%H%M%S")))
    os.makedirs(dest, exist_ok=True)
    lbrs, steps = [], []
    for src in sources:
        low = src.lower()
        if low.endswith(".lbr"):
            lbrs.append(src)
        elif low.endswith((".stp", ".step")):
            steps.append(src)
        elif low.endswith(".zip"):
            sub = os.path.join(dest, os.path.splitext(os.path.basename(src))[0])
            with zipfile.ZipFile(src) as z:
                for name in z.namelist():
                    target = os.path.abspath(os.path.join(sub, name))
                    if not target.startswith(os.path.abspath(sub) + os.sep):
                        raise ValueError("Unsafe path in zip: %s" % name)
                z.extractall(sub)
            for root, _, files in os.walk(sub):
                for fn in files:
                    f = fn.lower()
                    if f.endswith(".lbr"):
                        lbrs.append(os.path.join(root, fn))
                    elif f.endswith((".stp", ".step")):
                        steps.append(os.path.join(root, fn))
        else:
            raise ValueError("Not a .zip, .lbr or STEP file: %s" % src)
    if len(lbrs) != 1:
        raise ValueError("Expected exactly one .lbr, found %d: %s" % (len(lbrs), lbrs))
    # Ultra Librarian zips carry the same STEP twice (root and Fusion360/): keep one per content.
    seen, unique = set(), []
    for s in steps:
        with open(s, "rb") as fh:
            body = fh.read()
        i = body.find(b"\nDATA;")   # the HEADER holds a timestamp that differs between copies
        h = hashlib.sha1(body[i:] if i >= 0 else body).hexdigest()
        if h not in seen:
            seen.add(h)
            unique.append(s)
    return lbrs[0], unique, dest


# Part type -> (script in the repo, does it take the downloaded .lbr?)
# resistor.py builds from templates/TEMPLATE_<pkg>_RESISTOR.lbr and takes only the part number.
PART_TYPES = {
    "Component": ("component.py", True),
    "Capacitor": ("capacitor.py", True),
    "Inductor": ("inductor.py", True),
    "Resistor": ("resistor.py", False),
}


def guess_part_type(library_name):
    n = library_name.upper()
    for key, kind in (("RES", "Resistor"), ("CAP", "Capacitor"), ("IND", "Inductor")):
        if key in n:
            return kind
    return "Component"


def run_repo_script(kind, lbr, pn):
    script, takes_lbr = PART_TYPES[kind]
    if not os.path.exists(VENV_PY):
        raise RuntimeError("Repo venv python not found: %s" % VENV_PY)
    args = [VENV_PY, os.path.join(REPO_DIR, script)] + ([lbr] if takes_lbr else []) + [pn]
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    p = subprocess.run(
        args, cwd=REPO_DIR, capture_output=True, timeout=120, env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    out = p.stdout.decode("utf-8", "replace") + p.stderr.decode("utf-8", "replace")
    log("%s exit %d:\n%s" % (script, p.returncode, out.strip()))
    # DigiKey lists some parts without the maker's dashes (Molex 504050-1291 is
    # 5040501291): if not found, try once more with only letters and digits.
    plain = re.sub(r"[^A-Za-z0-9]", "", pn or "")
    if p.returncode != 0 and "Part not found" in out and plain and plain != pn:
        log("not found as %r, retrying as %r" % (pn, plain))
        return run_repo_script(kind, lbr, plain)
    if p.returncode != 0:
        raise RuntimeError("%s failed:\n%s" % (script, out.strip()))
    m = re.search(r"^Saved:\s*(.+?)\s*$", out, re.M)
    if not m:
        raise RuntimeError("%s did not report a saved file:\n%s" % (script, out.strip()))
    saved = m.group(1)
    if not os.path.isabs(saved):  # resistor.py / inductor.py save relative to the repo
        saved = os.path.join(REPO_DIR, saved)
    if not os.path.exists(saved):
        raise RuntimeError("%s reported %s but the file is not there." % (script, saved))
    return os.path.normpath(saved), out


def devicesets_in_file(lbr):
    root = ET.parse(lbr).getroot()
    return [ds.get("name") for ds in root.iter("deviceset")]


def _norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _pn_in(key, text):
    """True if the normalised PN is in text, allowing ONE extra letter inserted anywhere
    (TDK: ALM-1R0 -> ALMA1R0). Never allows a changed or missing character, so a
    different value code (R47 vs 1R0, 1R0 vs 1R5) still fails."""
    if not key:
        return False
    if key in text:
        return True
    letters = "abcdefghijklmnopqrstuvwxyz"
    return any(key[:i] + c + key[i:] in text for i in range(1, len(key)) for c in letters)


def drop_density_variants(lbr):
    """Ultra Librarian ships nominal / -M / -L density footprints. Keep only the nominal
    device and package (in place). Returns the dropped package names."""
    tree = ET.parse(lbr)
    root = tree.getroot()
    pkgs = root.find(".//packages")
    names = {p.get("name") for p in root.iter("package")}
    drop = {n for n in names if re.search(r"-[MLN]$", n) and n[:-2] in names}
    if not drop:
        return []
    for ds in root.iter("deviceset"):
        devs = ds.find("devices")
        for d in list(devs):
            if d.get("package") in drop:
                devs.remove(d)
    for p in list(pkgs):
        if p.get("name") in drop:
            pkgs.remove(p)
    tree.write(lbr, encoding="utf-8", xml_declaration=True)
    return sorted(drop)


def trim_family_library(lbr, pn):
    """Manufacturer 'family' libraries (e.g. Wurth WE-SPXO: 18 device sets, one
    technology per order code) hold many parts. Keep only the device set / device /
    technology that carries this part number, plus the packages, symbols and 3D
    packages it uses. Raises if the part is not in the library.

    Returns None for a single-part library (left untouched), else a short note."""
    tree = ET.parse(lbr)
    root = tree.getroot()
    dsets = list(root.iter("deviceset"))
    if len(dsets) <= 1:
        return None
    key = _norm(pn)
    hits = []
    for ds in dsets:
        for dev in ds.iter("device"):
            for tech in dev.iter("technology"):
                text = " ".join([ds.get("name") or "", dev.get("name") or "",
                                 tech.get("name") or ""] +
                                [a.get("value") or "" for a in tech.iter("attribute")])
                if _pn_in(key, _norm(text)):
                    hits.append((ds, dev, tech))
    if not hits:
        raise RuntimeError(
            "The downloaded library has %d different parts (%s ...) and %s is NOT one of them.\n\n"
            "Nothing was imported. This download can't make the part: get a library that "
            "contains %s (e.g. Ultra Librarian or SnapEDA on its DigiKey page)."
            % (len(dsets), ", ".join(d.get("name") for d in dsets[:3]), pn, pn))
    keep_ds = {id(h[0]) for h in hits}
    if len(keep_ds) > 1:
        raise RuntimeError("%s matches %d different parts in the downloaded library; "
                           "nothing was imported." % (pn, len(keep_ds)))
    ds, _, _ = hits[0]
    keep_dev = {id(h[1]) for h in hits}
    keep_tech = {id(h[2]) for h in hits}
    for parent in root.iter("devicesets"):
        for d in list(parent):
            if d is not ds:
                parent.remove(d)
    for devs in ds.iter("devices"):
        for d in list(devs):
            if id(d) not in keep_dev:
                devs.remove(d)
    for techs in ds.iter("technologies"):
        for t in list(techs):
            if id(t) not in keep_tech:
                techs.remove(t)
    used_pkgs = {d.get("package") for d in ds.iter("device")}
    used_syms = {g.get("symbol") for g in ds.iter("gate")}
    used_p3d = {pi.get("package3d_urn") or pi.get("package3d") for pi in ds.iter("package3dinstance")}
    for parent in root.iter("packages"):
        for x in list(parent):
            if x.get("name") not in used_pkgs:
                parent.remove(x)
    for parent in root.iter("symbols"):
        for x in list(parent):
            if x.get("name") not in used_syms:
                parent.remove(x)
    for parent in root.iter("packages3d"):
        for x in list(parent):
            # keep a 3D package only if the device links it or it is for a kept package
            pkgs_of = {pi.get("package") for pi in x.iter("packageinstance")}
            if not (pkgs_of & used_pkgs or x.get("urn") in used_p3d or x.get("name") in used_p3d):
                parent.remove(x)
    tree.write(lbr, encoding="utf-8", xml_declaration=True)
    return "kept %s / %s from a %d-part library" % (
        ds.get("name"), hits[0][2].get("name") or hits[0][1].get("name"), len(dsets))


def check_download_is_pn(lbr, sources, pn):
    """Refuse a download that isn't for this part number.

    Passes when the PN appears in a source file name, the .lbr name, or a device
    (device set name + device suffix, e.g. TPS62903 + RPJR) inside the .lbr."""
    key = _norm(pn)
    root = ET.parse(lbr).getroot()
    parts = []
    for ds in root.iter("deviceset"):
        for dev in ds.iter("device"):
            parts.append((ds.get("name") or "") + (dev.get("name") or ""))
    texts = [os.path.basename(s) for s in sources] + [os.path.basename(lbr)] + parts
    if any(_pn_in(key, _norm(t)) for t in texts):
        return
    raise RuntimeError(
        "Wrong download: you asked for %s but the files are\n%s\n(part in the library: %s).\n\n"
        "Nothing was imported. Download %s's files and try again.\n"
        "(If they really are for this part, rename the zip to include the part number.)"
        % (pn, "\n".join(os.path.basename(s) for s in sources),
           ", ".join(parts) or "none", pn))


def has_3d_link(lbr):
    """True when the .lbr already links a cloud 3D package (e.g. your resistor templates)."""
    root = ET.parse(lbr).getroot()
    return any((p.get("wip_urn") or p.get("urn")) for p in root.iter("package3d"))


def packages_in_file(lbr):
    root = ET.parse(lbr).getroot()
    return [p.get("name") for p in root.iter("package")]


def verify_attributes(doc, lbr, names):
    """Compare every technology attribute in the .lbr with what Fusion now holds."""
    expected = {}
    for ds in ET.parse(lbr).getroot().iter("deviceset"):
        if ds.get("name") not in names:
            continue
        for dev in ds.iter("device"):
            for tech in dev.iter("technology"):
                for a in tech.iter("attribute"):
                    expected[(ds.get("name"), dev.get("name") or "", tech.get("name") or "",
                              (a.get("name") or "").upper())] = a.get("value") or ""
    actual = {}
    try:
        lib = doc.library
        for i in range(lib.deviceSets.count):
            ds = lib.deviceSets.item(i)
            if ds.name not in names:
                continue
            for j in range(ds.devices.count):
                dev = ds.devices.item(j)
                for k in range(dev.technologies.count):
                    tech = dev.technologies.item(k)
                    for m in range(tech.attributes.count):
                        a = tech.attributes.item(m)
                        actual[(ds.name, dev.name or "", tech.name or "", (a.name or "").upper())] = a.value or ""
    except Exception as e:
        return ["could not read attributes back: %s" % e]
    problems = []
    for key, val in expected.items():
        if key not in actual:
            problems.append("%s missing in Fusion" % "/".join(key))
        elif actual[key] != val:
            problems.append("%s: file %r, Fusion %r" % ("/".join(key), val, actual[key]))
    log("attribute check: %d expected, %d problems" % (len(expected), len(problems)))
    return problems


def verify_reuse(doc, snap, lbr, names, reused_pkgs, reused_syms):
    """After COPY: nothing duplicated, reused package/symbol entities unchanged,
    every imported device points at the package the file names."""
    problems = []
    after = library_snapshot(doc)
    added_pkgs = sorted(set(after["packages"]) - set(snap["packages"]))
    added_syms = sorted(set(after["symbols"]) - set(snap["symbols"]))
    # Only what the imported device sets actually use gets copied: downloads often carry
    # spare symbols/packages (e.g. UL's unused INDV symbol), which must not count.
    used_pkgs, used_syms = set(), set()
    for ds in ET.parse(lbr).getroot().iter("deviceset"):
        if ds.get("name") not in names:
            continue
        used_pkgs |= {d.get("package") for d in ds.iter("device") if d.get("package")}
        used_syms |= {g.get("symbol") for g in ds.iter("gate") if g.get("symbol")}
    want_new_pkgs = sorted(used_pkgs - set(reused_pkgs))
    want_new_syms = sorted(used_syms - set(reused_syms))
    if added_pkgs != want_new_pkgs:
        problems.append("packages added %s, expected %s" % (added_pkgs, want_new_pkgs))
    if added_syms != want_new_syms:
        problems.append("symbols added %s, expected %s" % (added_syms, want_new_syms))
    for n in reused_pkgs:
        if after["packages"].get(n) != snap["packages"][n]:
            problems.append("existing package %s was replaced" % n)
    for n in reused_syms:
        if after["symbols"].get(n) != snap["symbols"][n]:
            problems.append("existing symbol %s was replaced" % n)
    expected_pkg = {}
    for ds in ET.parse(lbr).getroot().iter("deviceset"):
        for dev in ds.iter("device"):
            expected_pkg[(ds.get("name"), dev.get("name") or "")] = dev.get("package")
    lib = doc.library
    for i in range(lib.deviceSets.count):
        ds = lib.deviceSets.item(i)
        if ds.name not in names:
            continue
        for j in range(ds.devices.count):
            dev = ds.devices.item(j)
            want = expected_pkg.get((ds.name, dev.name or ""))
            got = dev.package.name if dev.package else None
            if want != got:
                problems.append("%s device %r uses package %r, expected %r" % (ds.name, dev.name, got, want))
    log("reuse check: %s" % (problems or "ok"))
    return problems


def rename_clashes(lbr, pkgs, syms, pn, lib_pkgs, lib_syms):
    """Write a copy of the .lbr where each clashing package / symbol gets the suffix _<PN>.
    Returns (new_lbr_path, {old: new})."""
    tag = re.sub(r"[^A-Za-z0-9_.-]", "_", pn)
    tree = ET.parse(lbr)
    root = tree.getroot()
    renamed = {}
    for old in pkgs:
        new = "%s_%s" % (old, tag)
        if new in lib_pkgs:
            raise RuntimeError("Library already has package %s too. Nothing imported." % new)
        for e in root.iter("package"):
            if e.get("name") == old:
                e.set("name", new)
        for e in root.iter("device"):
            if e.get("package") == old:
                e.set("package", new)
        for e in root.iter("package3d"):       # 3D packages point back at their footprint
            for inst in e.iter("packageinstance"):
                if inst.get("name") == old:
                    inst.set("name", new)
        renamed[old] = new
    for old in syms:
        new = "%s_%s" % (old, tag)
        if new in lib_syms:
            raise RuntimeError("Library already has symbol %s too. Nothing imported." % new)
        for e in root.iter("symbol"):
            if e.get("name") == old:
                e.set("name", new)
        for e in root.iter("gate"):
            if e.get("symbol") == old:
                e.set("symbol", new)
        renamed[old] = new
    out = lbr[:-4] + "_safe.lbr"
    tree.write(out, encoding="utf-8", xml_declaration=True)
    return out, renamed


def import_part(source, pn=None, allow_real=True, kind="Component", allow_new_packages=False):
    """The whole import. Raises on any problem; returns a summary dict."""
    doc = active_library_doc()
    if doc is None:
        raise RuntimeError("Open the target library in Fusion's library editor first.")
    lib_name = doc.name
    if not allow_real and lib_name.upper().startswith(REAL_LIBRARY_PREFIX):
        raise RuntimeError("Refusing to import into real library '%s' from a dev job." % lib_name)

    script, takes_lbr = PART_TYPES[kind]
    if takes_lbr:
        lbr, steps, folder = unpack(source)
        if pn:
            trimmed = trim_family_library(lbr, pn)
            if trimmed:
                log("family library: %s" % trimmed)
            check_download_is_pn(lbr, source if isinstance(source, list) else [source], pn)
            dropped = drop_density_variants(lbr)
            if dropped:
                log("dropped density variants: %s" % dropped)
            lbr, script_out = run_repo_script(kind, lbr, pn)
        else:
            script_out = None
    else:
        if not pn:
            raise RuntimeError("%s needs a part number." % script)
        lbr, script_out = run_repo_script(kind, None, pn)
        steps, folder = [], os.path.dirname(lbr)

    names = devicesets_in_file(lbr)
    if not names:
        raise RuntimeError("No device set found in %s" % lbr)

    before = library_deviceset_names(doc)
    if before is not None:
        clash = [n for n in names if n in before]
        if clash:
            raise RuntimeError("Library '%s' already has %s. Nothing imported." % (lib_name, clash))

    # Packages and symbols: resistors must reuse the library's own; everything else
    # brings its own and must not touch (overwrite or merge) an existing one.
    snap = library_snapshot(doc)
    file_pkgs, file_syms = names_in_file(lbr, "package"), names_in_file(lbr, "symbol")
    have_pkgs = [n for n in file_pkgs if n in snap["packages"]]
    have_syms = [n for n in file_syms if n in snap["symbols"]]
    if kind == "Resistor":
        lacking = [n for n in file_pkgs if n not in snap["packages"]] +                   [n for n in file_syms if n not in snap["symbols"]]
        if lacking and not allow_new_packages:
            raise RuntimeError(
                "Resistors reuse the library's existing package and symbol, but '%s' has no %s. "
                "Wrong library? Nothing imported." % (lib_name, lacking))
    elif have_pkgs or have_syms:
        # Caps / inductors / components bring their own package. A same-name one already in
        # the library is left alone: the incoming one gets a part-specific name instead.
        lbr, renamed = rename_clashes(lbr, have_pkgs, have_syms, pn or names[0],
                                      set(snap["packages"]), set(snap["symbols"]))
        log("renamed to avoid clashes: %s" % renamed)
        have_pkgs, have_syms = [], []

    lbr_fwd = lbr.replace("\\", "/")
    results = {}
    for n in names:
        cmd = "Electron.run \"COPY '%s.dev@%s'\"" % (n, lbr_fwd)
        log("text command: %s" % cmd)
        results[n] = _app.executeTextCommand(cmd)

    summary = {
        "library": lib_name,
        "lbr": lbr,
        "devicesets": names,
        "copy_results": results,
        "snapshot": snap,
        "reused_packages": have_pkgs,
        "reused_symbols": have_syms,
        "packages_in_file": packages_in_file(lbr),
        "step_files": steps,
        "work_folder": folder,
        "part_type": kind,
        "script_output": script_out,
        "has_3d_link": has_3d_link(lbr),
        "renamed": renamed if kind != "Resistor" and "renamed" in locals() else {},
    }
    log("copy sent: %s" % json.dumps({k: v for k, v in summary.items() if k != "snapshot"}, indent=1))
    return summary


# ---------------------------------------------------------------- staged pipeline
# Fusion applies a COPY asynchronously, and reading the library while it is still
# changing gave wrong answers (and once crashed Fusion). So: copy, then wait until
# every device set is present, let it settle, and only then check.

_pipeline = {}
LAST_IMPORT = os.path.join(ADDIN_DIR, "last_import.json")


def tell(msg):
    """Message box for button runs; log only for dev jobs (a box would block them)."""
    log("TELL: " + msg.replace("\n", " | "))
    if _pipeline.get("interactive", True):
        _ui.messageBox(msg)


def begin_import(sources, pn, kind, allow_real, allow_new_packages=False,
                 interactive=True, attach3d=True, auto_finish=False):
    global _pipeline
    _pipeline = {"interactive": interactive}
    ctx = import_part(sources, pn, allow_real=allow_real, kind=kind,
                      allow_new_packages=allow_new_packages)
    ctx.update(interactive=interactive, attach3d=attach3d, auto_finish=auto_finish,
               tries=0, seen_at=None, stage="copied")
    _pipeline = ctx
    _later("verify", 1.0)
    return ctx


def _find_library(name):
    for d in _app.documents:
        if d.name == name and "LibraryDocument" in d.objectType:
            return d
    return None


def verify_stage():
    ctx = _pipeline
    if not ctx or ctx.get("stage") != "copied":
        return
    doc = _find_library(ctx["library"])
    if doc is None:
        ctx["stage"] = "failed"
        tell("Library %s is no longer open; could not check the import." % ctx["library"])
        return
    present = library_deviceset_names(doc) or set()
    if not all(n in present for n in ctx["devicesets"]):
        ctx["tries"] += 1
        if ctx["tries"] <= 40:          # up to ~20 s
            _later("verify", 0.5)
            return
    elif ctx["seen_at"] is None:        # present: give Fusion one more moment to settle
        ctx["seen_at"] = time.time()
        _later("verify", 1.0)
        return

    names = ctx["devicesets"]
    problems = []
    missing = [n for n in names if n not in present]
    if missing:
        problems.append("Not in the library after 20 s: %s" % missing)
    else:
        attr_problems = verify_attributes(doc, ctx["lbr"], names)
        # Fusion sometimes isn't ready to hand back attributes right after the copy
        # (InternalValidationError ... RowCount() >= 1): wait and read again, up to ~5 s.
        if (attr_problems and attr_problems[0].startswith("could not read attributes")
                and ctx.setdefault("attr_tries", 0) < 10):
            ctx["attr_tries"] += 1
            log("attributes not readable yet (try %d), retrying" % ctx["attr_tries"])
            _later("verify", 0.5)
            return
        problems += attr_problems
        problems += verify_reuse(doc, ctx["snapshot"], ctx["lbr"], names,
                                 ctx["reused_packages"], ctx["reused_symbols"])
    ctx["problems"] = problems
    ctx["stage"] = "checked"
    with open(LAST_IMPORT, "w", encoding="utf-8") as f:
        json.dump({k: v for k, v in ctx.items() if k != "snapshot"}, f, indent=1, default=str)

    parts = ", ".join(names)
    if ctx.get("renamed"):
        parts += " (new name%s to avoid clashing with existing ones: %s)" % (
            "s" if len(ctx["renamed"]) > 1 else "",
            ", ".join("%s -> %s" % kv for kv in ctx["renamed"].items()))
    if missing:
        tell("Import of %s into %s did not land:\n\n%s" % (parts, ctx["library"], "\n".join(problems)))
        return
    # Check problems no longer block the 3D model: it is still placed, and the
    # problems are listed in the final message so you can review before saving.
    warn = ("CHECK BEFORE SAVING:\n%s\n\n" % "\n".join(problems)) if problems else ""
    ctx["warn"] = warn
    if not ctx["attach3d"]:
        tell(warn + "Imported %s into %s." % (parts, ctx["library"]))
        return
    skipped = start_attach_3d(ctx, ctx["auto_finish"])
    if skipped == "ALREADY_LINKED":
        tell(warn + "Imported %s into %s.\n"
             "It uses the library's existing package and 3D model.\n\n"
             "Review the part, then save the library." % (parts, ctx["library"]))
    elif skipped:
        tell(warn + "Imported %s into %s.\n\n"
             "3D model not attached: %s.\n\nReview the part, then save the library."
             % (parts, ctx["library"], skipped))


# ---------------------------------------------------------------- 3D model

STEP_EVENT_ID = "b3FusionDigikeyStep"
_step_event = None
_attach = {}


def _later(stage, delay):
    threading.Timer(delay, lambda: _app.fireCustomEvent(STEP_EVENT_ID, stage)).start()


def body_centre(lbr, package):
    """Centre (mm) the 3D model should sit on: the package body outline (tDocu, layer 51)
    when the footprint has one, else the pad extents. Pads alone mislead when pins are
    uneven, e.g. TI RPJ0009A has pins only along one end."""
    for p in ET.parse(lbr).getroot().iter("package"):
        if p.get("name") != package:
            continue
        xs, ys = [], []
        for w in p.iter("wire"):
            if w.get("layer") == "51":
                xs += [float(w.get("x1")), float(w.get("x2"))]
                ys += [float(w.get("y1")), float(w.get("y2"))]
        if xs:
            return (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2, "body outline"
        for sm in p.iter("smd"):
            x, y = float(sm.get("x")), float(sm.get("y"))
            dx, dy = float(sm.get("dx")), float(sm.get("dy"))
            if (sm.get("rot") or "").endswith(("90", "270")):
                dx, dy = dy, dx
            xs += [x - dx / 2, x + dx / 2]
            ys += [y - dy / 2, y + dy / 2]
        if xs:
            return (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2, "pad extents"
    return None


def start_attach_3d(summary, auto_finish=False):
    """Open the 3D package editor for the imported footprint, then place the STEP.

    Returns None when started, or a reason string when 3D is skipped."""
    global _attach
    if summary["has_3d_link"]:
        return "ALREADY_LINKED"
    if len(summary["step_files"]) != 1:
        return "expected one STEP file in the download, found %d" % len(summary["step_files"])
    if len(summary["packages_in_file"]) != 1:
        return "expected one package in the .lbr, found %d" % len(summary["packages_in_file"])
    _attach = {
        "lbr": summary["lbr"].replace("\\", "/"),
        "step": summary["step_files"][0],
        "package": summary["packages_in_file"][0],
        "library": summary["library"],
        "auto_finish": auto_finish,
        "tries": 0,
        "warn": summary.get("warn", ""),
    }
    cmd = 'Electron.Create3DPackage "%s"' % _attach["lbr"]
    log("text command: %s" % cmd)
    _app.executeTextCommand(cmd)
    _later("place", 1.0)
    return None


def place_step():
    import adsk.fusion
    a = _attach
    ws = _ui.activeWorkspace.id if _ui.activeWorkspace else ""
    if ws != "Package3DEnvironment" or _app.activeDocument.name != a["package"]:
        a["tries"] += 1
        if a["tries"] > 30:
            raise RuntimeError("3D package editor for %s did not open." % a["package"])
        _later("place", 0.5)
        return
    root = adsk.fusion.Design.cast(_app.activeProduct).rootComponent
    if root.allOccurrences.count or root.bRepBodies.count:
        raise RuntimeError("3D package %s already has geometry; not adding the STEP." % a["package"])
    im = _app.importManager
    im.importToTarget2(im.createSTEPImportOptions(a["step"]), root)

    pads = [s for s in root.sketches if s.name == "Pad"]
    pb = pads[0].boundingBox if pads else None
    mb = root.occurrences.item(0).boundingBox if root.occurrences.count == 1 else None
    if pb is None or mb is None:
        raise RuntimeError("Could not find the pad sketch or the imported model.")
    ref = body_centre(a["lbr"], a["package"])
    if ref:
        cx, cy, ref_name = ref
    else:
        cx = (pb.minPoint.x + pb.maxPoint.x) / 2 * 10
        cy = (pb.minPoint.y + pb.maxPoint.y) / 2 * 10
        ref_name = "pad sketch"
    dx = (mb.minPoint.x + mb.maxPoint.x) / 2 * 10 - cx
    dy = (mb.minPoint.y + mb.maxPoint.y) / 2 * 10 - cy
    zmin = mb.minPoint.z * 10
    size = "%.2f x %.2f x %.2f mm" % ((mb.maxPoint.x - mb.minPoint.x) * 10,
                                     (mb.maxPoint.y - mb.minPoint.y) * 10,
                                     (mb.maxPoint.z - mb.minPoint.z) * 10)
    aligned = abs(dx) <= 0.05 and abs(dy) <= 0.05 and -0.1 <= zmin <= 0.1
    log("3D placed: offset x %.3f y %.3f mm from %s, bottom z %.3f mm, size %s, aligned %s"
        % (dx, dy, ref_name, zmin, size, aligned))
    _app.activeViewport.fit()

    if not aligned:
        tell(a["warn"] +
            "The STEP model is NOT centred on the footprint:\n"
            "offset x %.3f mm, y %.3f mm, bottom at z %.3f mm.\n\n"
            "Move it into place by hand, check pin 1, then click Finish and Save." % (dx, dy, zmin))
        return
    if a["auto_finish"]:
        _ui.commandDefinitions.itemById("Package3DStop").execute()
        return
    tell(a["warn"] +
        "3D model placed on the footprint (offset %.3f / %.3f mm, body %s).\n\n"
        "Check pin 1 lines up, then click Finish and choose Save.\n"
        "Back in the library, review the part and save the library." % (dx, dy, size))


class StepEventHandler(adsk.core.CustomEventHandler):
    def notify(self, args):
        try:
            if args.additionalInfo == "place":
                place_step()
            elif args.additionalInfo == "import":
                run_button_import()
            elif args.additionalInfo == "verify":
                verify_stage()
        except Exception as e:
            log("3D step failed:\n%s" % traceback.format_exc())
            tell("Step failed (anything imported is unsaved; review or close without saving):\n\n%s" % e)


# ---------------------------------------------------------------- dev jobs

def run_job(path):
    name = os.path.basename(path)
    result_path = path.rsplit(".", 1)[0] + ".result.json"
    res = {"job": name, "ok": False}
    try:
        with open(path, encoding="utf-8") as f:
            job = json.load(f)
        kind = job.get("type")
        log("job %s: %s" % (name, kind))
        if kind == "ping":
            doc = _app.activeDocument
            res["active_doc"] = [doc.name, doc.objectType] if doc else None
            res["documents"] = [[d.name, d.objectType] for d in _app.documents]
            res["workspace"] = _ui.activeWorkspace.id if _ui.activeWorkspace else None
            res["workspaces"] = {
                ws.id: [p.id for p in ws.toolbarPanels] for ws in _ui.workspaces
                if _safe_panels(ws)
            }
        elif kind == "textcmd":
            res["result"] = _app.executeTextCommand(job["cmd"])
        elif kind == "python":
            scope = {"adsk": adsk, "app": _app, "ui": _ui, "log": log, "result": None}
            exec(job["code"], scope)
            res["result"] = scope.get("result")
        elif kind == "import":
            s = begin_import(job.get("sources") or job.get("source"), job.get("pn"),
                             job.get("kind", "Component"),
                             allow_real=bool(job.get("allow_real", False)),
                             allow_new_packages=bool(job.get("allow_new_packages", False)),
                             interactive=False, attach3d=bool(job.get("attach3d")),
                             auto_finish=bool(job.get("auto_finish")))
            res["result"] = {k: v for k, v in s.items() if k != "snapshot"}
            res["note"] = "checks run after the copy settles; see last_import.json"
        else:
            raise ValueError("unknown job type %r" % kind)
        res["ok"] = True
    except Exception:
        res["error"] = traceback.format_exc()
        log("job %s failed:\n%s" % (name, res["error"]))
    with open(result_path, "w", encoding="utf-8") as f:
        json.dump(res, f, indent=1, default=str)
    done = os.path.join(JOBS_DIR, "done")
    os.makedirs(done, exist_ok=True)
    try:
        os.replace(path, os.path.join(done, name))
    except Exception:
        pass


def _safe_panels(ws):
    try:
        return ws.toolbarPanels.count >= 0
    except Exception:
        return False


def watch_jobs():
    while not _stop_flag.is_set():
        try:
            if os.path.exists(os.path.join(JOBS_DIR, "ENABLED")):
                for fn in sorted(os.listdir(JOBS_DIR)):
                    if fn.endswith(".json") and not fn.endswith(".result.json"):
                        src = os.path.join(JOBS_DIR, fn)
                        claimed = src[:-5] + ".running"
                        os.replace(src, claimed)
                        _app.fireCustomEvent(JOB_EVENT_ID, claimed)
        except Exception:
            log("watcher error:\n%s" % traceback.format_exc())
        _stop_flag.wait(0.5)


class JobEventHandler(adsk.core.CustomEventHandler):
    def notify(self, args):
        run_job(args.additionalInfo)


# ---------------------------------------------------------------- button

# The library editor keeps restarting its Select command, which pre-empts (closes)
# any command dialog after about a second. So the button auto-executes and asks
# with plain modal boxes, which cannot be pre-empted.

class ImportCreatedHandler(adsk.core.CommandCreatedEventHandler):
    def notify(self, args):
        try:
            cmd = args.command
            cmd.isAutoExecute = True
            h = ImportExecuteHandler()
            cmd.execute.add(h)
            _handlers.append(h)
        except Exception:
            log("button: create failed:\n%s" % traceback.format_exc())


def _pick_files(kind):
    dlg = _ui.createFileDialog()
    dlg.title = "%s: library download (+ STEP download if separate)" % kind
    dlg.filter = "Part downloads (*.zip;*.lbr;*.stp;*.step)"
    dlg.initialDirectory = DOWNLOADS
    dlg.isMultiSelectEnabled = True
    if dlg.showOpen() != adsk.core.DialogResults.DialogOK:
        return None
    return list(dlg.filenames)


def _ask_kind(current):
    names = list(PART_TYPES)
    text, cancelled = _ui.inputBox(
        "Part type: " + " / ".join(names), "Part type", current)
    if cancelled:
        return None
    for k in names:
        if k.lower().startswith(text.strip().lower()[:3]) and text.strip():
            return k
    _ui.messageBox("Unknown part type %r." % text)
    return None


class ImportExecuteHandler(adsk.core.CommandEventHandler):
    def notify(self, args):
        try:
            doc = active_library_doc()
            if doc is None:
                _ui.messageBox("Open the target library in the library editor first.")
                return
            pn, cancelled = _ui.inputBox("DigiKey part number:", "Import into %s" % doc.name, "")
            pn = pn.strip()
            if cancelled or not pn:
                return
            kind = guess_part_type(doc.name)
            sources = None
            while True:
                if PART_TYPES[kind][1]:
                    if sources is None:
                        found = find_downloads(pn)
                        sources = ([found["lbr"]] + ([found["step"]] if found["step"] else [])
                                   if found["lbr"] else [])
                        files = found["note"].replace("<br>", "\n")
                    else:
                        files = "\n".join(os.path.basename(x) for x in sources)
                    if not sources:
                        files += "\n\nNothing found: choose No to pick the files."
                else:
                    files = "Resistor: part number only, uses your templates."
                q = ("Import %s as %s into %s?\n\n%s\n\n"
                     "Yes = import    No = change type / choose files    Cancel = stop"
                     % (pn, kind, doc.name, files))
                r = _ui.messageBox(q, "Import DigiKey part",
                                   adsk.core.MessageBoxButtonTypes.YesNoCancelButtonType,
                                   adsk.core.MessageBoxIconTypes.QuestionIconType)
                if r == adsk.core.DialogResults.DialogCancel:
                    return
                if r == adsk.core.DialogResults.DialogYes:
                    if PART_TYPES[kind][1] and not sources:
                        continue
                    break
                new_kind = _ask_kind(kind)
                if new_kind is None:
                    return
                kind = new_kind
                if PART_TYPES[kind][1]:
                    picked = _pick_files(kind)
                    if picked:
                        sources = picked
            log("button import: kind %s pn %r sources %s" % (kind, pn, sources))
            _pending_import.clear()
            _pending_import.update(kind=kind, pn=pn, sources=sources)
            _later("import", 0.3)
        except Exception as e:
            log("button failed:\n%s" % traceback.format_exc())
            _ui.messageBox("Import failed. Nothing was imported.\n\n%s" % e)


_pending_import = {}


def run_button_import():
    p = dict(_pending_import)
    _pending_import.clear()
    if not p:
        return
    try:
        begin_import(p["sources"], p["pn"], p["kind"], allow_real=True, interactive=True)
    except Exception as e:
        log("button import failed:\n%s" % traceback.format_exc())
        _ui.messageBox("Import failed. Nothing was imported.\n\n%s" % e)


def add_button():
    cmd_def = _ui.commandDefinitions.itemById(CMD_ID)
    if cmd_def is None:
        cmd_def = _ui.commandDefinitions.addButtonDefinition(
            CMD_ID, "Import DigiKey part",
            "Import a DigiKey / Ultra Librarian part into the open library.")
    h = ImportCreatedHandler()
    cmd_def.commandCreated.add(h)
    _handlers.append(h)

    targets = []
    for ws in _ui.workspaces:
        key = (ws.id + " " + ws.name).lower()
        if any(k in key for k in ("lbr", "library", "electron")):
            try:
                if ws.toolbarPanels.count:
                    targets.append(ws.toolbarPanels.item(0))
            except Exception:
                pass
    fallback = _ui.allToolbarPanels.itemById("SolidScriptsAddinsPanel")
    if fallback:
        targets.append(fallback)
    for panel in targets:
        if panel.controls.itemById(CMD_ID) is None:
            _controls.append(panel.controls.addCommand(cmd_def))
            log("button added to panel %s" % panel.id)


# ---------------------------------------------------------------- lifecycle

def run(context):
    global _app, _ui, _job_event, _watcher, _step_event
    try:
        _app = adsk.core.Application.get()
        _ui = _app.userInterface
        log("---- start (repo %s)" % REPO_DIR)
        os.makedirs(JOBS_DIR, exist_ok=True)
        add_button()
        _job_event = _app.registerCustomEvent(JOB_EVENT_ID)
        h = JobEventHandler()
        _job_event.add(h)
        _handlers.append(h)
        _step_event = _app.registerCustomEvent(STEP_EVENT_ID)
        h2 = StepEventHandler()
        _step_event.add(h2)
        _handlers.append(h2)
        _stop_flag.clear()
        _watcher = threading.Thread(target=watch_jobs, daemon=True)
        _watcher.start()
    except Exception:
        log("start failed:\n%s" % traceback.format_exc())


def stop(context):
    try:
        _stop_flag.set()
        for c in _controls:
            try:
                c.deleteMe()
            except Exception:
                pass
        _controls.clear()
        for cid in (CMD_ID,):
            d = _ui.commandDefinitions.itemById(cid)
            if d:
                d.deleteMe()
        if _job_event:
            _app.unregisterCustomEvent(JOB_EVENT_ID)
        if _step_event:
            _app.unregisterCustomEvent(STEP_EVENT_ID)
        _handlers.clear()
        log("---- stop")
    except Exception:
        log("stop failed:\n%s" % traceback.format_exc())
