#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Shadow of the Colossus (CUSA08809 EU 1.01 or CUSA08034 US 1.00) on PC: prepares the game image
and starts it.

    python sotc.py                      (or double-click SotC.bat)

Settings (environment variables, or sotc.ini beside this script as NAME=value lines):
    SOTC_GAME_DIR     the dumped game folder (the one with eboot.bin); default ../CUSA08809,
                      else ../CUSA08034
    SOTC_SYS_MODULES  folder with YOUR OWN console's decrypted libSceNgs2.sprx and
                      libSceUlt.sprx (shadPS4's user/sys_modules). Without it a built-in mixer plays the sound.
                      These files are Sony firmware: they are never distributed with the port.
    SOTC_USER_DIR     saves, shader/pipeline caches; default <data>/user
    SOTC_DATA_DIR     writable folder for sotc.ini, the prepared image (out/) and user/; default
                      this folder (the AppImage sets ~/.local/share/sotc-pc)
    SOTC_UPDATE_DIR   optional: the game update; by default <game>-UPDATE or <game>-patch next to
                      the dump (as shadPS4); its files take the place of the base game's
    SOTC_DLC_DIR      optional: the game's DLC (one folder per add-on with sce_sys/param.sfo,
                      or shadPS4's addcont folder holding CUSA08809 / CUSA08034); only DLC of the
                      game's own region is listed
    SOTC_MODES        optional, comma-separated: af16 (16x anisotropic filtering),
                      fps60 (removes the 30 FPS cap; experimental, vblank at 120 Hz),
                      fps60game (the game's own 60 FPS target, as the PS4 Pro Performance mode;
                      with SOTC_FPS_CAP=off)
                      hdr (HDR10 output and the game's HDR rendering; Windows HDR must be on)
    SOTC_RENDER_RES   optional: the game renders at WxH instead of 1920x1080 (e.g. 2560x1080 for
                      21:9, a wider view); the output follows its aspect; PS4 mode only.
                      window (with SOTC_OUTPUT_RES=window): the size of the game window, read by
                      bb-probe once it is open
    SOTC_CVARS        engine settings, NAME=VALUE separated by spaces (e.g. r_motionBlurEnable=0)
    BB_GAMEPAD        the gamepad to use (its name or part of it), when several are connected
    key.<input>=Keys, pad.<input>=buttons   remap the controls (README.md, Controles)
The image is prepared again only when the game, the modules or the scripts change.
Extra arguments go to bb-probe (bb-probe.exe on Windows). On Linux: ./sotc.sh after ./build.sh.
Run from a console, the session is also saved to <user>/last_run.log (the 4 before it as
last_run.1.log ... last_run.4.log; a crash's log is copied to <user>/crashes).
"""
import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import NoReturn

PORT = Path(__file__).resolve().parent
# Writable data (sotc.ini, out/, user/): the port's folder unless SOTC_DATA_DIR names another
# (packaged builds such as the AppImage, whose own folder is read-only).
DATA = Path(os.environ.get('SOTC_DATA_DIR') or PORT).resolve()
SCRIPTS = PORT / 'scripts'
SYS_MODULES = ('libSceUlt.sprx', 'libSceNgs2.sprx')


def fail(message) -> NoReturn:
    print(message, file=sys.stderr)
    sys.exit(1)


def load_ini():
    ini = DATA / 'sotc.ini'
    if ini.is_file():
        for line in ini.read_text(encoding='utf-8', errors='replace').splitlines():
            line = line.strip()
            if line and not line.startswith(('#', ';')) and '=' in line:
                name, value = line.split('=', 1)
                os.environ.setdefault(name.strip(), value.strip())


# sotc: the saved launcher settings (user/launcher_settings.json — written by the launcher GUI
# and by the in-game menu) are the source of truth on a start without the launcher (punktfunk,
# sotc.sh): every key customized away from the launcher's default is applied to the environment,
# the same selection the launcher itself makes at Play. Keys left at their default stay with the
# environment/sotc.ini (so sotc.sh's fps60 export still works until the frame rate is changed in
# the menu or launcher). The restart (runtime_restart: run.sh here, the recorded command on
# Windows) relaunches through this script and gets the same treatment.

LAUNCHER_DEFAULTS = {
    'af16': True, 'hdr': False, 'fps_mode': '30', 'fps_dynamic': True,
    'output_res': '1920x1080', 'upscaler': 'fsr1', 'dlss_mode': 'quality', 'dlss_sharpen': '0',
    'sharpness': '250', 'neo': False, 'fullscreen': False, 'present_mode': 'Mailbox',
    'language': '', 'textures': 'high', 'vram_use': 'normal',
    'grass_shadows': '2', 'grass_distance': '1', 'grass_height': '1', 'weed_distance': '1',
    'weed_height': '1', 'grass_fade': '1', 'grass_detail': '1',
    'button_icons': 'ps', 'show_fps': False, 'audio_channels': 'auto', 'audio_lfe': True,
    'sound_firmware': False, 'sys_modules': '', 'debug_menu': False, 'debug_watch': False,
    'dlss_compare': False, 'skip_logos': True, 'skip_film': False, 'fx_vignette': True,
    'fx_fog': True, 'fx_ssao': True, 'fx_motionblur': False,
}


def _is_wide(size):
    """True for a WxH wider than 16:9 by more than 2% (the launcher's is_wide)."""
    try:
        w, h = map(int, str(size).split('x'))
    except ValueError:
        return False
    return w * 9 > h * 16 * 1.02


def _render_size(output):
    """Output WxH as a render size on the launcher's RENDER_ALIGN grid (keep in sync with
    sotc_launcher_win.py render_size: 1600x900 renders at 1536x864, the upscaler fills)."""
    align, min_h = 8, 360
    try:
        w, h = map(int, str(output).split('x'))
    except ValueError:
        return str(output)
    if w % align == 0 and h % align == 0:
        return str(output)
    for rh in range(h - h % align, min_h - 1, -align):
        if rh * w % (h * align) == 0:
            return f'{rh * w // h}x{rh}'
    rh = max(min_h, h - h % align)
    return f'{rh * w // h}x{rh}'


def _dlss_render(output, mode):
    """Render height for a DLSS mode at output WxH (the launcher's dlss_render)."""
    factors = {'dlaa': 1.0, 'quality': 1.5, 'balanced': 1.724, 'performance': 2.0, 'ultra': 3.0}
    try:
        w, h = map(int, str(output).split('x'))
    except ValueError:
        return str(output)
    if mode == 'dlaa':
        return _render_size(output)
    target = h / factors.get(mode, 1.5)
    exact = [rh for rh in range(360, h + 1, 8) if rh * w % (h * 8) == 0 and abs(rh - target) <= target * 0.06]
    rh = min(exact, key=lambda value: abs(value - target)) if exact else max(360, round(target / 8) * 8)
    return f'{w * rh // h}x{rh}' if h else str(output)


def apply_saved_settings():
    settings_path = os.environ.get('SOTC_LAUNCHER_SETTINGS') or str(DATA / 'user' / 'launcher_settings.json')
    try:
        with open(settings_path, encoding='utf-8') as f:
            o = json.load(f)
    except (OSError, ValueError):
        return
    if not isinstance(o, dict):
        return

    def customized(key):
        return key in o and o[key] != LAUNCHER_DEFAULTS.get(key)

    def text(key, default=''):
        value = o.get(key)
        if value is None:
            return default
        return value if isinstance(value, str) else str(value).lower()

    def on(key):
        return o.get(key) is True

    env = os.environ
    modes = [m for m in env.get('SOTC_MODES', '').split(',') if m]

    def set_mode(add, name):
        if add and name not in modes:
            modes.append(name)
        if not add and name in modes:
            modes.remove(name)

    # Frame rate and the mode flags that ride SOTC_MODES. Incremental on purpose: whatever else
    # the inherited line carries (sotc.sh's fps60, the launcher's grassbuf) stays.
    if customized('fps_mode'):
        fps = text('fps_mode', '30')
        set_mode(fps != '30', 'fps60game')
        if fps == '30':
            env['SOTC_FPS_CAP'] = '30'
            env['SOTC_FPS_LIMIT'] = '0'
            env.pop('SOTC_FPS_DYNAMIC', None)
        else:
            env['SOTC_FPS_CAP'] = 'off'
            env['SOTC_FPS_LIMIT'] = '60' if fps == '60' else '0'
    if customized('af16'):
        set_mode(on('af16'), 'af16')
    if customized('hdr'):
        set_mode(on('hdr'), 'hdr')
    if any(customized(key) for key in ('fps_mode', 'af16', 'hdr')):
        env['SOTC_MODES'] = ','.join(modes)

    # Output size and PS4 Pro (off when the size is wider than 16:9), then the render size: only
    # the cases the launcher writes it for (DLSS/FSR 4, or a grid size in PS4 mode; otherwise it
    # is not set and the game renders at the output, so pop a stale derived one).
    output = text('output_res') if customized('output_res') else None
    if output:
        env['SOTC_OUTPUT_RES'] = output
    if customized('neo') or output:
        neo = on('neo') if customized('neo') else env.get('SOTC_NEO') == '1'
        if output and _is_wide(output):
            neo = False
        env['SOTC_NEO'] = '1' if neo else '0'
    if output or customized('upscaler') or customized('dlss_mode'):
        up = text('upscaler', 'fsr1')
        if customized('upscaler'):
            env['BB_FSR1'] = '1' if up in ('fsr1', 'dlss', 'fsr4') else '0'
            if up in ('dlss', 'fsr4'):
                env['SOTC_UPSCALER'] = up
            else:
                env.pop('SOTC_UPSCALER', None)
        out = output or env.get('SOTC_OUTPUT_RES', '1920x1080')
        if env.get('SOTC_NEO', '0') == '0':
            if up in ('dlss', 'fsr4'):
                env['SOTC_RENDER_RES'] = _dlss_render(out, text('dlss_mode', 'quality'))
            elif out not in ('1280x720', '1920x1080'):
                env['SOTC_RENDER_RES'] = _render_size(out)
            else:
                env.pop('SOTC_RENDER_RES', None)
        else:
            env.pop('SOTC_RENDER_RES', None)
    if customized('dlss_sharpen'):
        if text('upscaler', 'fsr1') in ('dlss', 'fsr4'):
            env['SOTC_DLSS_SHARPEN'] = text('dlss_sharpen', '0')
        else:
            env.pop('SOTC_DLSS_SHARPEN', None)

    # Textures: the fine mips switch, their level, and (Maximum) the sampled banks' linger. The
    # launcher's light-card level is kept when the inherited level matches that formula.
    if customized('textures'):
        textures = text('textures', 'high')
        if textures == 'off':
            for name in ('SOTC_LOD_LINGER', 'SOTC_LOD_FEEDBACK', 'SOTC_LOD_LEVEL'):
                env.pop(name, None)
        else:
            env['SOTC_LOD_LINGER'] = '1'
            env['SOTC_LOD_FEEDBACK'] = '1'
            light = '1' if textures == 'max' else '2'
            env['SOTC_LOD_LEVEL'] = light if env.get('SOTC_LOD_LEVEL') == light else ('0' if textures == 'max' else '1')
    if customized('vram_use'):
        gc, evict = {'low': ('50', '1024'), 'normal': ('60', '1536'),
                     'high': ('75', '4096'), 'max': ('85', '0')}[text('vram_use', 'normal')]
        env['SOTC_VRAM_GC_PERCENT'] = gc
        env['SOTC_ARENA_EVICT_MB'] = evict
    grass_keys = ('grass_distance', 'grass_height', 'weed_distance', 'weed_height', 'grass_detail')
    if any(customized(key) for key in grass_keys):
        env['SOTC_GRASS'] = ' '.join(text(key, '1') for key in grass_keys)

    # Engine cvars: added or removed from the inherited SOTC_CVARS (extra cvars of the launch and
    # of sotc.ini stay). The effects add theirs when off (the launcher's EFFECTS); skip_logos and
    # skip_film add theirs when on (the launcher's positive flags).
    cvar_off = {'fx_vignette': ('r_vignetteOverrideEnable=1', 'r_vignetteEnable=0'),
                'fx_fog': ('fog_enable=0',), 'fx_ssao': ('AO_Mode=0',),
                'fx_motionblur': ('r_motionBlurEnable=0',)}
    cvar_on = {'skip_logos': ('skipSplash=1',), 'skip_film': ('nointro',)}
    cascade_names = tuple(f'r_virtualGeometryNumShadowCascades{suffix}'.split('=')[0]
                          for suffix in ('', '_BasePS4', '_Perf', '_Cinematic'))
    tokens = env.get('SOTC_CVARS', '').split()
    touched_cvars = False

    def drop(*names):
        nonlocal tokens
        tokens = [t for t in tokens if t.split('=', 1)[0] not in names]

    for key, offs in cvar_off.items():
        if customized(key):
            drop(*(name.split('=')[0] for name in offs))
            if not on(key):
                tokens.extend(offs)
            touched_cvars = True
    for key, on_tokens in cvar_on.items():
        if customized(key):
            drop(*(token.split('=')[0] for token in on_tokens))
            if on(key):
                tokens.extend(on_tokens)
            touched_cvars = True
    if customized('grass_shadows'):
        drop(*cascade_names)
        shadows = text('grass_shadows', '2')
        if shadows in ('3', '4'):
            tokens += [f'r_virtualGeometryNumShadowCascades{suffix}={shadows}'
                       for suffix in ('', '_BasePS4', '_Perf', '_Cinematic')]
        touched_cvars = True
    if customized('grass_fade'):
        drop('r_virtualGeometryFadeMultiplier')
        fade = text('grass_fade', '1')
        if fade in ('0.5', '0.75', '2', '3'):
            tokens.append(f'r_virtualGeometryFadeMultiplier={fade}')
        touched_cvars = True
    if touched_cvars:
        if tokens:
            env['SOTC_CVARS'] = ' '.join(tokens)
        else:
            env.pop('SOTC_CVARS', None)

    # Simple one-to-one keys.
    if customized('fullscreen'):
        env['BB_FULLSCREEN'] = '1' if on('fullscreen') else '0'
    if customized('present_mode'):
        env['BB_PRESENT_MODE'] = text('present_mode')
    if customized('language'):
        language = text('language')
        if language:
            env['BB_LANGUAGE'] = language
        else:
            env.pop('BB_LANGUAGE', None)
    if customized('sharpness'):
        sharpness = text('sharpness', '250')
        if sharpness == 'off':
            env['BB_RCAS'] = '0'
            env.pop('BB_RCAS_ATTENUATION', None)
        else:
            env['BB_RCAS'] = '1'
            env['BB_RCAS_ATTENUATION'] = sharpness
    if customized('audio_channels'):
        channels = text('audio_channels', 'auto')
        if channels in ('2', '6', '8'):
            env['SOTC_AUDIO_CHANNELS'] = channels
        else:
            env.pop('SOTC_AUDIO_CHANNELS', None)
    if customized('audio_lfe'):
        if not on('audio_lfe'):
            env['SOTC_AUDIO_LFE'] = '0'
        else:
            env.pop('SOTC_AUDIO_LFE', None)
    if customized('show_fps'):
        env['SOTC_FPS'] = '1'
    else:
        env.pop('SOTC_FPS', None)
    for key, name in (('debug_menu', 'SOTC_DEBUG_MENU'), ('debug_watch', 'SOTC_POOL_WATCH'),
                      ('dlss_compare', 'SOTC_DLSS_COMPARE')):
        if customized(key):
            if on(key):
                env[name] = '1'
            else:
                env.pop(name, None)
    if customized('sound_firmware'):
        sys_modules = text('sys_modules')
        if on('sound_firmware') and sys_modules:
            env['SOTC_SYS_MODULES'] = sys_modules
        else:
            env['SOTC_SYS_MODULES'] = ''  # empty, not unset: beats a SOTC_SYS_MODULES line of sotc.ini
    if customized('button_icons'):
        glyphs = PORT / 'glyphs' / 'xbox'
        if text('button_icons') == 'xbox' and glyphs.is_dir():
            env['SOTC_TEX_REPLACE'] = str(glyphs)
        else:
            env.pop('SOTC_TEX_REPLACE', None)


def no_console():
    """Started without a console (the launcher): console programs must not open their own."""
    if os.name != 'nt':
        return 0
    import ctypes
    return 0 if ctypes.windll.kernel32.GetConsoleWindow() else subprocess.CREATE_NO_WINDOW


def find_probe():
    name = 'bb-probe.exe' if os.name == 'nt' else 'bb-probe'
    for candidate in (PORT / 'bin' / name, PORT / 'out' / name):
        if candidate.is_file():
            return candidate
    fail(f'{name} not found: build it with build.sh (MSYS2 CLANG64 on Windows) or use a packaged build.')


def run_script(name, *args):
    # Inside the packaged SotC.exe (PyInstaller) the executable runs the scripts itself.
    script = ['--script'] if getattr(sys, 'frozen', False) else []
    result = subprocess.run([sys.executable, *script, str(SCRIPTS / name), *map(str, args)], stdin=subprocess.DEVNULL,
                            creationflags=no_console())
    if result.returncode:
        sys.exit(result.returncode)


def fingerprint(game, modules):
    """Inputs of the prepared image: eboot, bundled modules, the user's modules, the scripts."""
    digest = hashlib.sha256()
    files = [game / 'eboot.bin', *sorted((game / 'sce_module').glob('*.prx')), *modules,
             *sorted(SCRIPTS.glob('*.py'))]
    for path in files:
        stat = path.stat()
        digest.update(f'{path.resolve()}|{stat.st_size}|{stat.st_mtime_ns}\n'.encode())
    return digest.hexdigest()


def game_update(game):
    """The game update next to the dump, as shadPS4 uses it (<game>-UPDATE or <game>-patch), or
    SOTC_UPDATE_DIR; None without one."""
    named = os.environ.get('SOTC_UPDATE_DIR')
    if named:
        return Path(named).resolve()
    for suffix in ('-UPDATE', '-patch'):
        folder = game.with_name(game.name + suffix)
        if folder.is_dir():
            return folder
    return None


def merged_source(game, update, out):
    """The files the image is prepared from when an update is present: its eboot.bin, the base
    modules with the update's on top, its param.sfo (out/app-update, refreshed when they change)."""
    merged = out / 'app-update'
    pairs = [(update / 'eboot.bin', merged / 'eboot.bin')]
    for folder in (game / 'sce_module', update / 'sce_module'):
        if folder.is_dir():
            pairs += [(p, merged / 'sce_module' / p.name) for p in folder.iterdir() if p.is_file()]
    for folder in (game / 'sce_sys', update / 'sce_sys'):
        if (folder / 'param.sfo').is_file():
            pairs.append((folder / 'param.sfo', merged / 'sce_sys' / 'param.sfo'))
    for source, target in pairs:
        stat = source.stat()
        current = target.stat() if target.is_file() else None
        if not current or current.st_size != stat.st_size or current.st_mtime_ns != stat.st_mtime_ns:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
    return merged


def main():
    load_ini()
    apply_saved_settings()
    env = os.environ
    DATA.mkdir(parents=True, exist_ok=True)
    os.chdir(DATA)
    out = DATA / 'out'
    out.mkdir(exist_ok=True)
    # The EU dump (CUSA08809) next to the port, else the US one (CUSA08034).
    default = next((PORT.parent / g for g in ('CUSA08809', 'CUSA08034') if (PORT.parent / g / 'eboot.bin').is_file()),
                   PORT.parent / 'CUSA08809')
    game = Path(env.get('SOTC_GAME_DIR', default)).resolve()
    if not (game / 'eboot.bin').is_file():
        fail(f'No eboot.bin in {game}: set SOTC_GAME_DIR (environment or sotc.ini) to the CUSA08809 (EU) '
             'or CUSA08034 (US) dump.')

    modules = []
    sys_modules = env.get('SOTC_SYS_MODULES')
    if sys_modules:
        modules = [Path(sys_modules) / name for name in SYS_MODULES]
        missing = [m.name for m in modules if not m.is_file()]
        if missing:
            print(f'SOTC_SYS_MODULES: {", ".join(missing)} not found in {sys_modules}; the built-in mixer plays the sound', file=sys.stderr)
            modules = []
    else:
        print('SOTC_SYS_MODULES not set: the built-in mixer plays the sound (see sotc.py)', file=sys.stderr)

    # A complete update (shadPS4's <game>-UPDATE): the image comes from its eboot, and its files
    # take the place of the base game's while the game runs (src/runtime_file.c).
    update = game_update(game)
    for folder in (game, update):
        if folder and (folder / 'eboot.bin').is_file() and (folder / 'eboot.bin').stat().st_size == 0:
            fail(f'{folder / "eboot.bin"} is empty (0 bytes): the copy was interrupted. Copy the file again.')
    source = game
    if update:
        print(f'Game update: {update}')
        env['SOTC_UPDATE_DIR'] = str(update)
        if (update / 'eboot.bin').is_file():
            source = merged_source(game, update, out)
    stamp = out / 'prepared.txt'
    wanted = fingerprint(source, modules)
    images = [out / name for name in ('boot-linked.bin', 'content.bin', 'sotc-cpu.bin')]
    if not stamp.is_file() or stamp.read_text().strip() != wanted or not all(p.is_file() for p in images):
        print('Preparing the game image...')
        run_script('prepare.py', source, '--out', out)
        link = ['link_modules.py', source, '--out', out]
        if modules:
            link += ['--sys-modules', modules[0].parent]
        run_script(*link)
        run_script('content_profile.py', source, '--out', out)
        run_script('sotc_cpu.py', source, '--out', out)
        stamp.write_text(wanted + '\n')

    modes = env.get('SOTC_MODES', '')
    cvars = env.get('SOTC_CVARS')
    if cvars is None:
        # Without the launcher: the culling settings of Pink-shadPS4 (same image, fewer GPU waits).
        cvars = 'doIndexBufferCulling=0 doSunShadowIndexBufferCulling=0'
    if env.get('SOTC_NOTE'):
        print(f"sotc: {env['SOTC_NOTE']}", file=sys.stderr)
    render = env.get('SOTC_RENDER_RES', '').strip()
    if render == '1920x1080':
        # A 16:9 output above 1080p renders at 1080p as before: no patches, no extra memory.
        render = ''
    if render:
        env['SOTC_RENDER_RES'] = render  # the GPU library reads it (bilinear 2D art above 1080p)
    else:
        env.pop('SOTC_RENDER_RES', None)
    run_script('sotc_modes.py', source, '--out', out, '--modes', modes, '--cvars', cvars,
               *(['--render', render] if render else []))
    if render and render != 'window':
        # The output keeps the render size's aspect (a 16:9 output would stretch a 21:9 image).
        try:
            rw, rh = map(int, render.split('x'))
            ow, oh = map(int, env.get('SOTC_OUTPUT_RES', '').split('x'))
            same_aspect = abs(ow * rh - oh * rw) <= oh * rw // 100
        except ValueError:
            same_aspect = False
        if not same_aspect:
            env['SOTC_OUTPUT_RES'] = render
        # Larger render targets: the game's heaps take what direct memory there is (run.sh).
        env.setdefault('BB_DMEM_MB', '9152')
    # The game's direct memory allocator (a 64 KiB page bitmap over all of it) filled up and read
    # past the bitmap (guest offset 0x1a371, read of -1): in PS4 Pro mode with 5696 MiB when a save
    # loaded, and in PS4 mode with 5056 MiB on loading the last colossus' area (user logs, 19
    # Oct; high quality textures keep more fine mips resident than on a PS4). Every mode gets the
    # 9152 MiB the wide render sizes already used.
    env.setdefault('BB_DMEM_MB', '9152')
    # The game waits for vblanks: at 60 Hz an uncapped frame (fps60, or F7 in game) still rounds
    # up to 30 FPS. With the cap, 120 Hz only shows a late frame sooner (and SOTC_FPS_LIMIT counts
    # in 120 Hz vblanks).
    env.setdefault('BB_VBLANK_HZ', '120')
    if 'hdr' in modes.lower():
        # HDR10 swapchain (Rec.2020 PQ, when Windows HDR is on); the game then offers HDR too.
        env.setdefault('BB_HDR', '1')

    probe = find_probe()
    # Development builds run from the MSYS2 tree: its CLANG64 DLLs (SDL3, FFmpeg, ...).
    if os.name == 'nt' and not (probe.parent / 'SDL3.dll').is_file():
        clang64 = Path(env.get('MSYS2_ROOT', r'C:\msys64')) / 'clang64' / 'bin'
        if clang64.is_dir():
            env['PATH'] = f'{clang64}{os.pathsep}{env.get("PATH", "")}'
    user = Path(env.get('SOTC_USER_DIR', DATA / 'user')).resolve()
    user.mkdir(parents=True, exist_ok=True)
    env.setdefault('BB_GPU_USER_DIR', str(user))
    # Controls: key.<input>= / pad.<input>= lines of sotc.ini remap keys and buttons (src/runtime_pad.c).
    env.setdefault('BB_CONFIG', str(DATA / 'sotc.ini'))
    # sotc: the in-game menu's settings store (bbport_overlay.cpp reads and writes it). The launcher
    # sets this itself; a CLI start (sotc.sh) gets the same file the launcher uses, so menu changes
    # persist without it (and apply_saved_settings reads the saved choices from it on every start).
    env.setdefault('SOTC_LAUNCHER_SETTINGS', str(DATA / 'user' / 'launcher_settings.json'))
    command = [str(probe), str(out / 'boot-linked.bin'), '--content-profile', str(out / 'content.bin'),
               '--sotc-cpu', str(out / 'sotc-cpu.bin'), '--patches', str(out / 'patches.bin'),
               *(['--sotc-cmdline', str(out / 'cmdline.bin')] if (out / 'cmdline.bin').is_file() else []),
               '--app0', str(game), '--user', str(user),
               # The Linux loader has a development watchdog (10 s by default) that ends the
               # process with a stack dump; the game runs without it (BB_TIMEOUT=n for debugging).
               *(['--timeout', env.get('BB_TIMEOUT', '0')] if os.name != 'nt' else []),
               *sys.argv[1:]]
    # SOTC_WRAP: a JSON list put in front of the game, e.g. RenderDoc
    # ["C:/Program Files/RenderDoc/renderdoccmd.exe", "capture", "-w", "-c", "<file>"]; F12 then
    # captures the frame (SOTC_RDOC_SUBMITS submissions).
    if env.get('SOTC_WRAP'):
        import json
        try:
            command = json.loads(env['SOTC_WRAP']) + command
        except ValueError as error:
            fail(f'SOTC_WRAP is not a JSON list: {error}')
    # In a console the session also goes to user/last_run.log (as the launcher does; the launcher
    # reads this script's output into its own log, so a pipe means it is not written here).
    if not sys.stdout.isatty():
        def play():
            try:
                return subprocess.run(command, stdin=subprocess.DEVNULL, creationflags=no_console()).returncode
            except OSError as error:
                fail(f'Could not start {command[0]}: {error}')
        return with_range_retries(env, play)
    with open_session_log(user) as log:
        def play_logged():
            game = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT)
            assert game.stdout is not None  # stdout=PIPE above: the session log always has it
            code = -1  # the finally always assigns; only a wait() failure would leave this
            try:
                for line in game.stdout:
                    sys.stdout.buffer.write(line)
                    sys.stdout.buffer.flush()
                    log.write(line)
            finally:
                code = game.wait()
            return code
        code = with_range_retries(env, play_logged)
    keep_crash_log(user, code)
    return code


RANGE_BUSY_EXIT = 87  # src/runtime_memory.c: the guest's address range was taken at start
RANGE_RETRIES = 10


def with_range_retries(env, play):
    """Runs play() and starts it again while the game reports its address range taken (error 487,
    issue #110). What sits there usually differs per process, so a new start gets through."""
    code = -1  # RANGE_RETRIES >= 1: the loop always assigns; only a zero-retries value leaves this
    for attempt in range(RANGE_RETRIES):
        env['SOTC_RANGE_RETRY'] = str(attempt)
        code = play()
        if code != RANGE_BUSY_EXIT:
            return code
        print(f'sotc: address range taken, starting again ({attempt + 1}/{RANGE_RETRIES})', flush=True)
        time.sleep(0.5)
    print('sotc: the address range stayed taken. The lines above name what sits there; closing '
          'overlays and hooking tools (recording, RGB, tuning, antivirus exceptions) should free it.',
          flush=True)
    return code


LOGS_KEPT = 5        # last_run.log and last_run.1.log ... last_run.4.log
CRASH_LOGS_KEPT = 20


def open_session_log(user):
    """A fresh user/last_run.log; the previous sessions' logs move to last_run.1.log (the one
    before) ... last_run.4.log. Same files as the launcher (launcher/sotc_launcher_win.py)."""
    for i in range(LOGS_KEPT - 1, 0, -1):
        older = user / ('last_run.log' if i == 1 else f'last_run.{i - 1}.log')
        if older.is_file():
            with contextlib.suppress(OSError):
                os.replace(older, user / f'last_run.{i}.log')
    try:
        return open(user / 'last_run.log', 'wb', buffering=0)
    except OSError as error:
        fail(f'Cannot write the session log to {user / "last_run.log"}: {error}')


def keep_crash_log(user, code):
    """After a session that ended with an error code, copies its log to
    user/crashes/<date>_<time>_<code>.log (the last 20, and the last 5 minidumps, are kept)."""
    if code == 0:
        return
    import time
    crashes = user / 'crashes'
    try:
        crashes.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime('%Y-%m-%d_%H-%M-%S')
        shutil.copy2(user / 'last_run.log', crashes / f'{stamp}_{code & 0xffffffff:#x}.log')
        for old in sorted(crashes.glob('*.log'))[:-CRASH_LOGS_KEPT]:
            old.unlink()
        for old in sorted(crashes.glob('*.dmp'))[:-5]:
            old.unlink()
    except OSError:
        pass


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
