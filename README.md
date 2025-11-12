# Digi-Key → Fusion Library Auto-Generator

This Python-based toolset fetches electronic component data (resistors, capacitors, inductors) from Digi-Key using their public API and generates **Fusion-compatible `.lbr` library files** from templates.

---

## Included Scripts

| File | Purpose |
|------|---------|
| `resistor.py` | Lookup Digi-Key resistor parts, auto-name them, and generate `.lbr` files. This relies on you having resistor templates saved from your existing libraries. |
| `capacitor.py` | Same as above, but for capacitors |
| `inductor.py` | Same as above, but for inductors |
| `component.py` | Shared utilities and logic for XML modification, naming, and Digi-Key data normalization |

All scripts work independently and follow the same usage pattern.

---

## How to Use

```bash
python resistor.py <PART_NUMBER or DIGIKEY_URL>
```

Example:

```bash
python resistor.py RC0603FR-0710KL
```

or:

```bash
python resistor.py https://www.digikey.com/en/products/detail/yageo/RC0603FR-0710KL/727497
```

Output:
- Console: part metadata and auto-generated part name
- File: timestamped `.lbr` file written to `output/`

---

## Template System (Important!)

The resistor scripts **require pre-made Fusion library templates** for each component size.
This is essentially just whatever your single standard 0402 resistor is in an exported .lbr file.
You can just copy your existing library, cut out what you don't need and export it right from Fusion.  
Templates must be saved in a folder called `templates/` and named like:

```
TEMPLATE_<PACKAGE>_<TYPE>.lbr
```

Examples:
- `TEMPLATE_0402_RESISTOR.lbr`
- `TEMPLATE_0603_CAPACITOR.lbr`
- `TEMPLATE_0805_INDUCTOR.lbr`

### How it works:
When you look up a part, the script:
1. Extracts the **package size** (e.g., `0402`)
2. Loads the corresponding template file
3. Replaces fields like:
   - `>RVALUE` (for resistors)
   - `>CVALUE` (for capacitors)
   - Attributes like `MANUFACTURER`, `MFG_PN`, and part description
4. Saves a modified `.lbr` file using a generated name like:  
   `0603_10K_1P_0W125_20251112_135401.lbr`

** You must create or export your own templates!**  
Resistors.py references your own Fusion libraries — it does not generate symbol or footprint graphics from scratch.  
If no template exists for the part's package size, the script will exit with an error.

---

## Digi-Key API Setup

You’ll need a Digi-Key developer account and OAuth credentials.

### 1. Set environment variables:

```bash
export DIGIKEY_CLIENT_ID="your-client-id"
export DIGIKEY_CLIENT_SECRET="your-client-secret"
```

Optionally, use a `.env` file with [python-dotenv](https://pypi.org/project/python-dotenv/).

---

## Installation

```bash
pip install -r requirements.txt
```

You only need:
```
requests
```

---

## Output

- Output `.lbr` files are saved to the `output/` folder.
- Files are named with the pattern:  
  `<AUTO_NAME>_<TIMESTAMP>.lbr`  
  Example: `0603_10K_1P_0W125_20251112_135401.lbr`

---

##  License

MIT License — use, modify, and distribute freely.

---

## Author

Built by Eric Steimle to speed up part library creation for Fusion PCB design.
