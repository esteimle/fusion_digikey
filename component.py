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
    r = requests.post(
        TOKEN_URL,
        auth=(cid, cs),
        data={"grant_type":"client_credentials"},
        timeout=10
    )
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
    print("Actual fetch URL:", url)  # <- Add this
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
    encoded_part = urllib.parse.quote(part, safe="")
    print(encoded_part)
    j, status = fetch_json(f"{V3_PART_URL}/{encoded_part}", headers)
    if status == 404 or not j:
        j, status = fetch_json(f"{V4_PRODUCT_URL}/{encoded_part}/productdetails", headers)
        if status == 404 or not j:
            sys.exit(f"❌ Part not found: {part}")

    if "Product" in j:
        p      = j["Product"]
        params = p.get("Parameters", [])
        desc   = (
            p.get("Description", {}).get("ProductDescription")
            or p.get("Description", {}).get("DetailedDescription")
            or ""
        )
    else:
        p      = j
        params = p.get("Attributes", [])
        desc   = p.get("ShortDescription", "") or ""

    return {
        "manufacturer": p.get("Manufacturer", {}).get("Name", ""),
        "part_number":  (
            p.get("ManufacturerProductNumber")
            or p.get("ManufacturerPartNumber")
            or ""
        ),
        "description":  desc,
        "params":       params,
    }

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

def save_modified_lbr(tree, part_num, out_dir="output"):
    os.makedirs(out_dir, exist_ok=True)
    ts   = datetime.now().strftime("%Y%m%d_%H%M%S")
    fn   = f"{part_num}_{ts}.lbr"
    path = os.path.join(out_dir, fn)
    tree.write(path, encoding="utf-8", xml_declaration=True)
    return path

def main():
    if len(sys.argv) != 3:
        print("Usage: python components.py <TEMPLATE_LBR_FILE> <PART_NUM or URL>")
        sys.exit(1)

    template_file = sys.argv[1]
    part_input    = sys.argv[2]
    part          = extract_part(part_input)

    token = get_oauth_token()
    info  = get_part_info(part, token)

    print(f"Manufacturer : {info['manufacturer']}")
    print(f"Part Number  : {info['part_number']}")
    print(f"Description  : {info['description']}")

    # prepare attributes: just manufacturer and part number
    attrs = {
        "MANUFACTURER":    info['manufacturer'],
        "MFG_PN":      info['part_number'],
    }

    tree, root = load_lbr_template(template_file)
    modify_template(root, info['part_number'], info['description'], attrs)
    #out = save_modified_lbr(tree, info['part_number'])
    template_dir = os.path.dirname(os.path.abspath(template_file))
    out_dir = template_dir if template_dir else "output"
    out = save_modified_lbr(tree, info['part_number'], out_dir)
    print("Saved:", out)

if __name__ == "__main__":
    main()
