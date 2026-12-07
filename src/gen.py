#!/usr/bin/env python3
"""Generate RNBO.cpp for a Daisy Seed from export/description.json + mapping.json.

usage: gen.py <daisy_dir> [--force]          write <daisy_dir>/RNBO.cpp
       gen.py <daisy_dir> --export-info      describe the export and warn on problems

Every mapping error is collected and reported at once, before the compiler runs:
a mapping that generates is a mapping that works. Buttons are debounced in the
generated code, so no RC network or Schmitt trigger is needed.

MIDI comes from the export, not from mapping.json: a patch with no MIDI port
gets no MIDI code, and a patch with one gets a UART interface on D13/D14 unless
a "midi" block says otherwise.

automap.py imports classify() and param_meta() from here, so parameter
classification lives in one place. Plan never classifies: mapping.json is the
only authority at generate time.
"""
import json
import math
import re
import sys
from pathlib import Path
from typing import Dict, List, NamedTuple

from emit import (HEADER, MODES, PULLS, Button, Knob, Midi, Mux, ShiftReg, Single,
                  SrInput, Uart, generate, sha)

A_TO_D = (15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 28)
ADC_PINS = set(A_TO_D)
MAX_ADC = len(A_TO_D)
RESERVED = {29: "USB D-", 30: "USB D+"}
FREE_PINS = [d for d in range(31) if d not in ADC_PINS and d not in RESERVED]
MIDI_TX, MIDI_RX = "D13", "D14"
MAX_SR_BITS = 32
MAX_MUX_CH = 8
MAX_SEL = 3

# libDaisy uart.cpp pairs with TX, RX and DMA; any other pair hangs InitPins() at boot.
UARTS = [
    ("USART_1", {13}, {14}),
    ("USART_2", {28}, {16}),
    ("USART_3", {2}, {1}),
    ("UART_4", {12, 2, 25}, {11, 1, 24}),
    ("UART_5", {6, 13}, {0, 5, 10}),
]
MIDI_KEYS = {"enable", "transport", "rx_pin", "tx_pin", "in_port", "out_port",
             "in_channel", "out_channel", "thru", "clock", "sysex"}
MIDI_TRANSPORTS = {"uart", "usb"}

TUNING = {
    "smoothing": (0.05, 0.001, 1.0),
    "deadband": (0.002, 0.0, 0.5),
    "output_gain": (1.0, 0.01, 4.0),
}
TOP_KEYS = set(TUNING) | {"debug", "knobs", "mux", "buttons", "set", "midi"}

errors, warnings = [], []


class MuxSpec(NamedTuple):
    where: str
    pin: int
    sels: List[int]
    chans: Dict[str, object]
    width: int


def reset():
    del errors[:]
    del warnings[:]


def err(msg):
    errors.append(msg)


def warn(msg):
    warnings.append(msg)


def die(msg):
    print(f"gen: ERROR: {msg}", file=sys.stderr)
    sys.exit(1)


def ver(s):
    parts = [int(x) for x in re.findall(r"[0-9]+", s)[:3]]
    return tuple(parts + [0] * (3 - len(parts))) if parts else None


def num(v, where, default, lo, hi):
    if v is None:
        return default
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        err(f"{where} must be a number (got {v!r})")
        return default
    try:
        v = float(v)
    except OverflowError:
        v = math.inf
    if not math.isfinite(v):
        err(f"{where} must be a finite number")
        return default
    if not lo <= v <= hi:
        err(f"{where} must be between {lo:g} and {hi:g} (got {v:g})")
        return default
    return v


def whole(v, where, default, lo, hi):
    n = num(v, where, None, lo, hi)
    if n is None:
        return default
    if n != int(n):
        err(f"{where} must be a whole number (got {n:g})")
        return default
    return int(n)


def flag(v, where, default):
    if v is None:
        return default
    if not isinstance(v, bool):
        err(f"{where} must be true or false (got {v!r})")
        return default
    return v


def only(spec, allowed, where):
    for k in spec:
        if k not in allowed:
            err(f"{where}: unknown key '{k}' (allowed: {', '.join(sorted(allowed))})")


def int_key(k, where, lo, hi):
    try:
        i = int(str(k), 10)
    except (TypeError, ValueError):
        err(f"{where}: '{k}' is not a whole number")
        return None
    if not lo <= i <= hi:
        err(f"{where}: {i} is out of range ({lo}-{hi})")
        return None
    return i


def parse_kv(s):
    out = {}
    for m in re.finditer(r"([A-Za-z_]\w*)\s*:\s*('[^']*'|\"[^\"]*\"|[^\s,}]+)", s):
        k, v = m.group(1), m.group(2)
        if v[:1] in "'\"":
            out[k] = v[1:-1]
        elif v in ("true", "false"):
            out[k] = v == "true"
        else:
            try:
                out[k] = int(v)
            except ValueError:
                try:
                    out[k] = float(v)
                except ValueError:
                    out[k] = v
    return out


def parse_meta(raw):
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            v = json.loads(raw)
        except json.JSONDecodeError:
            return parse_kv(raw)
        return v if isinstance(v, dict) else {}
    return {}


META_KEYS = ("meta", "metadata")

KNOWN_PARAM_KEYS = {
    "debug", "displayName", "displayorder", "enumValues", "exponent", "index",
    "initialValue", "initialized", "ioType", "isEnum", "maximum", "minimum",
    "name", "order", "paramId", "saveable", "sendinit", "serialId",
    "signalIndex", "steps", "transmittable", "type", "unit", "visible",
    "constrainFunc", *META_KEYS,
}


def param_meta(p):
    for k in META_KEYS:
        if p.get(k) not in (None, "", {}, []):
            return parse_meta(p[k])
    return {}


def classify(p):
    meta = param_meta(p)
    if meta.get("hidden") is True or p.get("visible") is False:
        return "skip"
    if p.get("signalIndex") is not None:
        return "skip"
    if p.get("type") not in (None, "", "ParameterTypeNumber"):
        return "skip"
    want = meta.get("control")
    if want in ("knob", "button"):
        return want
    if p.get("isEnum") and len(p.get("enumValues") or []) == 2:
        return "button"
    if (p.get("steps") or 0) == 2:
        return "button"
    return "knob"


def no_duplicate_keys(pairs):
    keys = [k for k, _ in pairs]
    dup = sorted({k for k in keys if keys.count(k) > 1})
    if dup:
        raise ValueError(f"key {dup[0]!r} appears twice in one object")
    return dict(pairs)


def check_export(desc, where):
    bad = []

    def whole_num(v, lo=0):
        return isinstance(v, int) and not isinstance(v, bool) and v >= lo

    if not isinstance(desc, dict):
        die(f"{where}: the top level must be a JSON object")
    params = desc.get("parameters")
    if not isinstance(params, list):
        die(f"{where}: 'parameters' must be a list")
    for key, lo in (("numInputChannels", 0), ("numOutputChannels", 0)):
        if not whole_num(desc.get(key), lo):
            bad.append(f"{key} must be a whole number >= {lo} (got {desc.get(key)!r})")
    for key in ("numMidiInputPorts", "numMidiOutputPorts"):
        if desc.get(key) is not None and not whole_num(desc[key]):
            bad.append(f"{key} must be a whole number (got {desc[key]!r})")
    if not isinstance(desc.get("meta", {}), dict):
        bad.append("'meta' must be an object")
    names, indices = set(), set()
    for i, p in enumerate(params):
        if not isinstance(p, dict) or not isinstance(p.get("name"), str):
            bad.append(f"parameters[{i}] needs a text 'name'")
            continue
        n, ix = p["name"], p.get("index")
        if n in names:
            bad.append(f"parameter name {n!r} appears twice")
        names.add(n)
        if not whole_num(ix) or ix >= len(params):
            bad.append(f"parameter {n!r}: index must be a whole number below {len(params)} (got {ix!r})")
        elif ix in indices:
            bad.append(f"parameter {n!r}: index {ix} is used twice")
        else:
            indices.add(ix)
        for key in ("minimum", "maximum", "initialValue"):
            v = p.get(key)
            if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float))):
                bad.append(f"parameter {n!r}: {key} must be a number (got {v!r})")
    if bad:
        die(f"{where} is not a usable RNBO export:\n  " + "\n  ".join(bad))


def find_source(export):
    default = export / "rnbo_source.h"
    if default.exists():
        return default.name
    for h in sorted(export.glob("*.h")):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+\.h", h.name):
            continue
        if "class rnbomatic" in h.read_text(encoding="utf-8", errors="ignore"):
            return h.name
    return None


def load_export(daisy):
    export = daisy / "export"
    dj = export / "description.json"
    if not dj.exists():
        die(f"{dj} not found. Export from Max (Minimal Export) into export/ or run `rnbo2daisy sync`.")
    try:
        desc = json.loads(dj.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as e:
        die(f"{dj}: {e}")
    check_export(desc, dj)
    src = find_source(export)
    if not src:
        die(f"no RNBO source header (class rnbomatic) in {export}")
    if not (export / "common").is_dir():
        die(f"{export}/common is missing: use Minimal Export")
    meta = desc.get("meta", {})
    v = str(meta.get("rnboversion", ""))
    if ver(v) is None:
        warn(f"RNBO version {v!r} is unreadable: cannot check it is 1.4.0 or newer")
    elif ver(v) < (1, 4, 0):
        warn(f"RNBO {v} is older than 1.4.0 (minimal export needs 1.4.0+)")
    if desc.get("externalDataRefs"):
        warn("patch uses external data (samples/buffers): not handled by this tool")
    return desc, src


def uart_pairs():
    return "; ".join(
        f"{name}: tx {'/'.join('D%d' % p for p in sorted(tx))} "
        f"with rx {'/'.join('D%d' % p for p in sorted(rx))}"
        for name, tx, rx in UARTS)


def pnum(p, key, default):
    v = p.get(key)
    return default if v is None else v


def export_info(daisy):
    desc, src = load_export(daisy)
    m = desc.get("meta", {})
    print(f"export: {m.get('name', '?')}  RNBO {m.get('rnboversion', '?')}  header={src}")
    print(f"  params={len(desc['parameters'])}  in={desc['numInputChannels']}  out={desc['numOutputChannels']}"
          f"  midi in/out={desc.get('numMidiInputPorts') or 0}/{desc.get('numMidiOutputPorts') or 0}")
    if desc.get("numMidiInputPorts") or desc.get("numMidiOutputPorts"):
        print('  MIDI: generated as a UART interface on D13 (tx) / D14 (rx). '
              'Add a "midi" block to')
        print("        mapping.json to change the pins, transport, port or channel.")
    for p in desc["parameters"]:
        kind = classify(p)
        extra = ""
        if p.get("steps"):
            extra += f" steps={p['steps']}"
        if p.get("isEnum"):
            extra += f" enum={len(p.get('enumValues') or [])}"
        hints = param_meta(p)
        if hints:
            extra += f" meta={json.dumps(hints, sort_keys=True)}"
        unknown = sorted(set(p) - KNOWN_PARAM_KEYS)
        if unknown:
            extra += f"  EXTRA-FIELDS={','.join(unknown)}"
        print(f"  {p['index']:>3}  {p['name']:<22} {kind:<7} "
              f"{pnum(p, 'minimum', 0):g}..{pnum(p, 'maximum', 1):g}"
              f"  init={pnum(p, 'initialValue', 0):g}{extra}")
    for w in warnings:
        print(f"gen: WARN: {w}")


class Plan:
    def __init__(self, desc, mapping):
        self.params = {p["name"]: p for p in desc["parameters"]}
        self.claimed = {}
        self.sel_pins = set()
        self.used = {}
        self.knobs = []
        self.adc = []
        self.btn = []
        self.sr = None
        self.sets = {}
        self.midi = None
        self.nin = desc["numInputChannels"]
        self.nout = desc["numOutputChannels"]
        self.midi_in = desc.get("numMidiInputPorts") or 0
        self.midi_out = desc.get("numMidiOutputPorts") or 0
        if self.nin > 2 or self.nout > 2:
            err(f"patch has {self.nin} in / {self.nout} out channels: "
                f"the Seed codec has 2 in / 2 out")
        if not isinstance(mapping, dict):
            err("mapping.json must be a JSON object")
            mapping = {}
        self.tune = {}
        self.build(mapping)

    def pin(self, name, where, adc=False, select=False):
        if name is None:
            err(f"{where}: no pin given")
            return None
        m = re.fullmatch(r"([DA])([0-9]+)", str(name))
        if not m:
            err(f"{where}: bad pin '{name}' (use D0-D30 or A0-A11)")
            return None
        kind, n = m.group(1), int(m.group(2))
        if kind == "A":
            if n >= MAX_ADC:
                err(f"{where}: bad pin '{name}' (A0-A{MAX_ADC - 1})")
                return None
            n = A_TO_D[n]
        elif n > 30:
            err(f"{where}: bad pin '{name}' (D0-D30)")
            return None
        if n in RESERVED:
            err(f"{where}: pin {name} is {RESERVED[n]} (used for USB)")
            return None
        if adc and n not in ADC_PINS:
            err(f"{where}: pin {name} is not an ADC pin (ADC pins: D15-D25, D28 = A0-A11)")
            return None
        if n in self.claimed and not (select and n in self.sel_pins):
            err(f"{where}: pin {name} already used by {self.claimed[n]}")
            return None
        self.claimed.setdefault(n, where)
        if select:
            self.sel_pins.add(n)
        return n

    def param_ok(self, name, where):
        if not isinstance(name, str) or not name:
            err(f"{where}: no parameter name given")
            return False
        if name not in self.params:
            err(f"{where}: parameter '{name}' not in export")
            return False
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            err(f"{where}: parameter name '{name}' is not a valid C identifier")
            return False
        if self.params[name].get("signalIndex") is not None:
            err(f"{where}: '{name}' is a signal parameter (param~) and cannot be "
                f"driven by a control")
            return False
        return True

    def claim(self, name, where):
        if not self.param_ok(name, where):
            return None
        if name in self.used:
            err(f"{where}: parameter '{name}' already controlled by {self.used[name]}")
            return None
        self.used[name] = where
        return name

    def spec(self, raw, where, allowed):
        if isinstance(raw, str):
            return {"param": raw}
        if isinstance(raw, dict):
            only(raw, allowed, where)
            return raw
        err(f"{where}: expected a parameter name or an object (got {raw!r})")
        return None

    def shaping(self, spec, where):
        return (flag(spec.get("invert"), f"{where}.invert", False),
                num(spec.get("shape"), f"{where}.shape", 1.0, 0.05, 20.0))

    def mode(self, spec, where):
        m = spec.get("mode", "momentary")
        if not isinstance(m, str) or m not in MODES:
            err(f"{where}: mode must be one of {', '.join(sorted(MODES))} (got {m!r})")
            return "momentary"
        return m

    def build(self, m):
        only(m, TOP_KEYS, "mapping.json")
        for k, (default, lo, hi) in TUNING.items():
            self.tune[k] = num(m.get(k), k, default, lo, hi)
        self.tune["debug"] = flag(m.get("debug"), "debug", False)
        if self.tune["deadband"] > 0.1:
            warn(f"deadband {self.tune['deadband']:g} is large: a knob must move "
                 f"{self.tune['deadband'] * 100:.0f}% of its travel before anything is sent")
        self.midi_pass(m.get("midi"))
        self.knob_pass(m.get("knobs") or [])
        self.mux_pass(m.get("mux") or [])
        self.button_pass(m.get("buttons") or {})
        self.set_pass(m.get("set") or {})

    def midi_pass(self, raw):
        w = "midi"
        have_in, have_out = self.midi_in, self.midi_out
        if raw is None:
            if not have_in and not have_out:
                return
            raw = {}
        if not isinstance(raw, dict):
            err(f"{w}: expected an object (got {raw!r})")
            return
        only(raw, MIDI_KEYS, w)
        if not have_in and not have_out:
            err(f"{w}: the export has no MIDI ports, so there is nothing to wire up. "
                f"Add a midiin or midiout (notein, ctlin, noteout ...) to the patch "
                f"and re-export, or drop the midi block.")
            return
        if not flag(raw.get("enable"), f"{w}.enable", True):
            return

        transport = raw.get("transport", "uart")
        if not isinstance(transport, str) or transport not in MIDI_TRANSPORTS:
            err(f"{w}.transport must be one of {', '.join(sorted(MIDI_TRANSPORTS))} "
                f"(got {transport!r})")
            transport = "uart"
        thru = flag(raw.get("thru"), f"{w}.thru", False)
        in_on = bool(have_in) or thru
        out_on = bool(have_out)

        for k, ok, need in (("in_channel", in_on, "MIDI input"),
                            ("clock", in_on, "MIDI input"),
                            ("sysex", in_on, "MIDI input"),
                            ("in_port", have_in, "MIDI input ports"),
                            ("out_channel", out_on, "MIDI output ports"),
                            ("out_port", out_on, "MIDI output ports")):
            if k in raw and not ok:
                err(f"{w}.{k}: the export has no {need}")

        uart = None
        if transport == "uart":
            tx = self.pin(raw.get("tx_pin", MIDI_TX), f"{w}.tx_pin")
            rx = self.pin(raw.get("rx_pin", MIDI_RX), f"{w}.rx_pin")
            if tx is not None and rx is not None:
                periph = next((n for n, t, r in UARTS if tx in t and rx in r), None)
                if periph is None:
                    err(f"{w}: tx D{tx} and rx D{rx} are not one UART on the Seed. "
                        f"Legal pairs -- {uart_pairs()}")
                else:
                    uart = Uart(periph, tx, rx)
        else:
            for k in ("rx_pin", "tx_pin"):
                if k in raw:
                    err(f'{w}.{k}: only the "uart" transport uses pins')
            if self.tune["debug"]:
                err(f'{w}: transport "usb" and debug both need the Seed\'s USB port. '
                    f'Set debug false, or put MIDI on the "uart" transport.')

        def channel(key, any_word):
            v = raw.get(key)
            if v is None:
                return -1
            if isinstance(v, str):
                if v == any_word:
                    return -1
                err(f"{w}.{key} must be {any_word!r} or a channel 1-16 (got {v!r})")
                return -1
            return whole(v, f"{w}.{key}", 0, 1, 16) - 1

        def port(key, count, any_word=False):
            if any_word and raw.get(key) == "all":
                return -1
            return whole(raw.get(key), f"{w}.{key}", 0, 0, max(count - 1, 0))

        self.midi = Midi(
            transport=transport, uart=uart, in_on=in_on, out_on=out_on, thru=thru,
            in_port=port("in_port", have_in) if have_in else 0,
            out_port=port("out_port", have_out, True) if out_on else 0,
            in_chan=channel("in_channel", "all"),
            out_chan=channel("out_channel", "patch"),
            clock=flag(raw.get("clock"), f"{w}.clock", False),
            sysex=flag(raw.get("sysex"), f"{w}.sysex", False))

    def knob_pass(self, raw_knobs):
        if not isinstance(raw_knobs, list):
            err("knobs: expected a list")
            return
        for i, raw in enumerate(raw_knobs):
            w = f"knobs[{i}]"
            k = self.spec(raw, w, {"pin", "param", "invert", "shape"})
            if k is None:
                continue
            if "pin" not in k and i >= MAX_ADC:
                err(f"{w}: more knobs than the Seed's {MAX_ADC} ADC pins. "
                    f"Give explicit pins, or put the extras behind a multiplexer.")
                continue
            p = self.pin(k.get("pin", f"A{i}"), w, adc=True)
            name = self.claim(k.get("param"), w)
            invert, shape = self.shaping(k, w)
            if p is None or name is None:
                continue
            self.adc.append(Single(p))
            self.knobs.append(Knob(adc=len(self.adc) - 1, mux=-1, param=name,
                                   invert=invert, shape=shape))

    def mux_pass(self, raw_muxes):
        if not isinstance(raw_muxes, list):
            err("mux: expected a list")
            return
        specs = []
        for i, mx in enumerate(raw_muxes):
            w = f"mux[{i}]"
            if not isinstance(mx, dict):
                err(f"{w}: expected an object (got {mx!r})")
                continue
            only(mx, {"adc_pin", "select", "channels"}, w)
            p = self.pin(mx.get("adc_pin"), w, adc=True)
            sel_names = mx.get("select") or []
            chans = mx.get("channels") or {}
            if not isinstance(sel_names, list) or not isinstance(chans, dict):
                err(f"{w}: select must be a list and channels an object")
                continue
            if not sel_names:
                err(f"{w}: no select pins")
                continue
            if len(sel_names) > MAX_SEL:
                err(f"{w}: at most {MAX_SEL} select pins, got {len(sel_names)}")
                continue
            if len({str(s) for s in sel_names}) != len(sel_names):
                err(f"{w}: select lists the same pin twice")
                continue
            if not chans:
                err(f"{w}: no channels")
                continue
            sels = [self.pin(s, f"{w}.select", select=True) for s in sel_names]
            keys = [int_key(c, f"{w}.channels", 0, MAX_MUX_CH - 1) for c in chans]
            if len(set(keys)) != len(keys):
                err(f"{w}: two channel keys mean the same number (e.g. '1' and '01')")
                continue
            if p is None or None in sels or None in keys:
                continue
            specs.append(MuxSpec(w, p, sels, chans, width=max(keys) + 1))
        self.mux_groups(specs)

    def mux_groups(self, specs):
        groups = {}
        for s in specs:
            groups.setdefault(tuple(s.sels), []).append(s)
        keys = list(groups)
        for i, ka in enumerate(keys):
            for kb in keys[i + 1:]:
                if set(ka) & set(kb):
                    err(f"{groups[ka][0].where} and {groups[kb][0].where} share some "
                        f"select pins but not all: use the same select list for both, "
                        f"or give each its own pins")
        for key, members in groups.items():
            widest = max(members, key=lambda s: s.width)
            n_all = widest.width
            need = max(1, (n_all - 1).bit_length())
            for s in members:
                if len(s.sels) < need:
                    blame = "" if s is widest else f", set by {widest.where} on the same select pins"
                    err(f"{s.where}: {n_all} channels{blame} need {need} select pins, "
                        f"got {len(s.sels)}")
                    continue
                self.adc.append(Mux(s.pin, n_all, s.sels))
                for c, raw in sorted(s.chans.items(), key=lambda kv: int(kv[0])):
                    cw = f"{s.where}.channels[{c}]"
                    ch = self.spec(raw, cw, {"param", "invert", "shape"})
                    if ch is None:
                        continue
                    name = self.claim(ch.get("param"), cw)
                    invert, shape = self.shaping(ch, cw)
                    if name:
                        self.knobs.append(Knob(adc=len(self.adc) - 1, mux=int(c),
                                               param=name, invert=invert, shape=shape))

    def button_pass(self, b):
        if not isinstance(b, dict):
            err("buttons: expected an object")
            return
        only(b, {"gpio", "shiftreg"}, "buttons")
        gpio = b.get("gpio") or []
        if not isinstance(gpio, list):
            err("buttons.gpio: expected a list")
            gpio = []
        for i, raw in enumerate(gpio):
            w = f"buttons.gpio[{i}]"
            bt = self.spec(raw, w, {"pin", "param", "active_low", "pull", "mode"})
            if bt is None:
                continue
            p = self.pin(bt.get("pin"), w)
            name = self.claim(bt.get("param"), w)
            pull = bt.get("pull", "none")
            mode = self.mode(bt, w)
            low = flag(bt.get("active_low"), f"{w}.active_low", False)
            if not isinstance(pull, str) or pull not in PULLS:
                err(f"{w}: pull must be one of {', '.join(sorted(PULLS))} (got {pull!r})")
                continue
            if p is None or name is None:
                continue
            if pull == "none":
                warn(f"{w}: pull is 'none', so a pin with nothing driving it reads noise. "
                     f"Wire the button to ground and set active_low true with pull 'up'.")
            self.btn.append(Button(pin=p, param=name, low=low, pull=pull, mode=mode))
        self.sr_pass(b.get("shiftreg"))

    def sr_pass(self, sr):
        if not sr:
            return
        w = "buttons.shiftreg"
        if not isinstance(sr, dict):
            err(f"{w}: expected an object (got {sr!r})")
            return
        only(sr, {"load", "clock", "data", "inputs", "active_low"}, w)
        pins = [self.pin(sr.get(k), f"{w}.{k}") for k in ("load", "clock", "data")]
        low = flag(sr.get("active_low"), f"{w}.active_low", False)
        raw_in = sr.get("inputs") or {}
        if not isinstance(raw_in, dict) or not raw_in:
            err(f"{w}: no inputs")
            return
        ins = []
        seen_bits = set()
        for c in sorted(raw_in, key=lambda k: str(k)):
            cw = f"{w}.inputs[{c}]"
            bit = int_key(c, f"{w}.inputs", 0, MAX_SR_BITS - 1)
            if bit is not None and bit in seen_bits:
                err(f"{cw}: bit {bit} is listed twice (e.g. '1' and '01')")
                continue
            seen_bits.add(bit)
            si = self.spec(raw_in[c], cw, {"param", "mode"})
            if si is None or bit is None:
                continue
            name = self.claim(si.get("param"), cw)
            if name:
                ins.append(SrInput(bit=bit, param=name, mode=self.mode(si, cw)))
        if None in pins or not ins:
            return
        ins.sort(key=lambda d: d.bit)
        bits = ((ins[-1].bit + 8) // 8) * 8
        self.sr = ShiftReg(*pins, inputs=ins, bits=bits, low=low)

    def set_pass(self, sets):
        if not isinstance(sets, dict):
            err("set: expected an object")
            return
        for name, val in sets.items():
            if not self.param_ok(name, "set"):
                continue
            if val is None:
                err(f"set.{name}: no value given")
                continue
            v = num(val, f"set.{name}", None, 0.0, 1.0)
            if v is None:
                continue
            modes = {d.param: d.mode for d in
                     self.btn + (self.sr.inputs if self.sr else [])}
            if modes.get(name) == "toggle":
                warn(f"set.{name} is also controlled by {self.used[name]}: "
                     f"the toggle starts on if this is 0.5 or more, off otherwise")
            elif name in modes:
                warn(f"set.{name} is also controlled by {self.used[name]}: "
                     f"a momentary button sends 0 at boot, replacing this value")
            elif name in self.used:
                warn(f"set.{name} is also controlled by {self.used[name]}: "
                     f"the control overrides it as soon as it is read")
            self.sets[name] = v


def write_text(path, text):
    # Path.write_text has no newline= before Python 3.10.
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def utf8_console():
    for s in (sys.stdout, sys.stderr):
        s.reconfigure(errors="replace")


def write_out(path, body, force):
    content = f"{HEADER}\n// gen-sha256: {sha(body)}\n{body}"
    if path.exists():
        old = path.read_text(encoding="utf-8")
        m = re.match(r"// GENERATED by .*\n// gen-sha256: ([0-9a-f]{64})\n", old)
        if not m:
            reason = "is not generated (no header)"
        elif sha(old[m.end():]) != m.group(1):
            reason = "was edited by hand"
        else:
            reason = None
        if reason:
            if not force:
                die(f"{path} {reason}. Re-run with --force to overwrite (a .bak copy is kept).")
            write_text(path.with_name(path.name + ".bak"), old)
    write_text(path, content)


FLAGS = {"--force", "--export-info"}


def main():
    sys.stdout.reconfigure(line_buffering=True)
    utf8_console()
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = {a for a in sys.argv[1:] if a.startswith("--")}
    bad = flags - FLAGS
    if bad:
        die(f"unknown flag {' '.join(sorted(bad))} (known: {', '.join(sorted(FLAGS))})")
    if len(args) != 1:
        die(__doc__)
    daisy = Path(args[0])
    if "--export-info" in flags:
        export_info(daisy)
        return
    desc, src = load_export(daisy)
    mp = daisy / "mapping.json"
    if not mp.exists():
        die(f"{mp} not found. Run `rnbo2daisy automap` to draft one from the export.")
    try:
        mapping = json.loads(mp.read_text(encoding="utf-8-sig"),
                             object_pairs_hook=no_duplicate_keys)
    except ValueError as e:
        die(f"{mp}: {e}")
    plan = Plan(desc, mapping)
    body = generate(desc, src, plan) if not errors else ""
    for w in warnings:
        print(f"gen: WARN: {w}")
    if errors:
        for e in errors:
            print(f"gen: ERROR: {e}", file=sys.stderr)
        sys.exit(1)
    unmapped = [p for p in desc["parameters"]
                if p["name"] not in plan.used and p["name"] not in plan.sets]
    if unmapped:
        print("gen: UNMAPPED (stay at default): " +
              " ".join(f"{p['name']}={pnum(p, 'initialValue', 0):g}" for p in unmapped))
    out = daisy / "RNBO.cpp"
    write_out(out, body, "--force" in flags)
    n_sr = len(plan.sr.inputs) if plan.sr else 0
    midi = "off"
    if plan.midi:
        md = plan.midi
        dirs = "+".join(d for d, on in (("in", md.in_on), ("out", md.out_on)) if on)
        midi = f"{md.transport}:{dirs}" + (" +thru" if md.thru else "")
    print(f"gen: wrote {out}  knobs={len(plan.knobs)} buttons={len(plan.btn)} "
          f"shiftreg={n_sr} set={len(plan.sets)} adc={len(plan.adc)}/{MAX_ADC} "
          f"gain={plan.tune['output_gain']:g} midi={midi}")


if __name__ == "__main__":
    main()
