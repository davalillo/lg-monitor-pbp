#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Switch an LG 43UD79 between display scenarios, by intent.

A profile says WHAT you want, never HOW it is done:

    [profiles.full]
    layout = "single"
    input  = "hdmi-4"

    [profiles.pbp]
    layout  = "pbp"
    arrange = "vertical"
    top     = "hdmi-3"
    bottom  = "hdmi-4"

The monitor's serial commands (`kn`, `xb`, `xc`, `kp`), the compositor modes,
the positions and the re-probing are derived from that plus the physical wiring
declared once in `[links]`.

Configuration lives in $XDG_CONFIG_HOME/lg-mode/profiles.toml
(~/.config/lg-mode/profiles.toml), overridable with --config or
LG_MODE_CONFIG. The repository ships profiles.example.toml as a template.

Hardware facts this was built against (measured, see project memory):
  * only the rear HDMI cable reaches 4K60; the USB-C hub path tops out at 4K30;
  * PBP re-publishes a synthetic EDID per window, so panel size cannot be read
    from it while a split layout is active;
  * re-enabling PBP makes the sub window inherit the main input, so both window
    inputs are always set explicitly;
  * niri caches the mode list per connector and does not re-probe on its own;
  * DMS re-applies its own output profile during the EDID churn, so the final
    state is applied and re-checked until it holds;
  * DMS keeps its own per-output `disabled` flag in ~/.local/state/dms/session.json
    and only applies `off` to outputs that flag marks disabled, so turning an
    output off in niri alone is undone by the next re-application.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path

import serial

SERIAL_PORT = "/dev/ttyUSB0"
BAUD = 9600
SET_ID = 1
LAPTOP_OUTPUT = "eDP-1"

# Monitor input names -> serial data byte (43UD79 manual, input select table).
INPUT_CODES = {
    "hdmi-1": "90",
    "hdmi-2": "91",
    "hdmi-3": "92",
    "hdmi-4": "93",
    "displayport": "C0",
    "dp": "C0",
    "usb-c": "E0",
    "usbc": "E0",
}

# (layout, arrange/corner) -> `kn` data byte.
LAYOUT_CODES = {
    ("single", "none"): "00",
    ("pbp", "horizontal"): "01",
    ("pbp", "vertical"): "02",
    ("pip", "top-left"): "03",
    ("pip", "top-right"): "04",
    ("pip", "bottom-left"): "05",
    ("pip", "bottom-right"): "06",
}

PIP_SIZES = {"small": "00", "medium": "01", "large": "02"}

SERIAL_ATTEMPTS = 3
NIRI_ATTEMPTS = 2
CONVERGE_PASSES = 4
HALF_MIN_REFRESH_MHZ = 50_000
DMS_STATE_ATTEMPTS = 4
DMS_STATE_BACKOFF = (0.5, 1.5, 3.0)


class Failure(RuntimeError):
    pass


@dataclass
class Ack:
    status: str
    data: str

    @property
    def ok(self) -> bool:
        return self.status == "OK"


@dataclass
class Plan:
    """Everything needed to reach one profile, already translated."""

    name: str
    monitor: list[tuple[str, str, str]]  # (command, data, description)
    inputs: list[str]  # monitor inputs taking part, in layout order
    outputs: list[str]  # compositor outputs taking part, same order
    arrange: str
    pip_size: str | None = None

    @property
    def participants(self) -> list[str]:
        return self.outputs


# An output target: (mode, position), or None to keep the output off.
Target = tuple[str, tuple[int, int] | None] | None
Desired = dict[str, Target]


# --------------------------------------------------------------------------
# serial
# --------------------------------------------------------------------------


def serial_send(command: str, data: str) -> Ack:
    frame = f"{command} {SET_ID:02X} {data}\r".encode("ascii")
    last = Ack("NO", "")
    for attempt in range(1, SERIAL_ATTEMPTS + 1):
        with serial.Serial(
            SERIAL_PORT, BAUD, timeout=1.5, bytesize=8, parity="N", stopbits=1
        ) as port:
            port.reset_input_buffer()
            port.write(frame)
            raw = port.read_until(b"\r").decode("ascii", errors="replace").strip()
        if len(raw) >= 7 and raw[5:7] in ("OK", "NG"):
            return Ack(raw[5:7], raw[7:])
        last = Ack("NO", raw)
        if attempt < SERIAL_ATTEMPTS:
            time.sleep(0.4)
    return last


def monitor(command: str, data: str, what: str) -> None:
    ack = serial_send(command, data)
    print(f"  monitor: {command} {SET_ID:02X} {data}  ({what}) -> {ack.status} {ack.data}".rstrip())
    if not ack.ok:
        raise Failure(f"el monitor rechazó {command} {data} para «{what}»: {ack.status} {ack.data}".strip())


# --------------------------------------------------------------------------
# compositor
# --------------------------------------------------------------------------


def niri(*args: str) -> str:
    result = subprocess.run(["niri", "msg", *args], capture_output=True, text=True, check=False)
    output = (result.stdout + result.stderr).strip()
    if result.returncode != 0:
        raise Failure(f"niri msg {' '.join(args)} falló: {output}")
    return output


def outputs() -> dict:
    result = subprocess.run(
        ["niri", "msg", "-j", "outputs"], capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise Failure(f"no se pudo leer el estado de niri: {result.stderr.strip()}")
    return json.loads(result.stdout)


def logical(name: str, state: dict | None = None) -> dict | None:
    state = state if state is not None else outputs()
    return (state.get(name) or {}).get("logical")


def modes_of(name: str, state: dict) -> list[dict]:
    return list((state.get(name) or {}).get("modes") or [])


def preferred_mode(name: str, state: dict) -> dict | None:
    """The monitor's declared preferred timing, with a sane fallback."""
    modes = modes_of(name, state)
    for mode in modes:
        if mode.get("is_preferred"):
            return mode
    if not modes:
        return None
    return max(modes, key=lambda m: (m["width"] * m["height"], m["refresh_rate"]))


def mode_string(mode: dict) -> str:
    return f"{mode['width']}x{mode['height']}@{mode['refresh_rate'] / 1000:.3f}"


def force_reprobe(name: str) -> list[str]:
    """Force a fresh EDID read; niri keeps the stale mode list otherwise.

    Asking niri whether a mode exists is not enough: the stale list already
    answers yes, so the toggle has to happen unconditionally. The published list
    is returned so the caller can say what the monitor actually announces.
    """
    before = [mode_string(mode) for mode in modes_of(name, outputs())]
    niri("output", name, "off")
    time.sleep(1.5)
    niri("output", name, "on")
    time.sleep(2.5)
    after = [mode_string(mode) for mode in modes_of(name, outputs())]
    if not after:
        raise Failure(f"{name} no publicó ningún modo tras re-sondear")
    if after == before:
        print(f"  niri: {name} re-sondeada; el monitor sigue anunciando {after[0]}")
    else:
        print(f"  niri: {name} re-sondeada; ahora anuncia {after[0]}")
    return after


def apply_output(name: str, mode: str, position: tuple[int, int] | None) -> bool:
    width, height = (int(value) for value in mode.split("@")[0].split("x"))
    for _ in range(NIRI_ATTEMPTS):
        niri("output", name, "on")
        niri("output", name, "scale", "1")
        try:
            niri("output", name, "mode", mode)
        except Failure:
            pass
        if position is not None:
            niri("output", name, "position", "set", str(position[0]), str(position[1]))
        time.sleep(1.5)
        current = logical(name)
        if current and (current["width"], current["height"]) == (width, height):
            return True
    return False


def apply_desired(desired: Desired) -> None:
    for name, target in desired.items():
        if target is None:
            niri("output", name, "off")
            continue
        mode, position = target
        apply_output(name, mode, position)


def deviations(desired: Desired) -> list[str]:
    """Every output whose current state differs from the target, in words."""
    state = outputs()
    problems: list[str] = []
    for name, target in desired.items():
        current = logical(name, state)
        if target is None:
            if current:
                problems.append(f"{name} volvió a encenderse")
            continue
        mode, position = target
        width, height = (int(value) for value in mode.split("@")[0].split("x"))
        if not current:
            problems.append(f"{name} está apagada")
        elif (current["width"], current["height"]) != (width, height):
            problems.append(
                f"{name} está en {current['width']}x{current['height']}, no en {width}x{height}"
            )
        elif position is not None and (current["x"], current["y"]) != position:
            problems.append(f"{name} está en ({current['x']},{current['y']}), no en {position}")
    return problems


def matches(desired: Desired) -> bool:
    return not deviations(desired)


def converge(desired: Desired, passes: int = CONVERGE_PASSES) -> None:
    """Apply, wait and re-check: DMS re-applies its profile during EDID churn."""
    for attempt in range(1, passes + 1):
        apply_desired(desired)
        time.sleep(2.5)
        if matches(desired):
            for name, target in desired.items():
                if target is None:
                    print(f"  niri: {name} apagada (estable)")
                else:
                    mode, position = target
                    where = f" @ ({position[0]},{position[1]})" if position else " (posición según DMS)"
                    print(f"  niri: {name} {mode.split('@')[0]}{where} (estable)")
            return
        print(f"  niri: el compositor reaplicó su configuración, recolocando ({attempt}/{passes})")
    raise Failure("la disposición no se estabiliza: algo la reaplica constantemente")


def state_path() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    return Path(base) / "lg-mode" / "last-profile"


def remember(profile: str) -> None:
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(profile + "\n")


def recall() -> str | None:
    path = state_path()
    return path.read_text().strip() if path.exists() else None


def guard(desired: Desired, seconds: float, interval: float = 3.0) -> None:
    """Keep the state after the switch: the desktop re-applies its own profile.

    Anything that comes back gets corrected, so nothing is left to niri's
    automatic placement and no workspace can land on an invisible output. The
    state is verified once more at the end: a guard that ends while an output is
    still wrong would report success for something the user cannot see.
    """
    if seconds <= 0:
        return
    deadline = time.monotonic() + seconds
    catches = 0
    while time.monotonic() < deadline:
        time.sleep(interval)
        if matches(desired):
            continue
        catches += 1
        print(f"  guardia: el compositor desvió el estado; recolocando (corrección {catches})")
        apply_desired(desired)
    print(f"  guardia: {seconds:.0f}s vigilados, {catches} corrección(es)")
    if matches(desired):
        return
    print("  guardia: la disposición no se mantuvo; último intento")
    apply_desired(desired)
    time.sleep(2.5)
    problems = deviations(desired)
    if problems:
        raise Failure("la disposición no se sostiene: " + "; ".join(problems))


# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------


def config_path(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    from_env = os.environ.get("LG_MODE_CONFIG")
    if from_env:
        return Path(from_env).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "lg-mode" / "profiles.toml"


def load_config(path: Path) -> dict:
    if not path.exists():
        raise Failure(
            f"no encuentro la configuración en {path}\n"
            "  copia profiles.example.toml del repositorio a esa ruta, o usa --config"
        )
    with path.open("rb") as handle:
        data = tomllib.load(handle)

    links = data.get("links") or {}
    if not links:
        raise Failure("la configuración no declara [links]: sin el cableado no puedo deducir nada")
    for monitor_input in links.values():
        if str(monitor_input).lower() not in INPUT_CODES:
            valid = ", ".join(sorted(INPUT_CODES))
            raise Failure(f"entrada desconocida «{monitor_input}» en [links]; válidas: {valid}")

    profiles = data.get("profiles") or {}
    if not profiles:
        raise Failure("la configuración no declara ningún [profiles.<nombre>]")

    for name, profile in profiles.items():
        layout = str(profile.get("layout", "")).lower()
        if layout not in {"single", "pbp", "pip"}:
            raise Failure(f"perfil «{name}»: layout «{layout}» no soportado (single, pbp, pip)")
    return data


def resolve_plan(name: str, config: dict) -> Plan:
    profiles = config["profiles"]
    if name not in profiles:
        raise Failure(f"no existe el perfil «{name}»; disponibles: {', '.join(sorted(profiles))}")
    profile = profiles[name]
    links = {str(k): str(v).lower() for k, v in config["links"].items()}
    by_input = {monitor_input: output for output, monitor_input in links.items()}

    layout = str(profile["layout"]).lower()
    monitor_commands: list[tuple[str, str, str]] = []
    inputs: list[str] = []

    if layout == "single":
        input_name = str(profile.get("input", "")).lower()
        if input_name not in INPUT_CODES:
            raise Failure(f"perfil «{name}»: input «{input_name}» desconocido")
        outputs_involved = [by_input.get(input_name)]
        if not outputs_involved[0]:
            raise Failure(f"perfil «{name}»: ninguna salida declara la entrada «{input_name}» en [links]")
        monitor_commands = [
            ("kn", LAYOUT_CODES[("single", "none")], "pantalla completa"),
            ("xb", INPUT_CODES[input_name], f"entrada {input_name}"),
        ]
        inputs = [input_name]
        arrange = "single"

    elif layout == "pbp":
        arrange = str(profile.get("arrange", "vertical")).lower()
        if arrange == "vertical":
            first, second = profile.get("top"), profile.get("bottom")
        elif arrange == "horizontal":
            first, second = profile.get("left"), profile.get("right")
        else:
            raise Failure(f"perfil «{name}»: arrange «{arrange}» no válido (vertical, horizontal)")
        if not first or not second:
            keys = "top/bottom" if arrange == "vertical" else "left/right"
            raise Failure(f"perfil «{name}»: faltan las dos ventanas ({keys})")
        first, second = str(first).lower(), str(second).lower()
        for value in (first, second):
            if value not in INPUT_CODES:
                raise Failure(f"perfil «{name}»: entrada «{value}» desconocida")
        for value in (first, second):
            if not by_input.get(value):
                raise Failure(f"perfil «{name}»: ninguna salida declara la entrada «{value}» en [links]")
        monitor_commands = [
            ("kn", LAYOUT_CODES[("pbp", arrange)], f"PBP {arrange}"),
            ("xb", INPUT_CODES[first], f"ventana 1 = {first}"),
            ("xc", INPUT_CODES[second], f"ventana 2 = {second}"),
        ]
        inputs = [first, second]

    else:  # pip
        corner = str(profile.get("corner", "bottom-right")).lower()
        if ("pip", corner) not in LAYOUT_CODES:
            raise Failure(f"perfil «{name}»: corner «{corner}» no válido")
        base = str(profile.get("base", "")).lower()
        overlay = str(profile.get("overlay", "")).lower()
        size = str(profile.get("size", "medium")).lower()
        if size not in PIP_SIZES:
            raise Failure(f"perfil «{name}»: size «{size}» no válido (small, medium, large)")
        for value in (base, overlay):
            if value not in INPUT_CODES:
                raise Failure(f"perfil «{name}»: entrada «{value}» desconocida")
            if not by_input.get(value):
                raise Failure(f"perfil «{name}»: ninguna salida declara la entrada «{value}» en [links]")
        monitor_commands = [
            ("kn", LAYOUT_CODES[("pip", corner)], f"PIP {corner}"),
            ("xb", INPUT_CODES[base], f"base = {base}"),
            ("xc", INPUT_CODES[overlay], f"solapa = {overlay}"),
            ("kp", PIP_SIZES[size], f"tamaño {size}"),
        ]
        inputs = [base, overlay]
        arrange = corner
        return Plan(name, monitor_commands, inputs, [by_input[v] for v in inputs], arrange, size)

    return Plan(name, monitor_commands, inputs, [by_input[v] for v in inputs], arrange)


# --------------------------------------------------------------------------
# geometry
# --------------------------------------------------------------------------


DMS_PROFILE = Path.home() / ".config/niri/dms/outputs.kdl"


def declared_positions(path: Path | None = None) -> dict[str, tuple[int, int] | None]:
    """Positions declared by the desktop's own display configuration.

    Taken from DMS: it owns them and re-applies them. Reusing its values means
    we assert the same layout instead of leaving niri free to auto-place an
    output that overlapped — which is how a workspace ended up at x=5888.
    """
    target = path or DMS_PROFILE
    if not target.exists():
        return {}
    try:
        text = target.read_text()
    except OSError:
        return {}
    result: dict[str, tuple[int, int] | None] = {}
    for match in re.finditer(r'output "([^"]+)"\s*\{(.*?)\n\}', text, re.DOTALL):
        name, body = match.group(1), match.group(2)
        if re.search(r"^\s*off\s*$", body, re.MULTILINE):
            result[name] = None
            continue
        position = re.search(r"position\s+x=(-?\d+)\s+y=(-?\d+)", body)
        result[name] = (int(position.group(1)), int(position.group(2))) if position else None
    return result


# --------------------------------------------------------------------------
# desktop state
# --------------------------------------------------------------------------


def dms_session_path() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    return Path(base) / "dms" / "session.json"


def write_json_atomic(target: Path, data: dict) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        "w", dir=target.parent, prefix=f".{target.name}.", suffix=".tmp", delete=False
    )
    try:
        with handle as stream:
            json.dump(data, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(handle.name, target)
    except BaseException:
        Path(handle.name).unlink(missing_ok=True)
        raise


def read_dms_disabled(target: Path) -> dict[str, bool]:
    try:
        data = json.loads(target.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    settings = data.get("niriOutputSettings")
    if not isinstance(settings, dict):
        return {}
    return {
        output: bool((entry or {}).get("disabled"))
        for output, entry in settings.items()
        if isinstance(entry, dict)
    }


def set_dms_flags(data: dict, wanted: dict[str, bool]) -> bool:
    """Mark each output as disabled/enabled in the desktop's state payload.

    Returns True when something had to change. Unknown keys and every other
    setting are left exactly as they were: the file belongs to the desktop.
    """
    settings = data.get("niriOutputSettings")
    if not isinstance(settings, dict):
        settings = {}
        data["niriOutputSettings"] = settings
    changed = False
    for output, disabled in wanted.items():
        entry = settings.get(output)
        if not isinstance(entry, dict):
            entry = {}
            settings[output] = entry
        if entry.get("disabled") is disabled:
            continue
        entry["disabled"] = disabled
        changed = True
    return changed


def sync_dms_state(desired: Desired, path: Path | None = None) -> bool:
    """Persist the on/off decision where the desktop reads it.

    DMS re-applies its output configuration whenever the EDID churns, and it
    writes `off` only for an output its own settings mark as disabled. An output
    turned off with `niri msg output … off` alone is back on after that
    re-application, which is how the unused half of a layout reappeared.

    While the EDID is churning DMS saves this file repeatedly from memory and
    overwrites the value, so the write is retried with backoff until it is the
    value on disk. Returns False when there is nothing to persist: DMS is absent,
    its state is unreadable, or the value never survived. The caller reports that
    instead of claiming a durability it does not have.
    """
    target = path or dms_session_path()
    if not target.exists():
        return False
    wanted = {output: state is None for output, state in desired.items()}
    summary = ", ".join(f"{output} {'off' if disabled else 'on'}" for output, disabled in wanted.items())
    backoff = DMS_STATE_BACKOFF[: DMS_STATE_ATTEMPTS - 1]

    for attempt in range(1, DMS_STATE_ATTEMPTS + 1):
        try:
            data = json.loads(target.read_text())
        except (OSError, json.JSONDecodeError) as error:
            print(f"  dms: no puedo leer {target}: {error}")
            return False
        if not set_dms_flags(data, wanted):
            print(f"  dms: {summary}")
            return True
        try:
            write_json_atomic(target, data)
        except OSError as error:
            print(f"  dms: no puedo escribir {target}: {error}")
            return False
        if attempt > len(backoff):
            break
        time.sleep(backoff[attempt - 1])
        current = read_dms_disabled(target)
        if all(current.get(output) == disabled for output, disabled in wanted.items()):
            print(f"  dms: {summary}")
            return True
        print(f"  dms: el escritorio reescribió su estado, reintentando ({attempt}/{DMS_STATE_ATTEMPTS})")
    print(f"  dms: {target} revirtió el cambio; el apagado puede no sostenerse")
    return False


def build_desired(
    plan: Plan, config: dict, state: dict, pre_state: dict | None = None
) -> Desired:
    """Modes always; positions only when the configuration asks for them.

    Positions belong to the desktop's own display configuration (DMS writes them
    and re-applies them). Fighting that would make the layout oscillate, so by
    default the tool changes modes and on/off state and leaves positions alone.
    """
    modes = {}
    for output in plan.participants:
        mode = preferred_mode(output, state)
        if not mode:
            raise Failure(f"{output} no publica ningún modo utilizable")
        modes[output] = mode

    layout_config = config.get("layout", {})
    manage_positions = "origin" in layout_config
    positions_source = Path(layout_config.get("positions_from", str(DMS_PROFILE))).expanduser()
    declared = {} if manage_positions else declared_positions(positions_source)
    heights = [modes[o]["height"] for o in plan.participants]
    widths = [modes[o]["width"] for o in plan.participants]

    if manage_positions:
        origin = tuple(int(v) for v in layout_config["origin"])
    else:
        origin = None

    desired: Desired = {}

    def known(name: str) -> tuple[int, int] | None:
        """Where this output should sit, or None when nothing knows.

        The desktop's own configuration is the first source. An output it marks
        `off` has no position there, and neither does one that was disabled when
        the file was written, so the position the output had before the switch is
        the next source: without it niri would auto-place the output and could
        drop it past the visible edge.
        """
        if origin is not None:
            return origin
        declared_position = declared.get(name)
        if declared_position is not None:
            return declared_position
        previous = logical(name, pre_state) if pre_state else None
        return (previous["x"], previous["y"]) if previous else None

    if plan.arrange == "single":
        desired[plan.participants[0]] = (
            mode_string(modes[plan.participants[0]]),
            known(plan.participants[0]),
        )
        if len(plan.participants) > 1:
            # PIP overlay: the monitor composites it; the output just needs a signal.
            desired[plan.participants[1]] = (
                mode_string(modes[plan.participants[1]]),
                known(plan.participants[1]),
            )
    else:
        first, second = plan.participants
        first_position, second_position = known(first), known(second)
        if plan.arrange == "vertical":
            if first_position is None and second_position is not None:
                first_position = (second_position[0], second_position[1] - heights[0])
            elif second_position is None and first_position is not None:
                second_position = (first_position[0], first_position[1] + heights[0])
        else:  # horizontal
            if first_position is None and second_position is not None:
                first_position = (second_position[0] - widths[0], second_position[1])
            elif second_position is None and first_position is not None:
                second_position = (first_position[0] + widths[0], first_position[1])
        desired[first] = (mode_string(modes[first]), first_position)
        desired[second] = (mode_string(modes[second]), second_position)

    for output in config["links"]:
        if output not in desired:
            desired[output] = None
    return desired


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------


def check_staleness(plan: Plan) -> None:
    """Detect a window that kept the EDID of a previous layout and re-probe it."""
    state = outputs()
    if len(plan.participants) == 2:
        first, second = (preferred_mode(name, state) for name in plan.participants)
        if not first or not second:
            for name in plan.participants:
                force_reprobe(name)
            return
        if (first["width"], first["height"]) != (second["width"], second["height"]):
            print("  aviso: las dos ventanas no anuncian el mismo tamaño; re-sondeando")
            for name in plan.participants:
                force_reprobe(name)
            state = outputs()
            first, second = (preferred_mode(name, state) for name in plan.participants)
            if first and second and (first["width"], first["height"]) != (second["width"], second["height"]):
                print(
                    f"  aviso: {plan.participants[0]} anuncia {first['width']}x{first['height']} y "
                    f"{plan.participants[1]} anuncia {second['width']}x{second['height']}"
                )
        return

    mode = preferred_mode(plan.participants[0], state)
    if mode and mode["width"] >= 3000 and mode["height"] <= 1200:
        print(f"  aviso: {plan.participants[0]} sigue anunciando una media pantalla; re-sondeando")
        published = force_reprobe(plan.participants[0])
        mode = preferred_mode(plan.participants[0], outputs())
        if mode and mode["width"] >= 3000 and mode["height"] <= 1200:
            print(
                f"  aviso: {plan.participants[0]} anuncia {published[0]} tras re-sondear: "
                "el monitor no ha cambiado de disposición"
            )


def warn_about_link(plan: Plan, desired: dict) -> None:
    for output, target in desired.items():
        if target is None:
            continue
        mode, _ = target
        refresh = float(mode.split("@")[1])
        if refresh + 0.01 < HALF_MIN_REFRESH_MHZ / 1000:
            print(
                f"  aviso: {output} solo alcanza {refresh:.3f} Hz en este escenario "
                "(el hub USB-C topa en 4K30; la HDMI trasera da 4K60)"
            )


def run_profile(name: str, config: dict, dry_run: bool) -> int:
    plan = resolve_plan(name, config)
    print(f"perfil «{plan.name}»: {plan.arrange} con {', '.join(plan.inputs)}")
    pre_state = outputs()

    if dry_run:
        for command, data, what in plan.monitor:
            print(f"  [dry-run] monitor: {command} {SET_ID:02X} {data}  ({what})")
        try:
            desired = build_desired(plan, config, pre_state, pre_state)
        except Failure as error:
            print(f"  [dry-run] geometría no deducible desde el estado actual: {error}")
            print("  [dry-run] el modo real se conoce después de que el monitor cambie")
            return 0
        if plan.arrange == "single":
            print("  [dry-run] el modo real se relee tras el cambio (aquí aún está partido)")
        for output, target in desired.items():
            if target is None:
                print(f"  [dry-run] niri: {output} off")
            else:
                mode, position = target
                where = f" @ ({position[0]},{position[1]})" if position else " (posición según DMS)"
                print(f"  [dry-run] niri: {output} {mode}{where}")
        warn_about_link(plan, desired)
        return 0

    for command, data, what in plan.monitor:
        monitor(command, data, what)
    time.sleep(2.5)
    check_staleness(plan)
    desired = build_desired(plan, config, outputs(), pre_state)
    warn_about_link(plan, desired)
    layout_config = config.get("layout", {})
    converge(desired)
    # After the churn: while the EDID is moving, the desktop saves its own state
    # from memory and would overwrite this decision.
    if layout_config.get("sync_dms", True) and not sync_dms_state(desired):
        print(
            "  dms: no he podido fijar el estado de las salidas; "
            "la salida apagada depende solo de niri"
        )
    remember(plan.name)
    guard(desired, float(layout_config.get("guard_seconds", 20)))
    return 0


def list_profiles(config: dict) -> int:
    for name in sorted(config["profiles"]):
        profile = config["profiles"][name]
        layout = profile.get("layout")
        detail = ", ".join(f"{k}={v}" for k, v in profile.items() if k != "layout")
        print(f"{name:12} {layout:8} {detail}")
    return 0


def do_doctor(config: dict, dry_run: bool) -> int:
    name = recall()
    if not name:
        raise Failure("no sé qué perfil se aplicó la última vez; ejecuta un perfil y luego doctor")
    if name not in config["profiles"]:
        raise Failure(f"el último perfil «{name}» ya no existe en la configuración")
    plan = resolve_plan(name, config)
    print(f"doctor: revisando el escenario «{name}» ({plan.arrange} con {', '.join(plan.inputs)})")
    state = outputs()
    desired = build_desired(plan, config, state, state)
    if dry_run:
        for output, target in desired.items():
            if target is None:
                print(f"  [dry-run] niri: {output} off")
            else:
                mode, position = target
                where = f" @ ({position[0]},{position[1]})" if position else " (sin posición declarada)"
                print(f"  [dry-run] niri: {output} {mode}{where}")
        return 0
    if matches(desired):
        print("  todo coherente, nada que corregir")
    else:
        print("  desviación detectada, recolocando")
        converge(desired)
    if config.get("layout", {}).get("sync_dms", True):
        sync_dms_state(desired)
    guard(desired, float(config.get("layout", {}).get("guard_seconds", 20)))
    return 0


def show_status(_: dict) -> int:
    state = outputs()
    for name in sorted(state):
        entry = state[name]
        current = entry.get("logical") or {}
        mode = preferred_mode(name, state)
        if current:
            refresh = f" (preferido {mode_string(mode)})" if mode else ""
            print(
                f"{name:9} activa    {current['width']}x{current['height']} "
                f"@ ({current['x']},{current['y']}) scale {current['scale']}{refresh}"
            )
        else:
            print(f"{name:9} apagada")
    print("\nnota: el monitor no informa de su PBP ni de su entrada; esto describe el compositor.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Cambia el escenario del monitor LG. Los perfiles se leen de la configuración."
    )
    parser.add_argument("profile", help="nombre del perfil, o «list» / «status»")
    parser.add_argument("--config", help="ruta alternativa a profiles.toml")
    parser.add_argument("--dry-run", action="store_true", help="imprime los pasos sin tocar nada")
    args = parser.parse_args()

    try:
        path = config_path(args.config)
        config = load_config(path)
        print(f"config: {path}")
        if args.profile == "list":
            return list_profiles(config)
        if args.profile == "status":
            return show_status(config)
        if args.profile == "doctor":
            return do_doctor(config, args.dry_run)
        return run_profile(args.profile, config, args.dry_run)
    except Failure as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    except serial.SerialException as error:
        print(f"ERROR de puerto serie: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
