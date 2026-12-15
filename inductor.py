#!/usr/bin/env python3
import os
import sys
import requests
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime

API_BASE       = "https://api.digikey.com"
TOKEN_URL      = f"{API_BASE}/v1/oauth2/token"
V3_PART_URL    = f"{API_BASE}/services/v3/productsearch/Products"
V4_PRODUCT_URL = f"{API_BASE}/products/v4/search"

def get_oauth_token():
    cid = os.getenv("DIGIKEY_CLIENT_ID")
    cs  = os.getenv("DIGIKEY_CLIENT_SECRET")
    if not cid or not cs:
        sys.exit("❌ Please set DIGIKEY_CLIENT_ID and DIGIKEY_CLIENT_SECRET")
    r = requests.post(TOKEN_URL, auth=(cid, cs),
                      data={"grant_type":"client_credentials"}, timeout=10)
    r.raise_for_status()
    return r.json().get("access_token")

def extract_part(arg):
    if arg.startswith("http"):
        p = urllib.parse.urlparse(arg)
        seg = [s for s in p.path.split("/") if s]
        if "detail" in seg:
            i = seg.index("detail")
            if len(seg) > i+2:
                return seg[i+2]
        return seg[-1]
    return arg

def fetch_json(url, headers):
    r = requests.get(url, headers=headers, timeout=10)
    if r.status_code == 404:
        return None, 404
    r.raise_for_status()
    return r.json(), r.status_code

def get_part_info(part, token):
    headers = {
        "Authorization":       f"Bearer {token}",
        "X-DIGIKEY-Client-Id": os.getenv("DIGIKEY_CLIENT_ID"),
        "Accept":              "application/json",
    }
    j, status = fetch_json(f"{V3_PART_URL}/{part}", headers)
    if status == 404 or not j:
        j, status = fetch_json(f"{V4_PRODUCT_URL}/{part}/productdetails", headers)
        if status == 404 or not j:
            sys.exit(f"❌ Part not found: {part}")

    if "Product" in j:
        p      = j["Product"]
        params = p.get("Parameters", [])
        desc   = (p.get("Description", {}).get("ProductDescription")
                  or p.get("Description", {}).get("DetailedDescription") or "")
    else:
        p      = j
        params = p.get("Attributes", [])
        desc   = p.get("ShortDescription", "") or ""

    return {
        "manufacturer": p.get("Manufacturer", {}).get("Name", ""),
        "part_number":  (p.get("ManufacturerProductNumber")
                         or p.get("ManufacturerPartNumber") or ""),
        "description":  desc,
        "params":       params,
    }

def build_lvalue(params):
    # Extract the inductance value
    for e in params:
        name = (e.get("ParameterText","") or e.get("AttributeName","")).lower()
        if "inductance" in name:
            val = e.get("ValueText") or e.get("AttributeValue") or ""
            break
    else:
        return ""
    # Normalize e.g. "10 µH" -> "10_UH"
    parts = val.replace("µ","u").upper().split()
    if len(parts) < 2:
        return parts[0].replace(".", "_") + "H"
    num, unit = parts[0], parts[1]
    return num.replace(".", "_") + unit

def load_lbr_template(path):
    tree = ET.parse(path)
    return tree, tree.getroot()

def modify_template(root, part_num, description, attrs):
    for ds in root.findall(".//deviceset"):
        # sanitize name
        ds.set("name", part_num.replace(" ", "_"))

        # update or insert description
        d = ds.find("description")
        if d is not None:
            d.text = description
        else:
            d = ET.SubElement(ds, "description")
            d.text = description

        # update/create attributes
        for device in ds.findall("./devices/device"):
            tech = device.find("./technologies/technology")
            if tech is None:
                techs = device.find("technologies") or ET.SubElement(device, "technologies")
                tech  = ET.SubElement(techs, "technology", {"name": ""})
            for key, val in attrs.items():
                existing = tech.find(f"attribute[@name='{key}']")
                if existing is not None:
                    existing.set("value", val)
                else:
                    ET.SubElement(tech, "attribute", {
                        "name":     key,
                        "value":    val,
                        "constant": "no"
                    })
    # Rename only the symbol value layer text '>Value' on layer 96 to '>CVALUE'
    for text in root.findall(".//text"):
        if (
            (text.text or "").strip().upper() == ">VALUE"
            and text.get("layer") == "96"
        ):
            text.text = ">LVALUE"


def save_modified_lbr(tree, part_num, out_dir="output"):
    os.makedirs(out_dir, exist_ok=True)
    ts   = datetime.now().strftime("%Y%m%d_%H%M%S")
    fn   = f"{part_num}_{ts}.lbr"
    path = os.path.join(out_dir, fn)
    tree.write(path, encoding="utf-8", xml_declaration=True)
    return path

def main():
    if len(sys.argv) != 3:
        print("Usage: python inductor.py <TEMPLATE_LBR_FILE> <PART_NUM or URL>")
        sys.exit(1)

    template_file = sys.argv[1]
    part_input    = sys.argv[2]
    part          = extract_part(part_input)

    token    = get_oauth_token()
    info     = get_part_info(part, token)
    params   = info["params"]

    print(f"Manufacturer : {info['manufacturer']}")
    print(f"Part Number  : {info['part_number']}")
    print(f"Description  : {info['description']}")

    lvalue = build_lvalue(params)
    print(f"LVALUE       : {lvalue}")

    attrs = {
        "LVALUE":       lvalue,
        "MANUFACTURER":     info['manufacturer'],
        "MFG_PN": info['part_number'],
    }

    tree, root = load_lbr_template(template_file)
    modify_template(root, info['part_number'], info['description'], attrs)
    out = save_modified_lbr(tree, info['part_number'])
    print("Saved:", out)

if __name__ == "__main__":
    main()
