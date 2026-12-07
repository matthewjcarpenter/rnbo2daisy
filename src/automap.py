#!/usr/bin/env python3
import argparse
import json
import sys
from pathlib import Path

from gen import (FREE_PINS, MAX_ADC, MIDI_RX, MIDI_TX, TUNING, check_export, classify,
                 param_meta, utf8_console, write_text)

MAX_KNOBS = MAX_ADC
KNOB_PINS = [f"A{i}" for i in range(MAX_KNOBS)]
BUTTON_PINS = [f"D{d}" for d in sorted(FREE_PINS, key=lambda d: d not in range(10, 15))]


def controls(m):
    found = {}
    if not isinstance(m, dict):
        return found
    for k in m.get("knobs") or []:
        if isinstance(k, str):
            found[k] = {"param": k}
        elif isinstance(k, dict) and isinstance(k.get("param"), str):
            found[k["param"]] = k
    for mux in m.get("mux") or []:
        chans = mux.get("channels") if isinstance(mux, dict) else None
        for c, v in (chans.items() if isinstance(chans, dict) else []):
            name = v if isinstance(v, str) else (v or {}).get("param") if isinstance(v, dict) else None
            if isinstance(name, str):
                found[name] = {"mux": mux.get("adc_pin"), "channel": c}
    btns = m.get("buttons") if isinstance(m.get("buttons"), dict) else {}
    for b in btns.get("gpio") or []:
        if isinstance(b, dict) and isinstance(b.get("param"), str):
            found[b["param"]] = b
    sr = btns.get("shiftreg") if isinstance(btns.get("shiftreg"), dict) else {}
    ins = sr.get("inputs") if isinstance(sr.get("inputs"), dict) else {}
    for bit, v in ins.items():
        name = v if isinstance(v, str) else v.get("param") if isinstance(v, dict) else None
        if isinstance(name, str):
            found[name] = {"shiftreg_bit": bit, **(v if isinstance(v, dict) else {})}
    return found


def lost_edits(old, new):
    before, after = controls(old), controls(new)
    lines = []
    for name, c in before.items():
        n = after.get(name)
        if n is None:
            lines.append(f"{name} is no longer mapped (was {json.dumps(c)})")
            continue
        changed = {k: v for k, v in c.items() if k != "param" and n.get(k) != v}
        if changed:
            lines.append(f"{name}: " + ", ".join(
                f"{k} {json.dumps(v)} -> {json.dumps(n.get(k))}" for k, v in changed.items()))
    return lines


def main():
    utf8_console()
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("daisy_dir")
    ap.add_argument("--knobs", type=int, default=MAX_KNOBS,
                    help=f"most knobs to map (default and maximum {MAX_KNOBS})")
    ap.add_argument("--order", default="",
                    help="comma list of parameters to put on the first knobs")
    ap.add_argument("--button-pins", default=",".join(BUTTON_PINS),
                    help="comma list of pins buttons may use, in order")
    ap.add_argument("--debug", action="store_true",
                    help="turn on serial logging in the generated firmware")
    ap.add_argument("--force", action="store_true",
                    help="overwrite an existing mapping.json")
    a = ap.parse_args()

    daisy = Path(a.daisy_dir)
    dj = daisy / "export" / "description.json"
    if not dj.exists():
        sys.exit(f"automap: {dj} not found. Export from Max or run `rnbo2daisy sync`.")
    try:
        desc = json.loads(dj.read_text(encoding="utf-8-sig"))
    except (json.JSONDecodeError, OSError) as e:
        sys.exit(f"automap: cannot read {dj}: {e}")
    check_export(desc, dj)
    params = desc["parameters"]
    midi_in = desc.get("numMidiInputPorts") or 0
    midi_out = desc.get("numMidiOutputPorts") or 0

    out = daisy / "mapping.json"
    if out.exists() and not a.force:
        sys.exit(f"automap: {out} exists. Use --force to overwrite "
                 f"(tuning keys, \"set\" and \"midi\" are kept; the old file is "
                 f"saved as mapping.json.bak).")

    byname = {p["name"]: p for p in params}
    wanted = []
    for n in (x for x in a.order.split(",") if x):
        if n in byname:
            wanted.append(n)
        else:
            print(f"automap: WARN: --order name '{n}' is not in the export, skipped",
                  file=sys.stderr)
    rank = {n: i for i, n in enumerate(wanted)}

    ordered = sorted(params, key=lambda p: (rank.get(p["name"], len(rank)),
                                            p.get("order") or 0, p["index"]))

    btn_pins = [s.strip() for s in a.button_pins.split(",") if s.strip()]
    knobs, buttons, skipped, overflow = [], [], [], []
    taken = set()

    if midi_in or midi_out:
        taken.update({MIDI_TX, MIDI_RX})

    claimed = {}
    for p in params:
        pin = param_meta(p).get("pin")
        if isinstance(pin, str) and pin:
            claimed[p["name"]] = pin
            taken.add(pin)

    def free(pool):
        return next((x for x in pool if x not in taken), None)

    for p in ordered:
        name, kind = p["name"], classify(p)
        if kind == "skip":
            skipped.append(name)
            continue
        pin = claimed.get(name)
        if kind == "knob":
            if len(knobs) >= min(a.knobs, MAX_KNOBS):
                overflow.append(name)
                continue
            pin = pin or free(KNOB_PINS)
            if pin is None:
                overflow.append(name)
                continue
            taken.add(pin)
            k = {"pin": pin, "param": name}
            if param_meta(p).get("invert") is True:
                k["invert"] = True
            knobs.append(k)
        else:
            pin = pin or free(btn_pins)
            if pin is None:
                overflow.append(name)
                continue
            taken.add(pin)
            buttons.append({"pin": pin, "param": name,
                            "active_low": True, "pull": "up"})

    old = {}
    if out.exists():
        try:
            old = json.loads(out.read_text(encoding="utf-8-sig"))
            if not isinstance(old, dict):
                old = {}
        except (json.JSONDecodeError, OSError) as e:
            print(f"automap: WARN: could not read {out} ({e}); tuning values reset",
                  file=sys.stderr)

    mapping = {
        "debug": old.get("debug", a.debug),
        "smoothing": old.get("smoothing", TUNING["smoothing"][0]),
        "deadband": old.get("deadband", TUNING["deadband"][0]),
        "knobs": knobs,
        "mux": [],
        "buttons": {"gpio": buttons, "shiftreg": None},
        "set": old.get("set", {}),
    }
    if "output_gain" in old:
        mapping["output_gain"] = old["output_gain"]
    if midi_in or midi_out:
        midi = old.get("midi")
        if not isinstance(midi, dict):
            midi = {"transport": "uart", "tx_pin": MIDI_TX, "rx_pin": MIDI_RX}
            if midi_in:
                midi["in_channel"] = "all"
            if midi_out:
                midi["out_channel"] = "patch"
        mapping["midi"] = midi
    lost = lost_edits(old, mapping) if old else []
    if out.exists():
        bak = out.with_name(out.name + ".bak")
        write_text(bak, out.read_text(encoding="utf-8-sig"))
    write_text(out, json.dumps(mapping, indent=2) + "\n")

    print(f"automap: wrote {out}")
    if out.with_name(out.name + ".bak").exists() and a.force:
        print(f"automap: the previous file is saved as {out.name}.bak")
    for line in lost:
        print(f"automap: WARN: not carried over: {line}", file=sys.stderr)
    if midi_in or midi_out:
        print(f"  MIDI uart tx={MIDI_TX} rx={MIDI_RX} "
              f"(patch ports in/out: {midi_in}/{midi_out})")
    for k in knobs:
        print(f"  {k['pin']:>3} -> {k['param']} (knob)")
    for b in buttons:
        print(f"  {b['pin']:>3} -> {b['param']} (button, active low, pull up)")
    if skipped:
        print(f"automap: skipped (hidden or not controllable): {', '.join(skipped)}")
    if overflow:
        print(f"automap: unmapped (no pin left): {', '.join(overflow)}")
    if not knobs and not buttons:
        print("automap: nothing was mapped. Run `rnbo2daisy info` to see the export.")
    else:
        print("next: check the pins in mapping.json, then rnbo2daisy gen")


if __name__ == "__main__":
    main()
