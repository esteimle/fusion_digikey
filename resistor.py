#!/usr/bin/env python3
import os
import sys
import requests
import urllib.parse
import re
import xml.etree.ElementTree as ET
from datetime import datetime

API_BASE        = "https://api.digikey.com"
TOKEN_URL       = f"{API_BASE}/v1/oauth2/token"
V3_PART_URL     = f"{API_BASE}/services/v3/productsearch/Products"
V4_PRODUCT_URL  = f"{API_BASE}/products/v4/search"


def get_oauth_token():
    cid = os.getenv("DIGIKEY_CLIENT_ID")
    cs  = os.getenv("DIGIKEY_CLIENT_SECRET")
    if not cid or not cs:
        sys.exit("❌ Please set DIGIKEY_CLIENT_ID and DIGIKEY_CLIENT_SECRET")
    resp = requests.post(
        TOKEN_URL,
        auth=(cid, cs),
        data={"grant_type": "client_credentials"},
        timeout=30
    )
    resp.raise_for_status()
    return resp.json()["access_token"]


def extract_part(arg):
    if arg.startswith("http"):
        p = urllib.parse.urlparse(arg)
        seg = [s for s in p.path.split("/") if s]
        if "detail" in seg:
            idx = seg.index("detail")
            if len(seg) > idx + 2:
                return seg[idx+2]
        if len(seg) >= 2:
            return seg[-2]
        return seg[-1]
    return arg


def fetch_json(url, headers):
    r = requests.get(url, headers=headers, timeout=30)
    if r.status_code == 404:
        return None, 404
    r.raise_for_status()
    return r.json(), r.status_code


def get_part_info(part, token):
    headers = {
        "Authorization":           f"Bearer {token}",
        "X-DIGIKEY-Client-Id":     os.getenv("DIGIKEY_CLIENT_ID"),
        "X-DIGIKEY-Customer-Id":   "0",
        "X-DIGIKEY-Locale-Site":     "US",
        "X-DIGIKEY-Locale-Language": "en",
        "X-DIGIKEY-Locale-Currency": "USD",
        "X-DIGIKEY-Locale-ShipToCountry": "US",
        "Accept": "application/json",
    }

    # 1) Try V3 (manufacturer part #)
    j, status = fetch_json(f"{V3_PART_URL}/{part}", headers)
    if status == 404 or not j:
        # 2) Fallback to V4 (Digi-Key part #)
        j, status = fetch_json(f"{V4_PRODUCT_URL}/{part}/productdetails", headers)
        if status == 404 or not j:
            sys.exit(f"❌ Part not found in v3 or v4: {part}")

    # 3) Normalize payload structure
    if "Product" in j:
        p = j["Product"]
        manufacturer = p.get("Manufacturer", {}).get("Name")
        mfr_pn = p.get("ManufacturerProductNumber")
        description = p.get("Description", {}).get("ProductDescription") or p.get("Description", {}).get("DetailedDescription")
        params = p.get("Parameters", [])
        name_key = "ParameterText"
        value_key = "ValueText"
    else:
        p = j
        manufacturer = p.get("Manufacturer", {}).get("Name")
        mfr_pn = p.get("ManufacturerPartNumber")
        description = p.get("ShortDescription")
        params = p.get("Attributes", [])
        name_key = "AttributeName"
        value_key = "AttributeValue"

    # 4) Extract resistance/value
    value = None
    for entry in params:
        key = entry.get(name_key, "").lower()
        if "resistan" in key or key == "value":
            value = entry.get(value_key)
            break

    info = {
        "manufacturer": manufacturer,
        "part_number":  mfr_pn,
        "description":  description,
        "value":        value,
    }
    return info, j


def build_rvalue(json_payload):
    """
    Extracts a resistor value code like '100K', '100R', '10R5' from the JSON.
    """
    # Get the parameters list
    if "Product" in json_payload:
        params = json_payload["Product"].get("Parameters", [])
    else:
        params = [
            {"ParameterText": a["AttributeName"], "ValueText": a["AttributeValue"]}
            for a in json_payload.get("Attributes", [])
        ]
    # Find the resistance text
    val_txt = ""
    for p in params:
        if "resistan" in p.get("ParameterText", "").lower() or p.get("ParameterText", "").lower() == "value":
            val_txt = p.get("ValueText", "")
            break
    if not val_txt:
        return ""
    parts = val_txt.split()
    num = parts[0]
    unit = parts[1].lower() if len(parts) > 1 else ""
    # Determine prefix
    if unit.startswith("k"):
        prefix = "K"
    elif unit.startswith("m"):
        prefix = "M"
    else:
        prefix = "R"
    # Build code
    if "." in num:
        a, b = num.split('.')
        return f"{a}{prefix}{b}"
    return f"{num}{prefix}"


def build_resistor_name(json_payload):
    """
    Given the JSON response, return PACKAGE_VALUE_TOL_WATT.
    """
    # Normalize parameters list
    if "Product" in json_payload:
        params = json_payload["Product"].get("Parameters", [])
    else:
        params = [
            {"ParameterText": a["AttributeName"], "ValueText": a["AttributeValue"]}
            for a in json_payload.get("Attributes", [])
        ]
    def find_param(substr):
        for p in params:
            if substr.lower() in p.get("ParameterText", "").lower():
                return p.get("ValueText")
        return ""
    pkg_txt = find_param("Package")
    val_txt = find_param("Resistan")
    tol_txt = find_param("Tolerance")
    pow_txt = find_param("Power")
    # Package code
    package = pkg_txt.split()[0] if pkg_txt else ""
    # Value code
    parts = val_txt.split()
    num, unit = parts[0], parts[1].lower() if len(parts) > 1 else ""
    prefix = "K" if unit.startswith("k") else "M" if unit.startswith("m") else "R"
    if "." in num:
        a, b = num.split('.')
        value_code = f"{a}{prefix}{b}"
    else:
        value_code = f"{num}{prefix}"
    # Tolerance code
    tol = tol_txt.strip().lstrip("±").rstrip("%")
    tol_code = tol.replace('.', 'P') + 'P' if tol else ""
    # Wattage code
    watt_code = ""
    m = re.search(r"(\d+)/(\d+)W", pow_txt)
    if m:
        a, b = m.groups()
        watt_code = f"{a}W{b}"
    else:
        m2 = re.search(r"([\d.]+)W", pow_txt)
        if m2:
            v = m2.group(1)
            if '.' in v:
                a, b = v.split('.')
                watt_code = f"{a}W{b}"
            else:
                watt_code = f"{v}W"
    return f"{package}_{value_code}_{tol_code}_{watt_code}"

def load_lbr_template(path):
    """Load and parse the .lbr template file."""
    tree = ET.parse(path)
    return tree, tree.getroot()

def modify_template(root, autoname, description, attributes):
    # 1) Rename the deviceset
    for ds in root.findall(".//deviceset"):
        ds.set("name", autoname)

        # 2) Update its <description>
        desc = ds.find("description")
        if desc is not None:
            desc.text = description

        # 3) New format: att_value under deviceset-level att_values (e.g. MANUFACTURER)
        for av in ds.findall("att_values/att_value"):
            if av.get("name") in attributes:
                av.set("value", attributes[av.get("name")])

        # 4) New format: att_value inside device-level att_values and att_sets
        for av in ds.findall("./devices/device/att_values/att_value"):
            if av.get("name") in attributes:
                av.set("value", attributes[av.get("name")])
        for av in ds.findall("./devices/device/att_sets/att_set/att_value"):
            if av.get("name") in attributes:
                av.set("value", attributes[av.get("name")])

        # 5) Old format: technologies/technology/attribute (backward compat)
        for attr in ds.findall("./devices/device/technologies/technology/attribute"):
            if attr.get("name") in attributes:
                attr.set("value", attributes[attr.get("name")])
    # may not need this since we start with an existing template
    # # Rename only the symbol value layer text '>Value' on layer 96 to '>CVALUE'
    # for text in root.findall(".//text"):
    #     if (
    #         text.text == ">Value"
    #         and text.get("layer") == "96"
    #     ):
    #         text.text = ">RVALUE"



def save_modified_lbr(tree, autoname, output_dir="output/"):
    """Save the modified tree with a timestamp-based filename."""
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_path = f"{output_dir}{autoname}_{timestamp}.lbr"
    tree.write(output_path, encoding="utf-8", xml_declaration=True)
    return output_path


def main():
    if len(sys.argv) != 2:
        print("Usage: python digikey_part_lookup.py <PART_NUM or URL>")
        sys.exit(1)
    part = extract_part(sys.argv[1])
    token = get_oauth_token()
    info, raw_json = get_part_info(part, token)
    print(f"Manufacturer : {info['manufacturer']}")
    print(f"Part Number  : {info['part_number']}")
    print(f"Description  : {info['description']}")
    print(f"Value        : {info['value']}")
    # Print the new RVALUE
    rvalue = build_rvalue(raw_json)
    print(f"RVALUE       : {rvalue}")
    # Print the full auto-generated name
    auto_name = build_resistor_name(raw_json)
    print(f"Auto Name    : {auto_name}")

    # -------- dynamically pick template by package size ----------
    pkg = auto_name.split("_", 1)[0]
    template_file = f"templates/TEMPLATE_{pkg}_RESISTOR.lbr"

    if not os.path.exists(template_file):
        sys.exit(f"❌ Template not found for package '{pkg}': {template_file}")
    tree, root = load_lbr_template(template_file)

    attributes = {
        "RVALUE": rvalue,
        "MANUFACTURER": info['manufacturer'],
        "MFG_PN": info['part_number']  # Or modify if needed
    }

    modify_template(root, auto_name, info['description'], attributes)
    out_path = save_modified_lbr(tree, auto_name)
    print("Saved:", out_path)

if __name__ == "__main__":
    main()
