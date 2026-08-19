# fw2patch

ROM patch utility for **FreeWili 2** display firmware (`FW2Display.uf2`).

Applies small, well-understood byte patches to a copy of the display firmware
from your own board's SD card. The first (and currently only) patch turns off
the LED light show that plays on every power-on.

> **Unofficial community tool — not affiliated with or endorsed by FreeWili.**
> You are modifying device firmware. It has worked on the author's board;
> it may brick yours. **Use entirely at your own risk.** Read
> [Safety](#safety-and-recovery) before flashing anything.

## Why this exists

On display firmware **v07**, the boot LED pattern is a **compile-time
constant**: the boot code hardcodes pattern 10 (`BARGRAPH`, the sound-reactive
show). The stored `lshowdef` setting is only applied when you change it in the
on-device menu — it is **never read at boot** — so no setting, settings.txt
edit, or SD-card trick can disable the boot show. Only a firmware patch can.

## Patches

### `lightshow-manual` — boot LED light show → MANUAL (LEDs dark at boot)

A **one-byte** change in the display boot code:

| | |
|---|---|
| Instruction | `movs r3, #10` → `movs r3, #0` |
| Effect | boot `STATE.pattern`: 10 (`BARGRAPH`) → 0 (`MANUAL`) |
| Result | LEDs stay dark at power-on until something explicitly drives them |

Everything else is untouched: light-show apps, the settings menu, and every
other pattern still work normally after boot — only the *boot default*
changes. (Pattern indices match the official `owLEDLightShow` enum in the
public [onewili](https://github.com/freewili/onewili) API.)

## How it stays safe

- **No hardcoded offsets.** The patch site is located by scanning the code
  image for a unique 16-byte instruction signature (position-independent
  encodings only). If your firmware build doesn't contain exactly that
  signature — in stock or patched form, exactly once — the tool **refuses and
  writes nothing**.
- **Your input file is never modified.** A patched copy is written next to it.
- **Self-verifying.** After patching, the tool re-diffs output vs input and
  fails if anything other than the planned bytes changed, then re-parses the
  output and confirms the patch reads back correctly.
- **Reversible.** `revert` restores the stock bytes; on v07 the result is
  byte-identical to stock firmware. Even so, keep a copy of the original
  `FW2Display.uf2` — the flashing steps below stash one right on the SD card.

Why a byte-patched image boots at all: the v07 display image's RP2350
`IMAGE_DEF` contains no `HASH_DEF` or `SIGNATURE` (the bootrom does not verify
it), and UF2 blocks carry no payload checksum.

## Requirements

Python 3.8+ — no dependencies, single file.

## Usage

```console
$ python3 fw2patch.py list
$ python3 fw2patch.py status FW2Display.uf2
$ python3 fw2patch.py apply  FW2Display.uf2 -p lightshow-manual
$ python3 fw2patch.py revert FW2Display.patched.uf2 -p lightshow-manual
```

`apply` writes `FW2Display.patched.uf2` by default and prints the input/output
SHA-256 plus exactly which bytes changed. Use `-o` to choose the path — when
writing to the SD card, name it `FW2Display.uf2` (the only name the flasher
reads; see [Flashing procedure](#flashing-procedure-v07)). The input file is
never modified, and `-o` refuses to overwrite it.

### Known-good hashes (v07)

| SHA-256 (first 16) | File |
|---|---|
| `0d49cdd3ebf4e006…` | stock `FW2Display.uf2` v07 |
| `f1fb54694258938b…` | v07 + `lightshow-manual` |

`status` recognizes these automatically.

## Flashing procedure (v07)

The display CPU's flash is not directly writable from a computer; the
supported path is the board's own **Display Flasher**, which reads a single,
**hardcoded** filename — `/firmware/FW2Display.uf2` — off SD card A and writes
it to the display CPU. (The flasher takes no filename argument and does not
offer a picker; verified in the Main firmware.)

Two consequences worth knowing:

- **The file you flash must be named exactly `FW2Display.uf2`.** A patched file
  under any other name is ignored — whatever you want flashed has to *be*
  `/firmware/FW2Display.uf2` at flash time.
- **You can keep other UF2s in `/firmware/` and the flasher won't touch them.**
  That makes the card itself the ideal place to stash your stock backup: copy
  the original to a second name (e.g. `FW2DisplayOriginal.uf2`) and it sits
  there untouched as a one-copy restore point — no computer needed to revert.

### Steps

1. **Share the SD card to your computer**: on the running board hold
   **yellow+blue+red** (card A mounts as `NO NAME`).
2. **Confirm the card's firmware is stock and back it up *on the card*.** With
   the card mounted, in `/firmware/`:
   ```console
   $ python3 fw2patch.py status FW2Display.uf2        # expect: recognized stock v07
   $ cp FW2Display.uf2 FW2DisplayOriginal.uf2          # backup, kept on the card
   ```
   Do this copy **before** flashing anything patched — otherwise the "backup"
   is just a copy of an already-patched file. (Also keep a copy off the card if
   you can; a dead SD card takes the on-card backup with it.)
3. **Build the patched image straight onto the card**, writing to the exact
   name the flasher wants:
   ```console
   $ python3 fw2patch.py apply FW2DisplayOriginal.uf2 -p lightshow-manual -o FW2Display.uf2 --force
   ```
   Check the printed hashes: input `0d49cdd3…`, output `f1fb5469…`
   (`recognized: FW2Display v07 + lightshow-manual`).
4. **Eject the volume cleanly.**
5. **Power-cycle into the app** (hold gray to power off, hold gray to power
   on).
6. Run **Settings ▸ System ▸ Display Flasher**. The main console logs the
   segments and finishes with `launched … bytes` / `Ok`.
7. Power-cycle and verify: the LEDs stay dark at boot.

### Revert

Restore the stock file over the flashed one and reflash:

```console
$ cp FW2DisplayOriginal.uf2 FW2Display.uf2     # on the card, in /firmware/
```

then eject, power-cycle into the app, and run **Display Flasher** again. On v07
this returns the display CPU to byte-for-byte stock. (Equivalently, if you
don't have the on-card backup, `fw2patch revert <patched>.uf2 -o FW2Display.uf2`
reconstructs stock from the patched file.)

## Safety and recovery

- **Verified on exactly one board** (a production FreeWili 2 running v07):
  patched, flashed, and confirmed persistent across full power cycles. Your
  board and firmware may differ — that's what the signature check is for, but
  the risk is yours.
- The patch touches none of the permanent-brick surfaces (OTP, clocks, core
  voltage, flash timing, partition table). The realistic failure mode is
  **power loss mid-flash** — keep the battery charged / power stable while
  Display Flasher runs.
- On the tested board, RP2350 OTP was factory-unprogrammed (secure boot off,
  BOOTSEL not disabled), so even a bad flash was recoverable via the
  red-button BOOTSEL path and `picotool`. If your board reports a different
  security state, stop.
- Only flash a file this tool produced from **your own board's** stock
  firmware, and keep the stock backup (the flashing steps keep one on the card
  as `FW2DisplayOriginal.uf2`).

## Compatibility

Verified against display firmware **v07** (2026-08). Other builds: the tool
locates the patch site by signature, so it may work on adjacent builds — and
will cleanly refuse when it can't find an unambiguous match. If it refuses on
a newer official firmware, please open an issue with your firmware version
and the `status` output.

## License

MIT — see [LICENSE](LICENSE). No warranty of any kind.
