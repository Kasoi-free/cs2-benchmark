"""Compare the graphics presets hardcoded in the game with config.json.

The presets live in Game.dll (class Game.Settings.DefaultSettingsProvider).
This module reads the DLL, runs the small preset factory methods through a
minimal IL interpreter for the PC platform, and reports every difference
against the values in config.json. See PRESETS.md for the background.

Requires:  pip install dnfile dncil
"""
import argparse
import os
import re
import sys
from pathlib import Path

from .cli import load_config

try:
    import dnfile
    from dncil.cil.body import CilMethodBody
    from dncil.cil.body.reader import CilMethodBodyReaderBase
    from dncil.clr.token import Token
except ImportError:  # pragma: no cover - reported in main()
    dnfile = None
    CilMethodBodyReaderBase = object

SETTINGS_NS = "Game.Settings"
PROVIDER = "DefaultSettingsProvider"
GRAPHICS_SETTINGS = "GraphicsSettings"
PC_PLATFORM = 1  # Colossal.Platform.Windows

# config.json variant name -> game preset level name
VARIANT_LEVELS = {"HIGH": "High", "MEDIUM": "Medium", "LOW": "Low", "VERY LOW": "VeryLow"}
# Settings whose variants do not follow the default naming. None = custom, no game preset.
VARIANT_LEVEL_OVERRIDES = {
    "AntiAliasingQualitySettings": {"SMAA_HIGH": "High", "SMAA_LOW": "Medium", "FXAA": "Low", "CUSTOM": None},
    "FogQualitySettings": {"HIGH": "Low"},  # the only fog preset ("Enabled") is registered as Low
}
# Values in max_quality_values / non_tested_defaults that differ from the top preset on purpose.
INTENTIONAL = {
    ("AntiAliasingQualitySettings", "antiAliasingMethod"),  # max quality run uses TAA
    ("MotionBlurQualitySettings", "enabled"),  # motion blur is kept off
}
# Handled by the benchmark script outside of the settings list.
HANDLED_ELSEWHERE = {"DynamicResolutionScaleSettings"}


class CheckError(Exception):
    """The game code no longer has the shape this checker understands."""


class _Reader(CilMethodBodyReaderBase):
    def __init__(self, pe, row):
        self.pe = pe
        self.offset = pe.get_offset_from_rva(row.Rva)

    def read(self, n):
        data = self.pe.get_data(self.pe.get_rva_from_offset(self.offset), n)
        self.offset += n
        return data

    def tell(self):
        return self.offset

    def seek(self, offset):
        self.offset = offset
        return self.offset


class Assembly:
    """A loaded .NET assembly with the lookups the checker needs."""

    def __init__(self, path: Path, managed_dir: Path):
        self.path = path
        self.managed_dir = managed_dir
        self.pe = dnfile.dnPE(str(path))
        self.md = self.pe.net.mdtables
        self.method_owner = {}
        for td in self.md.TypeDef.rows:
            for m in td.MethodList:
                if m.row is not None:
                    self.method_owner[id(m.row)] = td
        self.enclosing = {}
        if self.md.NestedClass is not None:
            for n in self.md.NestedClass.rows:
                self.enclosing[id(n.NestedClass.row)] = n.EnclosingClass.row
        self.constants = {}
        for c in self.md.Constant.rows:
            if c.Parent.table is not None and c.Parent.table.name == "Field":
                raw = c.Value.value
                self.constants[id(c.Parent.row)] = int.from_bytes(raw[:8], "little", signed=True)
        self._others = {}

    def find_type(self, name: str, namespace: str | None = None, enclosing: str | None = None):
        for td in self.md.TypeDef.rows:
            if str(td.TypeName) != name:
                continue
            if namespace is not None and str(td.TypeNamespace or "") != namespace:
                continue
            if enclosing is not None:
                enc = self.enclosing.get(id(td))
                if enc is None or str(enc.TypeName) != enclosing:
                    continue
            return td
        return None

    def methods(self, td, name: str | None = None):
        return [m.row for m in td.MethodList if m.row is not None and (name is None or str(m.row.Name) == name)]

    def body(self, row):
        return CilMethodBody(_Reader(self.pe, row)).instructions

    def other(self, asm_name: str) -> "Assembly":
        if asm_name not in self._others:
            self._others[asm_name] = Assembly(self.managed_dir / f"{asm_name}.dll", self.managed_dir)
        return self._others[asm_name]

    def enum_values(self, table: int, rid: int) -> dict[int, str]:
        """Return {value: name} for the enum behind a TypeDef (2) or TypeRef (1) token."""
        if table == 2:
            td = self.md.TypeDef.rows[rid - 1]
            return {self.constants[id(f.row)]: str(f.row.Name)
                    for f in td.FieldList if f.row is not None and id(f.row) in self.constants}
        if table == 1:
            tr = self.md.TypeRef.rows[rid - 1]
            name, namespace, enclosing = str(tr.TypeName), str(tr.TypeNamespace or ""), None
            scope = tr.ResolutionScope
            while scope.table.name == "TypeRef":  # nested type: walk up to the assembly
                if enclosing is None:
                    enclosing = str(scope.row.TypeName)
                scope = scope.row.ResolutionScope
            if scope.table.name != "AssemblyRef":
                raise CheckError(f"cannot resolve enum {namespace}.{name}")
            asm = self.other(str(scope.row.Name))
            td = asm.find_type(name, None if enclosing else namespace, enclosing)
            if td is None:
                raise CheckError(f"enum {namespace}.{name} not found in {asm.path.name}")
            return asm.enum_values(2, asm.md.TypeDef.rows.index(td) + 1)
        raise CheckError(f"unsupported enum token table {table}")


def _read_compressed(buf: bytes, i: int) -> tuple[int, int]:
    b = buf[i]
    if b & 0x80 == 0:
        return b, i + 1
    if b & 0xC0 == 0x80:
        return ((b & 0x3F) << 8) | buf[i + 1], i + 2
    return ((b & 0x1F) << 24) | (buf[i + 1] << 16) | (buf[i + 2] << 8) | buf[i + 3], i + 4


def _read_type(buf: bytes, i: int):
    """Parse one type from a signature blob -> (kind, token | None, next index)."""
    t = buf[i]
    simple = {0x01: "void", 0x02: "bool", 0x08: "int", 0x0C: "float"}
    if t in simple:
        return simple[t], None, i + 1
    if t in (0x11, 0x12):  # VALUETYPE / CLASS + TypeDefOrRef coded index
        coded, j = _read_compressed(buf, i + 1)
        table = {0: 2, 1: 1, 2: 27}[coded & 3]
        return ("enum" if t == 0x11 else "class"), (table, coded >> 2), j
    raise CheckError(f"unsupported signature type {t:#x}")


def _signature(row):
    """-> (is_static, [param types]) where each type is (kind, token)."""
    buf = bytes(row.Signature.value)
    is_static = not buf[0] & 0x20
    count, i = _read_compressed(buf, 1)
    _, _, i = _read_type(buf, i)  # return type
    params = []
    for _ in range(count):
        kind, tok, i = _read_type(buf, i)
        params.append((kind, tok))
    return is_static, params


class Interpreter:
    """Runs the preset factory methods. Supports only the opcodes they use."""

    def __init__(self, asm: Assembly):
        self.asm = asm
        self.rows = asm.md.MethodDef.rows

    def _convert(self, value, kind, tok):
        if kind == "bool":
            return bool(value)
        if kind == "float":
            return round(float(value), 6)
        if kind == "enum":
            return self.asm.enum_values(*tok).get(value, value)
        return value

    def run(self, row, args: list):
        ins = self.asm.body(row)
        index = {x.offset: n for n, x in enumerate(ins)}
        stack, local = [], {}
        pc = 0
        for _ in range(100000):
            x = ins[pc]
            op, operand = x.opcode.name, x.operand
            pc += 1
            base = op[:-2] if op.endswith(".s") else op
            m = re.fullmatch(r"(ldarg|ldloc|stloc)\.(\d)", op)
            if m:
                kind, n = m.group(1), int(m.group(2))
                if kind == "ldarg":
                    stack.append(args[n])
                elif kind == "ldloc":
                    stack.append(local.get(n, 0))
                else:
                    local[n] = stack.pop()
            elif op.startswith("ldc.i4"):
                tail = op[7:]
                stack.append(-1 if tail == "m1" else int(tail) if tail.isdigit() else operand)
            elif op == "ldc.r4":
                stack.append(operand)
            elif op == "ldnull":
                stack.append(None)
            elif op == "dup":
                stack.append(stack[-1])
            elif op in ("sub", "and"):
                b, a = stack.pop(), stack.pop()
                stack.append(a - b if op == "sub" else a & b)
            elif base == "br":
                pc = index[operand]
            elif base in ("brtrue", "brfalse"):
                if bool(stack.pop()) == (base == "brtrue"):
                    pc = index[operand]
            elif base in ("beq", "bne.un", "ble", "blt", "bge", "bgt"):
                b, a = stack.pop(), stack.pop()
                taken = {"beq": a == b, "bne.un": a != b, "ble": a <= b,
                         "blt": a < b, "bge": a >= b, "bgt": a > b}[base]
                if taken:
                    pc = index[operand]
            elif op == "switch":
                v = stack.pop()
                if 0 <= v < len(operand):
                    pc = index[operand[v]]
            elif op == "ldsfld":
                name = str(self.asm.md.Field.rows[operand.rid - 1].Name)
                if name != "m_CurrentPlatform":
                    raise CheckError(f"unexpected static field {name}")
                stack.append(PC_PLATFORM)
            elif op == "newobj":
                owner = self.asm.method_owner[id(self.rows[operand.rid - 1])]
                stack.append({"@type": str(owner.TypeName)})
            elif op in ("call", "callvirt"):
                if not isinstance(operand, Token) or operand.table != 6:
                    raise CheckError(f"unexpected external call in {row.Name}")
                target = self.rows[operand.rid - 1]
                is_static, params = _signature(target)
                call_args = [stack.pop() for _ in params][::-1]
                name = str(target.Name)
                if is_static:
                    stack.append(self.run(target, call_args))
                elif name.startswith("set_") and len(params) == 1:
                    stack.pop()[name[4:]] = self._convert(call_args[0], *params[0])
                else:
                    raise CheckError(f"unexpected call to {name} in {row.Name}")
            elif op == "ret":
                return stack.pop() if stack else None
            else:
                raise CheckError(f"unsupported opcode '{op}' in {row.Name}")
        raise CheckError(f"{row.Name} did not terminate")


def read_game_presets(managed_dir: Path) -> dict:
    """Read all quality setting groups and their PC presets from Game.dll.

    Returns {type_name: {"fields": {name: zero_value}, "presets": {level_name: {...}},
                         "in_graphics_settings": bool}}.
    """
    asm = Assembly(managed_dir / "Game.dll", managed_dir)
    interp = Interpreter(asm)
    provider = asm.find_type(PROVIDER, SETTINGS_NS)
    if provider is None:
        raise CheckError(f"{SETTINGS_NS}.{PROVIDER} not found - presets have moved")
    factories = {id(r): r for r in asm.methods(provider) if re.fullmatch(r"Create\w+Defaults", str(r.Name))}
    if not factories:
        raise CheckError(f"no Create*Defaults methods in {PROVIDER}")
    rows = asm.md.MethodDef.rows

    groups = {}
    for td in asm.md.TypeDef.rows:
        if str(td.TypeNamespace or "") != SETTINGS_NS:
            continue
        cctor = asm.methods(td, ".cctor")
        if not cctor or not cctor[0].Rva or td is provider:
            continue
        # The static constructor registers presets:
        #   RegisterSetting(level, DefaultSettingsProvider.CreateXDefaults(level, platform))
        registrations, consts = [], []
        for x in asm.body(cctor[0]):
            op = x.opcode.name
            if op.startswith("ldc.i4"):
                tail = op[7:]
                consts.append(-1 if tail == "m1" else int(tail) if tail.isdigit() else x.operand)
            elif op == "call" and isinstance(x.operand, Token) and x.operand.table == 6 \
                    and id(rows[x.operand.rid - 1]) in factories:
                if len(consts) < 3:
                    raise CheckError(f"unexpected preset registration in {td.TypeName}")
                registrations.append((consts[-3], rows[x.operand.rid - 1], consts[-2], consts[-1]))
                consts = []
        if not registrations:
            continue

        # Level names come from the enum type of the factory's first parameter.
        _, params = _signature(registrations[0][1])
        level_names = asm.enum_values(*params[0][1])

        # Every property with a setter is a serialized field; unset ones keep the zero value.
        fields = {}
        for r in asm.methods(td):
            name = str(r.Name)
            if name.startswith("set_"):
                is_static, p = _signature(r)
                if not is_static and len(p) == 1:
                    fields[name[4:]] = interp._convert(0, *p[0])

        presets = {}
        for level, factory, level_arg, platform_arg in registrations:
            obj = interp.run(factory, [level_arg, platform_arg])
            if obj is None:
                continue
            obj.pop("@type", None)
            presets[level_names.get(level, str(level))] = {**fields, **obj}
        groups[str(td.TypeName)] = {"fields": fields, "presets": presets, "in_graphics_settings": False,
                                    "level_order": [level_names[k] for k in sorted(level_names)]}

    gs = asm.find_type(GRAPHICS_SETTINGS, SETTINGS_NS)
    if gs is None:
        raise CheckError(f"{SETTINGS_NS}.{GRAPHICS_SETTINGS} not found")
    for ctor in asm.methods(gs, ".ctor"):
        for x in asm.body(ctor):
            if x.opcode.name == "newobj" and isinstance(x.operand, Token) and x.operand.table == 6:
                owner = str(asm.method_owner[id(rows[x.operand.rid - 1])].TypeName)
                if owner in groups:
                    groups[owner]["in_graphics_settings"] = True
    return groups


def _same(a, b) -> bool:
    if isinstance(a, bool) or isinstance(b, bool) or isinstance(a, str) or isinstance(b, str):
        return a == b
    return abs(float(a) - float(b)) < 1e-4


def _diff(config_values: dict, game_values: dict, fields: dict, skip: set = frozenset()) -> list[str]:
    """Differences between one config dict and one game preset."""
    out = []
    for key, value in config_values.items():
        if key not in fields:
            out.append(f"'{key}' is in config but the game has no such field")
        elif key not in skip and not _same(value, game_values[key]):
            out.append(f"{key}: config = {value!r}, game = {game_values[key]!r}")
    for key in fields:
        if key not in config_values:
            out.append(f"'{key}' is missing in config (game = {game_values[key]!r})")
    return out


def _top_level(group: dict) -> str | None:
    for name in reversed(group["level_order"]):
        if name in group["presets"]:
            return name
    return None


def compare(config: dict, groups: dict) -> tuple[list[str], int]:
    """Build the report lines and count problems."""
    lines, problems = [], 0

    def problem(text: str, details: list[str] = ()):
        nonlocal problems
        problems += 1
        lines.append(f"[DIFF] {text}")
        lines.extend(f"         {d}" for d in details)

    covered = set(HANDLED_ELSEWHERE)
    for sd in config["settings"]:
        tname, title = sd["type"], sd["name"]
        covered.add(tname)
        group = groups.get(tname)
        if group is None:
            problem(f"{title}: type {tname} has no presets in the game any more")
            continue
        mapping = {**VARIANT_LEVELS, **VARIANT_LEVEL_OVERRIDES.get(tname, {})}
        matched, custom, used_levels, bad = [], [], set(), False
        for variant, values in sd["variants"].items():
            level = mapping.get(variant)
            if level is None or level not in group["presets"]:
                custom.append(variant)
                unknown = [k for k in values if k not in group["fields"]]
                if unknown:
                    bad = True
                    problem(f"{title} / {variant}: unknown fields {unknown}")
                continue
            used_levels.add(level)
            diffs = _diff(values, group["presets"][level], group["fields"])
            if diffs:
                bad = True
                problem(f"{title} / {variant} differs from game preset '{level}'", diffs)
            else:
                matched.append(variant)
        unknown = [k for k in sd.get("baseline", {}) if k not in group["fields"]]
        missing = [k for k in group["fields"] if k not in sd.get("baseline", {})]
        if unknown or missing:
            bad = True
            problem(f"{title} / baseline: unknown fields {unknown}, missing fields {missing}")
        new_levels = [lv for lv in group["presets"] if lv not in used_levels and lv != "Disabled"]
        if new_levels:
            bad = True
            problem(f"{title}: game presets without a config variant: {', '.join(new_levels)}")
        if not bad:
            note = f"  (custom, no game preset: {', '.join(custom)})" if custom else ""
            lines.append(f"[ OK ] {title}: {', '.join(matched)}{note}")

    for section in ("max_quality_values", "non_tested_defaults"):
        for tname, values in config.get(section, {}).items():
            covered.add(tname)
            group = groups.get(tname)
            if group is None:
                problem(f"{section} / {tname}: type has no presets in the game any more")
                continue
            top = _top_level(group)
            skip = {k for k in values if (tname, k) in INTENTIONAL}
            diffs = _diff(values, group["presets"][top], group["fields"], skip)
            if diffs:
                problem(f"{section} / {tname} differs from game preset '{top}'", diffs)
            else:
                lines.append(f"[ OK ] {section} / {tname}: matches '{top}'")

    for tname, group in groups.items():
        if tname in covered:
            continue
        levels = ", ".join(group["presets"])
        if group["in_graphics_settings"]:
            problem(f"new settings group {tname} (presets: {levels}) is not in config", [
                f"{lv}: {vals}" for lv, vals in group["presets"].items()])
        else:
            lines.append(f"[INFO] {tname} (presets: {levels}) exists in Game.dll but is not part of "
                         f"the graphics settings - nothing to test")
    return lines, problems


def default_managed_dir(config: dict) -> Path | None:
    exe = config.get("game_exe", "")
    if not exe:
        return None
    m = re.match(r"^([A-Za-z]):[\\/](.*)$", exe)
    if m and os.name != "nt":  # running under WSL: C:\x -> /mnt/c/x
        exe = f"/mnt/{m.group(1).lower()}/" + m.group(2).replace("\\", "/")
        return Path(exe).parent / "Cities2_Data" / "Managed"
    from pathlib import PureWindowsPath
    return Path(PureWindowsPath(exe).parent) / "Cities2_Data" / "Managed"


def main() -> int:
    parser = argparse.ArgumentParser(description="Compare game graphics presets with config.json")
    parser.add_argument("--config", type=Path, default=None, help="Path to config.json")
    parser.add_argument("--managed-dir", type=Path, default=None,
                        help="Path to Cities2_Data/Managed (default: derived from game_exe in config)")
    parser.add_argument("--dump", action="store_true", help="Print all presets found in the game")
    args = parser.parse_args()

    if dnfile is None:
        print("ERROR: this check needs two packages:  pip install dnfile dncil")
        return 2
    config = load_config(args.config)
    managed = args.managed_dir or default_managed_dir(config)
    if managed is None or not (managed / "Game.dll").exists():
        print(f"ERROR: Game.dll not found in {managed}. Use --managed-dir or fix game_exe in config.")
        return 2

    try:
        groups = read_game_presets(managed)
    except CheckError as e:
        print(f"ERROR: could not read presets from Game.dll: {e}")
        print("The game code changed shape; see PRESETS.md for how to inspect it by hand.")
        return 2

    if args.dump:
        for tname, group in groups.items():
            print(tname)
            for level, values in group["presets"].items():
                print(f"  {level}: {values}")
        print()

    lines, problems = compare(config, groups)
    print(f"Game.dll: {managed / 'Game.dll'}")
    print("\n".join(lines))
    print()
    if problems:
        print(f"{problems} difference(s) found - config.json needs a review.")
        return 1
    print("All presets in config.json match the game.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
