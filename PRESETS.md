# Where the graphics presets come from

`config.json` mirrors the game's own graphics presets (High / Medium / Low ...).
The game can change them in any update, so they have to be re-checked after each one.
Last verified against **1.7.0f1**.

## Quick check

```bash
pip install dnfile dncil
python check_presets.py            # compare the game with config.json
python check_presets.py --dump     # also print every preset found in the game
```

The game folder is taken from `game_exe` in `config.json` (override with `--managed-dir`).
The script works from Windows and from WSL. Exit code: `0` all match, `1` differences, `2` could not read the game files.

`[DIFF]` lines are the ones to act on: a changed value, a field that was added or removed,
a new preset level, or a whole new settings group.

## Where things are

| What | Where |
|------|-------|
| Settings the game actually uses | `%LOCALAPPDATA%Low\Colossal Order\Cities Skylines II\Settings.coc`, section `Graphics Settings` → `qualitySettings` |
| Installed game version | `version` file in the same folder (also `gameVersion` in `Benchmark.coc`) |
| Preset definitions | `<game>\Cities2_Data\Managed\Game.dll` |

`Settings.coc` only stores the *current* values of each settings group. The presets
themselves are not in any data file; they are hardcoded in `Game.dll`:

- **`Game.Settings.DefaultSettingsProvider`** has one method per settings group:
  `CreateShadowDefaults(level, platform)`, `CreateSSAODefaults(...)`, and so on. Each one is a
  `switch` over the level that builds the settings object, e.g.
  `new ShadowsQualitySettings { enabled = true, directionalShadowResolution = 4096, ... }`.
- **`Game.Settings.<Group>QualitySettings`** (one class per group, the same name as `@type` in
  `Settings.coc`). Its static constructor lists which levels exist:
  `RegisterSetting(Level.High, DefaultSettingsProvider.CreateShadowDefaults(Level.High, 0))`.
  Its properties are the field names found in `Settings.coc`.
- **`Game.Settings.GraphicsSettings`** constructor lists the groups that are really in use.
  A class that exists but is not created there (currently `ExtraQualitySettings`) never
  reaches `Settings.coc`.

## Reading the code by hand

Open `Game.dll` in a .NET decompiler (ILSpy, dnSpy, dotPeek; the game is a Mono build, so
the code is plain C#) and go to `Game.Settings.DefaultSettingsProvider`. Things to know:

- **Levels:** `Disabled = 0, VeryLow = 1, Low = 2, Medium = 3, High = 4`.
- **Platform branches:** several methods start with checks for platform `16` (PS5), `64`
  (Xbox Series X) and `128` (Xbox Series S). Those are console presets. The PC values are in
  the last / default branch. `ClampLevelForPlatform` changes the level on consoles only.
- **Fields a preset does not set** keep the zero value (`false`, `0`, first enum entry). For
  example the Medium volumetrics preset never sets `denoisingMode`, so it is `None`.
- **Enums** are written to `Settings.coc` by name (`"Half"`, `"MSAA8x"`, `"Trilinear"`). Most
  come from Unity: `Unity.RenderPipelines.HighDefinition.Runtime.dll`,
  `Unity.RenderPipelines.Core.Runtime.dll`, `UnityEngine.CoreModule.dll`.
- **Names in the options menu** differ for two groups. Anti-aliasing: `Low` = FXAA,
  `Medium` = Low SMAA, `High` = High SMAA. Fog: its single "Enabled" preset is level `Low`.

`check_presets.py` does the same thing automatically: it reads the DLL metadata, runs the
`Create*Defaults` methods for the PC platform and compares the result with `config.json`.

## What in config.json is not a game preset

These are our own values, so the checker only validates their field names:

- `baseline` of every setting (everything off / lowest).
- `VERY LOW` variants, except Level of Detail, which has a real Very Low preset.
- Anti-Aliasing `CUSTOM` (TAA) and TAA in `max_quality_values`.
- Motion blur being disabled in `non_tested_defaults`.

If the game renames a variant or the mapping above changes, update `VARIANT_LEVEL_OVERRIDES`
and `INTENTIONAL` at the top of `src/check_presets.py`.

## If the checker stops working

An `ERROR: could not read presets` message means the code in `Game.dll` changed shape
(a method moved, or it uses an instruction the small interpreter in `src/check_presets.py`
does not know). Inspect the DLL by hand as described above, then extend the script.
