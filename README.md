# rnbo2daisy

Turn a RNBO patch into [Daisy Seed](https://electro-smith.com/products/daisy-seed)
firmware. Simply export your patch and use this tool to create the C++ file Daisy expects.

## Installation

1. Set up the [Daisy toolchain](https://docs.daisy.audio/tutorials/toolchain-mac/) and
flash the [Daisy bootloader](https://docs.daisy.audio/tutorials/_a7_Getting-Started-Daisy-Bootloader/)
once.

2. Install [dfu-util](https://sourceforge.net/p/dfu-util/dfu-util/ci/master/tree/).

````bash
brew install dfu-util
````

3. Install rnbo2daisy.

````bash
git clone https://github.com/matthewjcarpenter/rnbo2daisy.git ~/.local/share/rnbo2daisy
ln -sfn ~/.local/share/rnbo2daisy/bin/rnbo2daisy "$(brew --prefix)/bin/rnbo2daisy"
````
Complete these steps once to use the tool via command line in future projects.

## Use

1. Create a folder for your Daisy project (separate from your Max project folder).

```bash
mkdir MyPatch && cd MyPatch
````

2. In this directory, run: 

````bash
rnbo2daisy setup
````

3. Export your RNBO patch.
 - Select "C++ Source Code" export
 - Select "Minimal Export" option
 - Place files in `/daisy/export` in your patch folder

4. Run:

````bash
rnbo2daisy automap
````

5. Open `mapping.json` and change the default pin names, mapping each RNBO parameter to the selected Daisy pin.

- Example: `"pin": "A0", "param": "Waveform"` > `"pin": "A4", "param": "Waveform"`

6. Generate `RNBO.cpp`, the C++ firmware for the Daisy Seed.

````bash
rnbo2daisy gen
````

7. Build the C++ firmware and flash it to the Daisy Seed. 
- *Seed must be in Bootloader mode (press-and-release RESET, then BOOT). Status light will be "breathing".*

````bash
rnbo2daisy flash
````

After re-exporting your RNBO patch, run `gen && flash` again. Re-run `automap` only if the
parameters changed.

`automap` and `gen` will not overwrite existing files without `--force`.

## Commands

| Command | Effect |
|---|---|
| `setup` | Check tools, fetch and build libDaisy, link it, copy the Makefile |
| `sync <folder>` | Copy a Minimal Export into `daisy/export/` |
| `info` | List every parameter, how it is classified, and any problems |
| `automap [--knobs N] [--order A,B] [--button-pins D10,D11] [--debug] [--force]` | Draft `mapping.json` |
| `gen [--force]` | Write `RNBO.cpp` |
| `build` / `flash` | Compile / build, wait for DFU, program |
| `test [--compile]` | Self-check; `--compile` adds three real builds |
| `version` | Print the version |

`gen` and `automap`
keep a `.bak` when overwriting files using `--force`.

## License

MIT. The C++ templates and Makefile derive from Cycling '74's
[rnbo.example.daisy](https://github.com/Cycling74/rnbo.example.daisy), also
MIT. Not affiliated with Cycling '74 or Electro-Smith.
