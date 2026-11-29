"""Resolve an installed font and check its Pango glyph coverage before rendering."""

import ctypes
import ctypes.util
import importlib
import os
from pathlib import Path
import subprocess
import sys

_PANGO_SCALE = 1024
_PROBE_FONT_SIZE_PT = 24


def select_font(available, supports, requested=None):
    """Select an installed font family covering required glyphs."""
    if requested:
        if requested not in available:
            raise ValueError("SCENE_FONT is not installed: " + requested)
        if not supports(requested):
            raise ValueError("SCENE_FONT has missing glyphs: " + requested)
        return requested
    preferred = ["PingFang SC", "Noto Sans CJK SC", "Microsoft YaHei", "WenQuanYi Zen Hei"]
    for family in dict.fromkeys(preferred + sorted(available)):
        if family in available and supports(family):
            return family
    raise ValueError("No installed font covers this scene. Set SCENE_FONT to a CJK font.")


def _has_symbols(lib, symbols):
    return all(hasattr(lib, sym) for sym in symbols)


def _manimpango_candidate_paths(name, manimpango_mod):
    if manimpango_mod is None:
        return []
    candidates = []
    seen = set()

    def _add(path_obj):
        resolved = str(path_obj)
        if resolved not in seen and Path(resolved).is_file():
            seen.add(resolved)
            candidates.append(resolved)

    if hasattr(manimpango_mod, "cmanimpango"):
        cmod = getattr(manimpango_mod, "cmanimpango")
    else:
        try:
            cmod = importlib.import_module("manimpango.cmanimpango")
        except Exception:
            cmod = None
    cmod_file = getattr(cmod, "__file__", None)
    if cmod_file:
        _add(cmod_file)

    pkg_file = getattr(manimpango_mod, "__file__", None)
    if pkg_file:
        pkg_dir = Path(pkg_file).resolve().parent
        lib_dirs = [
            pkg_dir / ".dylibs",
            pkg_dir / ".libs",
            pkg_dir.parent / "manimpango.libs",
            pkg_dir,
        ]
        prefixes = (f"lib{name}", name)
        for lib_dir in lib_dirs:
            if not lib_dir.is_dir():
                continue
            entries = sorted(
                p
                for p in lib_dir.iterdir()
                if p.is_file()
                and any(ext in p.name.lower() for ext in (".dylib", ".so", ".dll", ".pyd"))
            )
            for entry in entries:
                if entry.name.startswith(prefixes):
                    _add(entry)
            for entry in entries:
                _add(entry)
    return candidates


def _library(name, required_symbols=(), *, manimpango_mod=None):
    # 1. Prefer libraries statically linked into or bundled with manimpango wheels.
    for candidate in _manimpango_candidate_paths(name, manimpango_mod):
        try:
            lib = ctypes.CDLL(candidate)
        except OSError:
            continue
        if _has_symbols(lib, required_symbols):
            return lib

    # 2. Fall back to standard platform shared-library resolution.
    found = ctypes.util.find_library(name)
    if found:
        try:
            lib = ctypes.CDLL(found)
            if _has_symbols(lib, required_symbols):
                return lib
        except OSError:
            pass

    # 3. Fall back to pkg-config when available on the system.
    pkg_name = {"pango-1.0": "pango", "pangocairo-1.0": "pangocairo"}.get(name, name)
    try:
        directory = subprocess.check_output(
            ["pkg-config", "--variable=libdir", pkg_name],
            text=True,
            timeout=10,
            stderr=subprocess.DEVNULL,
        ).strip()
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        directory = ""

    if directory:
        suffixes = (".dylib",) if sys.platform == "darwin" else (".so", ".so.0")
        for suffix in suffixes:
            candidate = Path(directory) / ("lib" + name + suffix)
            if not candidate.is_file():
                continue
            try:
                lib = ctypes.CDLL(str(candidate))
            except OSError:
                continue
            if _has_symbols(lib, required_symbols):
                return lib

    raise RuntimeError(
        f"Could not locate Pango runtime library {name!r} "
        f"(required symbols: {', '.join(required_symbols) or 'none'}) via manimpango, "
        "system library paths, or pkg-config. Install Manim/manimpango or system Pango libraries."
    )


def _loaded_family_matches(requested_family, loaded_family):
    if not loaded_family:
        return False
    return loaded_family.strip().casefold() == requested_family.strip().casefold()


def scene_font(required):
    """Return an installed font family whose Pango font covers all non-space characters."""
    import manimpango

    pango_symbols = (
        "pango_font_map_create_context",
        "pango_font_description_new",
        "pango_font_description_set_family",
        "pango_font_description_set_size",
        "pango_font_description_get_family",
        "pango_font_description_free",
        "pango_context_load_font",
        "pango_font_describe",
        "pango_font_has_char",
    )
    cairo_symbols = ("pango_cairo_font_map_get_default",)
    gobject_symbols = ("g_object_unref",)

    pango = _library("pango-1.0", pango_symbols, manimpango_mod=manimpango)
    cairo = _library("pangocairo-1.0", cairo_symbols, manimpango_mod=manimpango)
    gobject = _library("gobject-2.0", gobject_symbols, manimpango_mod=manimpango)

    def bind(lib, name, result, *args):
        fn = getattr(lib, name)
        fn.restype, fn.argtypes = result, list(args)
        return fn

    ptr = ctypes.c_void_p
    font_map = bind(cairo, "pango_cairo_font_map_get_default", ptr)()
    context = bind(pango, "pango_font_map_create_context", ptr, ptr)(font_map)
    desc_new = bind(pango, "pango_font_description_new", ptr)
    desc_set_family = bind(pango, "pango_font_description_set_family", None, ptr, ctypes.c_char_p)
    desc_set_size = bind(pango, "pango_font_description_set_size", None, ptr, ctypes.c_int)
    desc_get_family = bind(pango, "pango_font_description_get_family", ctypes.c_char_p, ptr)
    desc_free = bind(pango, "pango_font_description_free", None, ptr)
    load = bind(pango, "pango_context_load_font", ptr, ptr, ptr)
    font_describe = bind(pango, "pango_font_describe", ptr, ptr)
    has = bind(pango, "pango_font_has_char", ctypes.c_int, ptr, ctypes.c_uint32)
    unref = bind(gobject, "g_object_unref", None, ptr)
    chars = {ord(c) for c in required if not c.isspace()}

    def supports(family):
        desc = desc_new()
        try:
            desc_set_family(desc, family.encode("utf-8"))
            desc_set_size(desc, _PROBE_FONT_SIZE_PT * _PANGO_SCALE)
            font = load(context, desc)
        finally:
            desc_free(desc)
        if not font:
            return False
        try:
            loaded_desc = font_describe(font)
            if not loaded_desc:
                return False
            try:
                raw_loaded_family = desc_get_family(loaded_desc)
            finally:
                desc_free(loaded_desc)
            loaded_family = (
                raw_loaded_family.decode("utf-8", errors="replace") if raw_loaded_family else ""
            )
            if not _loaded_family_matches(family, loaded_family):
                return False
            return all(has(font, code) for code in chars)
        finally:
            unref(font)

    try:
        return select_font(manimpango.list_fonts(), supports, os.environ.get("SCENE_FONT"))
    finally:
        unref(context)
