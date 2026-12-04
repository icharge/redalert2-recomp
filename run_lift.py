#!/usr/bin/env python3
"""Red Alert 2: Yuri's Revenge lift driver: work/functions.json -> src/recomp/gen/.

Drives pcrecomp's shared `tools/lift/generate.py` + `lift32`, the same shape
as The Movies' and Force Commander's run_lift.py (docs/architecture.md):

* **Closure-limited lifting** (`generate.closure`). Lift the call-graph closure
  from the OEP and give every other catalogued function a stub that aborts
  naming itself, so a run says exactly what to lift next. Bring-up uses --all
  (gamemd.exe is ~1M instructions, which compiles in minutes); the closure is
  there for bisecting a bad lift.
* **Extents by walking the branches** (`generate.true_extent`), capped by
  reach rather than the catalog's clamp; its docstring has why.

Every vtable slot RTTI names is injected as an entry (work/rtti_seeds.json):
MSVC's vtordisp adjustor thunks are reachable only through a vtable, so no
disassembler pass names them, and an unresolved slot answers eax = 0.

    py -3 run_lift.py                      # OEP closure, 3000 functions
    py -3 run_lift.py --max 20000
    py -3 run_lift.py --roots 0x007CD80F,0x004A1C30
    py -3 run_lift.py --virtual --max 60000   # plus every vtable method
    py -3 run_lift.py --all
"""
import argparse
import hashlib
import json
import os
import re
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
# PCRECOMP picks another toolkit checkout, the same knob CMakeLists.txt has:
# the lifter and the runtime header must come from the same tree.
# Else ../pcrecomp, or ../tools where older setups put it.
_KIT = os.path.join(_HERE, '..', 'pcrecomp')
if not os.path.isdir(_KIT) and os.path.isdir(os.path.join(_HERE, '..', 'tools', 'runtime')):
    _KIT = os.path.join(_HERE, '..', 'tools')
_TOOLS = os.path.join(os.environ.get('PCRECOMP', _KIT), 'tools')
sys.path.insert(0, os.path.join(_TOOLS, 'lift'))
sys.path.insert(0, os.path.join(_TOOLS, 'pe'))
sys.path.insert(0, os.path.join(_HERE, 'tools'))

from capstone import Cs, CS_ARCH_X86, CS_MODE_32          # noqa: E402
from generate import (EXTENT_REACH, closure, find_splits, true_extent,  # noqa: E402
                      linear_disassemble_function, lift_function_linear, write_chunk)
from lift32 import Lifter                                  # noqa: E402
from pe_analyze import analyze_pe, build_iat_map           # noqa: E402
import names_ledger                                        # noqa: E402

EXE = os.path.join(_HERE, 'game', 'gamemd.exe')
CATALOG = os.path.join(_HERE, 'work', 'functions.json')
SEEDS = os.path.join(_HERE, 'work', 'rtti_seeds.json')
OUT = os.path.join(_HERE, 'src', 'recomp', 'gen')
STATS = os.path.join(_HERE, 'work', 'lift_stats.json')

# Entries the catalog does not find, so a clean checkout lifts them too
# (docs/bringup.md 1 and 11). The CRT's static constructors are reachable only
# through the _initterm table; two window procedures are named only by a
# `mov reg, imm` behind a jump table. An unresolved ICALL answers eax = 0 and
# carries on, so a missing one shows up far from its cause.
RUN_SEEDS = [
    # static constructors
    0x0040FF90, 0x00410010, 0x0045B110, 0x004F4100, 0x005394C0, 0x0055F760,
    0x006A4AF0, 0x006E88B0, 0x006F2A50, 0x0071B740, 0x00747090, 0x0076F700,
    0x00777380,
    # window procedures (skirmish setup and its sub-dialogs)
    0x006163A0, 0x00618D40,
]

# Functions whose body is the host's instead of the lift: the host defines
# ra2_hook_<name>(void) and it runs like an import shim (arguments from
# g_esp, pops its own return address). src/runtime/host.c.
HOOKS = {
    # The debug printf. Compiled out of the retail build (a bare `ret`), so
    # the host gives it a body: --debuglog prints the game's own log, which
    # says what init is doing at a fraction of --argtrace's cost.
    0x004068E0: 'debuglog',
}

# ---- remaster patches: C emitted after one instruction ---------------------
# The lift stays faithful; a patch is a line of C added after an instruction
# the game repo names, for a fix the original game cannot have. The --original
# oracle runs the shipping code unpatched, so it remains the reference.

SIDEBAR_ROWS_MAX = 30


def dropdown_frame_patches(code, cs):
    """Copy the custom dropdown's two-pixel frame with its client image.

    ComboDropWin paints into AlternateSurface, including a frame two pixels
    outside its client rectangle. Its last copy to PrimarySurface covers only
    the client. Windows later repaints the parent and copies the missing edges;
    a host that paints just the invalid child leaves them offscreen (W4.17).
    Expand both copy rectangles so this paint publishes everything it drew.

    Find the final virtual Copy, the Primary/Alternate Unlock pair, and the
    trailing ValidateRect. The same sequence occurs once in each shipping exe
    (YR 0x0060E0A0, RA2 0x005EB880); the globals differ between the games.
    """
    pattern = re.compile(
        rb'\xff\x50\x08\x8b\x0d(.{4})\x8b\x01\xff\x50\x60'
        rb'\x8b\x0d(.{4})\x8b\x11\xff\x52\x60\x8b\x84\x24', re.S)
    out = {}
    for match in pattern.finditer(code):
        at = match.start()
        # lea edx,[esp+dst]; push edx immediately before Copy, followed by
        # mov eax,[esp+hwnd]; push 0; push eax; call [ValidateRect].
        if (code[at - 5:at - 2] != b'\x8d\x54\x24' or code[at - 1:at] != b'\x52'
                or code[match.end() + 4:match.end() + 9] != b'\x6a\x00\x50\xff\x15'
                or match[1] == match[2]):
            continue
        out[cs + at - 1] = (
            '{ uint32_t dst = MEM32(esp), src = MEM32(esp + 8); '
            'MEM32(dst) -= 2; MEM32(dst + 4) -= 2; '
            'MEM32(dst + 8) += 4; MEM32(dst + 12) += 4; '
            'if (src != dst) { MEM32(src) -= 2; MEM32(src + 4) -= 2; '
            'MEM32(src + 8) += 4; MEM32(src + 12) += 4; } } '
            '/* remaster: copy the drawn dropdown frame, run_lift.py dropdown_frame_patches */')
    # Do not guess among ambiguous copies in a different or modified build.
    return out if len(out) == 1 else {}


def yr_random_map_option_patches(code, cs):
    """Expose the stock MapGen options the native dialog leaves out.

    MapGen.cpp already has the Archipelago and Desert string-table keys and
    the generator's theater-index mapping. Its dialog sorts map types by label,
    unlike VERA's offline list order. Clear CBS_SORT before adding map types,
    then append Archipelago after the original four; the native host also clears
    that bit in the resource template because Windows caches creation styles.
    Extend the climate list through Desert, before New Urban and Lunar.
    """
    sites = {
        0x00597003: bytes.fromhex('bb38b08200'),  # mov ebx, 0x82B038
        0x00597034: bytes.fromhex('81fb48b08200'),  # cmp ebx, 0x82B048
        0x0059703A: bytes.fromhex('7ccc'),  # jl to first terrain item
        0x00596FD4: bytes.fromhex('6a00'),  # push 0 before CB_RESETCONTENT
        0x005970C9: bytes.fromhex('50'),  # push eax, resolved theater name
        0x005970E2: bytes.fromhex('81fb681c7e00'),  # cmp ebx, Name:Urban
        0x005970E8: bytes.fromhex('7ccc'),  # jl back to the theater-list body
    }
    for va, expected in sites.items():
        offset = va - cs
        if offset < 0 or code[offset:offset + len(expected)] != expected:
            print('[*] yr_random_map_option_patches: site 0x%08X does not match; no random-map options' % va)
            return {}

    return {
        # VERA preserves the engine's original order and appends Archipelago.
        # The resource sets CBS_SORT on map types only; remove that bit before
        # the dialog populates the combo so CB_ADDSTRING keeps insertion order.
        0x00596FD4: (
            '@replace:PUSH32(esp, 0xFFFFFFF0u); PUSH32(esp, edi); '
            'RECOMP_THAI_ICALL(MEM32(0x7E1474)); RECOMP_FLAGS_IN(); '
            'eax = eax & 0xFFFFFEFFu; PUSH32(esp, eax); '
            'PUSH32(esp, 0xFFFFFFF0u); PUSH32(esp, edi); '
            'RECOMP_THAI_ICALL(MEM32(0x7E1470)); RECOMP_FLAGS_IN(); '
            'PUSH32(esp, 0); /* clear CBS_SORT before the map-type items are added */'),
        # After the four stock entries, add the existing index-0 key at
        # 0x82B034 as the fifth item, then leave the loop. This preserves the
        # order VERA presents: Continent through Mountainous, then Archipelago.
        0x0059703A: (
            '@replace:if (ebx == 0x0082B048u && ebp == 5) { '
            'ebx = 0x0082B034u; ebp = 0; goto L_00597008; '
            '} else if (!(ebx == 0x0082B038u && ebp == 1) && '
            'CMP_L(_flag_a, _flag_b)) goto L_00597008; '
            '/* remaster: append Archipelago, run_lift.py yr_random_map_option_patches */'),
        # A few installed language packs lack Name:Desert. Keep the game-owned
        # missing-string object intact, but pass its existing "Desert" literal
        # to the combo instead. Preserve a real localized entry when present.
        0x005970C9: (
            '@replace:if (ebx == 0x007E1CD8u) eax = 0x007E1CDDu; '
            'PUSH32(esp, eax); /* remaster: Desert display fallback, run_lift.py yr_random_map_option_patches */'),
        # The theater keys are contiguous at 0x70-byte strides: Temperate,
        # Snow, Urban, Desert, New Urban, Lunar. Stop before New Urban.
        0x005970E8: (
            '@replace:if (ebx < 0x007E1D48u) goto L_005970B6; '
            '/* remaster: include Urban and Desert, run_lift.py yr_random_map_option_patches */'),
    }


def sidebar_rows_patches(code, cs, lo=0x006A5000, hi=0x006AD000, globals_=(0x00886F9C, 0x00B0B4F8)):
    """The sidebar's cameo rows, capped at 30 so 4K fits its button array.

    The sidebar keeps its cameo buttons in a static array at 0x00B07E80: 240
    buttons, four tabs of 60 (0x006A4DC0 builds them; index = tab * 60 + i).
    Its height says how many rows of two to lay out, (height - 26 - top) / 50,
    and at 2160 lines that is about 41 rows: 82 buttons, past the tab's 60 and
    at the last tab past the array (docs/hires.md). Every place that computes
    the row count divides by 50 the same way -- imul by 0x51EB851F, sar 4, then
    `add r, (r >> 31)` to round toward zero -- so each is found by that shape,
    in the sidebar code that reads the sidebar's height (0x00886F9C) or its top
    (0x00B0B4F8), and the result register is capped right after the add. Up to
    1440 lines nothing changes (27 rows or fewer).
    """
    md = Cs(CS_ARCH_X86, CS_MODE_32)
    magic = b'\xb8\x1f\x85\xeb\x51'                      # mov eax, 0x51EB851F
    refs = tuple(g.to_bytes(4, 'little') for g in globals_)   # its height, its top
    out, i = {}, code.find(magic)
    while i != -1:
        va = cs + i
        if lo <= va < hi and any(r in code[max(0, i - 0x30):i] for r in refs):
            shr = None
            for ins in md.disasm(code[i:i + 0x30], va):
                if ins.mnemonic == 'shr' and ins.op_str.endswith(', 0x1f'):
                    shr = ins.op_str.split(',')[0]
                elif shr and ins.mnemonic == 'add' and ins.op_str.split(', ')[1] == shr:
                    reg = ins.op_str.split(',')[0]
                    out[ins.address] = ('if ((int32_t)%s > %d) %s = %d; /* remaster: sidebar rows, '
                                        'run_lift.py sidebar_rows_patches */' % (reg, SIDEBAR_ROWS_MAX, reg,
                                                                                 SIDEBAR_ROWS_MAX))
                    break
        i = code.find(magic, i + 1)
    return out


# HD voxels (docs/voxels.md). The finish stage of a unit's render, 0x00754510,
# turns its depth-sorted section records into pixels in the 256x256 buffer.
# Run three more times with each span's start moved half a pixel, and the four
# images interleave into one at twice the resolution: each pass is a complete,
# hole-free render, so the result is a true 2x sampling of the model. The
# rasterizers walk 8.8 fixed point in a 256-wide buffer, which a 2x projection
# would overflow; half-pixel starts stay inside it. Gated at run time by the
# host (src/runtime/hdvox.c): off, nothing here does anything.
def _hd_passes(arg):
    """C for the three extra runs of 0x00754510, ecx = esp + arg each time."""
    return ('{ extern int ra2_vox_hd_begin(uint32_t); extern void ra2_vox_hd_pass(int); '
            'extern uint32_t ra2_vox_hd_end(void); '
            'if (ra2_vox_hd_begin(eax)) { for (int _k = 1; _k < 4; _k++) { ra2_vox_hd_pass(_k); '
            'ecx = esp + 0x%X; RECOMP_CALL(sub_00754510); } eax = ra2_vox_hd_end(); } } '
            '/* remaster: HD voxels, run_lift.py HD_VOXEL_PATCHES */' % arg)


def _hd_passes_7542f0():
    """C for the three extra runs of 0x007542F0, the finish stage voxel
    animations and debris use: ecx = esp+0x44 (its rect), edx = esp+0x20, one
    stack argument esp+0x1C (it returns with ret 4). Its outputs, esp+0x1C to
    esp+0x5C, are put back afterwards."""
    return ('{ extern int ra2_vox_hd_begin_at(uint32_t, uint32_t); extern void ra2_vox_hd_pass(int); '
            'extern uint32_t ra2_vox_hd_end(void); uint32_t _eax = eax; '
            'if (ra2_vox_hd_begin_at(esp + 0x1C, 0x40)) { for (int _k = 1; _k < 4; _k++) { ra2_vox_hd_pass(_k); '
            'ecx = esp + 0x44; edx = esp + 0x20; esp -= 4; MEM32(esp) = esp + 4 + 0x1C; '
            'RECOMP_CALL(sub_007542F0); } ra2_vox_hd_end(); } eax = _eax; } '
            '/* remaster: HD voxels, run_lift.py HD_VOXEL_PATCHES */')


HD_VOXEL_PATCHES = {
    # 0x00756590: the span record handed to the rasterizer is at esp+0x20; its
    # starts, x at +0x18 and y at +0x1A, are 8.8 fixed point.
    0x0075683E: ('{ extern int16_t ra2_vox_dx, ra2_vox_dy; '
                 'MEM16(eax + 0x18) += ra2_vox_dx; MEM16(eax + 0x1A) += ra2_vox_dy; } '
                 '/* remaster: HD voxels, run_lift.py HD_VOXEL_PATCHES */'),
    # 0x00706ED0, just after the finish stage returned its rect (eax): the
    # extra passes, with the same argument (ecx = esp+0x4C). It preserves
    # ebx/esi/edi/ebp; ecx and edx are dead here.
    0x00706FEF: _hd_passes(0x4C),
    # 0x00706ED0 blits the 1x render onto the battlefield with 0x004AF2A0
    # (ecx the destination surface, edx the palette converter; on the stack
    # the source surface, its rect, the destination point, ...). Just before
    # and just after that call the host looks at the destination, to place
    # the 2x image where the 1x one went.
    0x00707233: ('{ extern void ra2_vox_hd_blit(uint32_t, uint32_t, uint32_t); ra2_vox_hd_blit(ecx, edx, esp); } '
                 '/* remaster: HD voxels, run_lift.py HD_VOXEL_PATCHES */'),
    0x00707235: ('{ extern void ra2_vox_hd_blitted(void); ra2_vox_hd_blitted(); } '
                 '/* remaster: HD voxels, run_lift.py HD_VOXEL_PATCHES */'),
    # 0x004373B0, the surface-to-surface blitter, after its `sub esp, 0x4C`:
    # its copy into the frame surface ends a frame, and the host publishes
    # the 2x layer it built during it.
    0x004373B0: ('{ extern void ra2_vox_frame_blit(uint32_t, uint32_t); ra2_vox_frame_blit(ecx, esp + 0x4C + 4); } '
                 '/* remaster: HD voxels, run_lift.py HD_VOXEL_PATCHES */'),
    # 0x00706640: no voxel cache while HD voxels are on, so every unit is
    # rendered (and at 2x) each frame: a cache key of -1 is the path the
    # rules' DisableVoxelCache already takes.
    0x007067E4: ('{ extern int ra2_vox_hd_on; if (ra2_vox_hd_on) { eax = 0xFFFFFFFFu; MEM32(esp + 0x5C) = eax; } } '
                 '/* remaster: HD voxels, run_lift.py HD_VOXEL_PATCHES */'),
    # 0x0073B140: a unit's finished staging image (body, turret, barrel)
    # copied onto the battlefield by 0x004373B0: dest rect, staging surface,
    # source rect on the stack, the destination surface in ecx.
    0x0073B43F: ('{ extern void ra2_vox_unit_copy(uint32_t, uint32_t); ra2_vox_unit_copy(ecx, esp); } '
                 '/* remaster: HD voxels, run_lift.py HD_VOXEL_PATCHES */'),
    0x0073B446: ('{ extern void ra2_vox_unit_copied(void); ra2_vox_unit_copied(); } '
                 '/* remaster: HD voxels, run_lift.py HD_VOXEL_PATCHES */'),
    # Shadows. 0x00707280 renders a unit's shadow: sections through
    # 0x00753F90, then the same finish stage (0x00754510, ecx = esp+0x28), its
    # records plotted by 0x00756860, whose start is 8.8 fixed point at
    # [esp+0x5C] (x) and [esp+0x5E] (y) once both are stored.
    0x007568F0: ('{ extern int16_t ra2_vox_dx, ra2_vox_dy; '
                 'MEM16(esp + 0x5C) += ra2_vox_dx; MEM16(esp + 0x5E) += ra2_vox_dy; } '
                 '/* remaster: HD voxels, run_lift.py HD_VOXEL_PATCHES */'),
    # 0x00706BD0 draws a shadow from its own cache (a hit through 0x00707480,
    # a miss renders without blitting and goes back to the cache); key -1
    # (ebx, [esp+0x58]) renders and blits every time.
    0x00706C10: ('{ extern int ra2_vox_hd_on; if (ra2_vox_hd_on) { ebx = 0xFFFFFFFFu; MEM32(esp + 0x58) = ebx; } } '
                 '/* remaster: HD voxels, run_lift.py HD_VOXEL_PATCHES */'),
    0x00707387: _hd_passes(0x28),
    # Voxel animations and debris (VoxelAnimClass::Draw_It, 0x00749B70): a
    # shadow and then the body, each through 0x007542F0 and blitted onto the
    # battlefield by 0x004AF2A0. Opt-in (RA2_HD_VOXEL_ANIMS=1): no test yet
    # puts one on screen (docs/voxels.md).
    0x00749CFA: _hd_passes_7542f0(),
    0x00749D6D: ('{ extern void ra2_vox_anim_shadow_blit(uint32_t, uint32_t); ra2_vox_anim_shadow_blit(ecx, esp); } '
                 '/* remaster: HD voxels, run_lift.py HD_VOXEL_PATCHES */'),
    0x00749D6E: ('{ extern void ra2_vox_anim_shadow_blitted(void); ra2_vox_anim_shadow_blitted(); } '
                 '/* remaster: HD voxels, run_lift.py HD_VOXEL_PATCHES */'),
    0x00749DE6: _hd_passes_7542f0(),
    0x00749EE2: ('{ extern void ra2_vox_anim_blit(uint32_t, uint32_t, uint32_t); ra2_vox_anim_blit(ecx, edx, esp); } '
                 '/* remaster: HD voxels, run_lift.py HD_VOXEL_PATCHES */'),
    0x00749EE4: ('{ extern void ra2_vox_anim_blitted(void); ra2_vox_anim_blitted(); } '
                 '/* remaster: HD voxels, run_lift.py HD_VOXEL_PATCHES */'),
    # ...and blits the shadow with 0x004AF2A0 (the shadow converter in edx).
    0x00707431: ('{ extern void ra2_vox_shadow_blit(uint32_t, uint32_t); ra2_vox_shadow_blit(ecx, esp); } '
                 '/* remaster: HD voxels, run_lift.py HD_VOXEL_PATCHES */'),
    0x00707432: ('{ extern void ra2_vox_shadow_blitted(void); ra2_vox_shadow_blitted(); } '
                 '/* remaster: HD voxels, run_lift.py HD_VOXEL_PATCHES */'),
}


# The same sites in Red Alert 2 (game.exe), found by their shapes: the same
# instructions and stack offsets, but for the frame blitter's frame (0x48).
HD_VOXEL_SITES_GAME = {
    0x0075683E: 0x00719BEE, 0x00706FEF: 0x006D25E3, 0x00707233: 0x006D27E6, 0x00707235: 0x006D27E8,
    0x004373B0: 0x00434B40, 0x007067E4: 0x006D1E18, 0x0073B43F: 0x006FF66C, 0x0073B446: 0x006FF670,
    0x007568F0: 0x00719CA0, 0x00706C10: 0x006D2220, 0x00707387: 0x006D28F9, 0x00707431: 0x006D29A1,
    0x00707432: 0x006D29A2, 0x00749CFA: 0x0070D14A, 0x00749D6D: 0x0070D1BB, 0x00749D6E: 0x0070D1BC,
    0x00749DE6: 0x0070D234, 0x00749EE2: 0x0070D32E, 0x00749EE4: 0x0070D330,
}
HD_VOXEL_PATCHES_GAME = {
    HD_VOXEL_SITES_GAME[va]: c.replace('sub_00754510', 'sub_007178E0').replace('sub_007542F0', 'sub_007176C0')
                              .replace('esp + 0x4C + 4', 'esp + 0x48 + 4')
    for va, c in HD_VOXEL_PATCHES.items()
}


MODERN_CONTROLS_TARGETS = {
    'gamemd': {
        'message': 0x00693107, 'radar': 0x006539D3, 'radar_stack': 0x48,
        'action': 0x00693271, 'right_up': 0x004AAE6E,
        'special_state': 0x11A4, 'special_flags': 0x11B0, 'special_sentinel': 0x11B8,
        'box_clear': 0x004ABCD4, 'object_clear': 0x004ABE4A,
        'clear': 0x0048DC90, 'clear_skip': 'L_0048DCB1', 'clear_fn': 'sub_0048DC90',
        'after_left_up': 0x00693290,
        'type_select_down': 'sub_00732CA0', 'type_select_up': 'sub_00732CC0',
        'box_walk': 0x004ABCEB, 'box_walk_fn': 'sub_006D9FF0',
        'box_select': 0x004AC2F1, 'box_object': 'esi', 'is_selected': 0x83,
        'select_slot': 0x14C, 'deselect_slot': 0x150,
        'selection_count': 0x00A8ECC8, 'selection_data': 0x00A8ECBC,
        'unit_vtable': 0x007F5C70, 'infantry_vtable': 0x007EB058,
        'aircraft_vtable': 0x007E22A4,
    },
    'game': {
        'message': 0x0066A467, 'radar': 0x0062FE33, 'radar_stack': 0x44,
        'action': 0x0066A5D1, 'right_up': 0x0049B0CE,
        'special_state': 0x11A0, 'special_flags': 0x11AC, 'special_sentinel': 0x11B4,
        'box_clear': 0x0049BE44, 'object_clear': 0x0049BFB4,
        'clear': 0x00482BC0, 'clear_skip': 'L_00482BE1', 'clear_fn': 'sub_00482BC0',
        'after_left_up': 0x0066A5F0,
        'type_select_down': 'sub_006F7650', 'type_select_up': 'sub_006F7670',
        'box_walk': 0x0049BE5B, 'box_walk_fn': 'sub_006AA610',
        'box_select': 0x0049C470, 'box_object': 'edi', 'is_selected': 0x77,
        'select_slot': 0x140, 'deselect_slot': 0x144,
        'selection_count': 0x00A40C70, 'selection_data': 0x00A40C64,
        'unit_vtable': 0x007ADDF8, 'infantry_vtable': 0x007A3540,
        'aircraft_vtable': 0x0079B12C,
    },
}


QUEUE_FIVE_TARGETS = {
    'gamemd': {
        'count': 0x00A802C8, 'index': 0x00A802D0, 'ring': 0x00A802D4,
        'stamps': 0x00A83A54, 'get_async_key_state': 0x007E13E0,
        'time_get_time': 0x007E1530, 'sites': (0x006AB511, 0x006AB76E),
    },
    'game': {
        'count': 0x00A32338, 'index': 0x00A32340, 'ring': 0x00A32344,
        'stamps': 0x00A35AC4, 'get_async_key_state': 0x0079A3B4,
        'time_get_time': 0x0079A524, 'sites': (0x0068119E, 0x006813EF),
    },
}


def modern_controls_patches(target):
    """Modern controls' battlefield mouse behavior, for either game target."""
    t = MODERN_CONTROLS_TARGETS[target]
    clear_fn = t['clear_fn']
    addr = lambda key: '0x%08Xu' % t[key]
    special_expr = (
        'MEM32(esi + 0x%X) != 0 || '
        'MEM8(esi + 0x%X) || MEM8(esi + 0x%X) || MEM8(esi + 0x%X) || '
        'MEM8(esi + 0x%X) || MEM8(esi + 0x%X) || '
        'MEM32(esi + 0x%X) != 0xFFFFFFFFu'
    ) % (t['special_state'], t['special_flags'], t['special_flags'] + 1,
         t['special_flags'] + 2, t['special_flags'] + 3, t['special_flags'] + 4,
         t['special_sentinel'])
    patches = {
        # The game has already read the Windows message here. Route right
        # presses through left-button bookkeeping only when no active
        # placement/order mode needs its original right-up cancellation.
        t['message']: (
            '{ extern uint32_t ra2_modern_mouse_message(uint32_t, int); '
            'int special = %s; '
            'eax = ra2_modern_mouse_message(eax, special); } '
            '/* optional F10 Modern controls */') % special_expr,
        # Keep the mapped radar flags in the stack argument as well as DL;
        # later branches in this handler read the argument again.
        t['radar']: (
            '{ extern uint32_t ra2_modern_radar_event_flags(uint32_t); '
            'SET_LO8(edx, ra2_modern_radar_event_flags(LO8(edx))); '
            'MEM8(esp + 0x%X) = LO8(edx); } '
            '/* swap radar left/right event flags in Modern mode */') % t['radar_stack'],
        # In Modern mode, plain left-clicks select objects or clear the
        # selection on open ground; contextual orders remain on right-click.
        # The mouse-up handler (0x004AB9B0) still selects a selectable target
        # when the action is None, so a click that must not touch the
        # selection (0xFFFFFFFE) also clears the target slot it reads.
        t['action']: (
            '{ extern uint32_t ra2_modern_left_click_action(uint32_t, uint32_t, uint32_t, int, uint32_t, int); '
            'int special = %s; '
            'uint32_t target = MEM32(esp + 0x30); uint32_t vtable = target ? MEM32(target) : 0; '
            'uint32_t selection_count = MEM32(%s); uint32_t selected_in_group = 0; '
            'uint32_t selected_data = MEM32(%s); '
            'if (target && selected_data && selection_count <= 4096u) '
            'for (uint32_t i = 0; i < selection_count; ++i) '
            'if (MEM32(selected_data + i * 4u) == target) { selected_in_group = 1; break; } '
            'uint32_t action = ra2_modern_left_click_action(eax, target, vtable, selected_in_group, selection_count, special); '
            'if (action == 0xFFFFFFFFu) { RECOMP_CALL(%s); RECOMP_FLAGS_IN(); eax = 0; } '
            'else if (action == 0xFFFFFFFEu) { MEM32(esp + 0x30) = 0; eax = 0; } '
            'else eax = action; } '
            '/* optional F10 Modern controls */') % (special_expr, addr('selection_count'), addr('selection_data'), clear_fn),
        # Just after LeftMouseButtonUp returns: run a same-type selection the
        # click asked for (TypeSelectCommandClass's own key-down and key-up
        # halves, as one tap of its key), then end the click's one-shot
        # selection-clear skip.
        t['after_left_up']: (
            '{ extern int ra2_modern_take_type_select(void); '
            'extern void ra2_modern_end_left_up(void); '
            'if (ra2_modern_take_type_select()) { '
            'RECOMP_CALL(%s); RECOMP_FLAGS_IN(); RECOMP_CALL(%s); RECOMP_FLAGS_IN(); } '
            'ra2_modern_end_left_up(); } '
            '/* optional F10 Modern controls */') % (t['type_select_down'], t['type_select_up']),
        # A Shift box over units that are all selected already removes them.
        # With Shift held, walk the box once as a dry run (the walk clears the
        # box it reads, so put it back), let the presenter decide, then walk it
        # for real.
        t['box_walk']: (
            '@replace:{ extern int ra2_modern_shift_box_begin(void); '
            'extern void ra2_modern_shift_box_decide(void); extern void ra2_modern_shift_box_end(void); '
            'if (ra2_modern_shift_box_begin()) { '
            'uint32_t _box_this = ecx, _box_cb = MEM32(esp); '
            'uint32_t _box_a = MEM32(_box_this + 0xD90u), _box_b = MEM32(_box_this + 0xD94u); '
            'PUSH32(esp, _box_cb); RECOMP_CALL(%s); RECOMP_FLAGS_IN(); '
            'MEM32(_box_this + 0xD90u) = _box_a; MEM32(_box_this + 0xD94u) = _box_b; '
            'ecx = _box_this; ra2_modern_shift_box_decide(); } '
            'RECOMP_CALL(%s); ra2_modern_shift_box_end(); } '
            '/* optional F10 Modern controls */') % (t['box_walk_fn'], t['box_walk_fn']),
        # The box walk's per-object Select(): skipped in the dry run, Deselect()
        # when the whole box was already selected.
        t['box_select']: (
            '@replace:{ extern int ra2_modern_box_object(int); '
            'int _box = ra2_modern_box_object(MEM8(%s + 0x%X) != 0); '
            'if (_box == 1) RECOMP_ICALL(MEM32(edx + 0x%X)); '
            'else { if (_box == 2) RECOMP_ICALL(MEM32(edx + 0x%X)); eax = 0; } } '
            '/* optional F10 Modern controls */') % (
                t['box_object'], t['is_selected'], t['select_slot'], t['deselect_slot']),
        # The original right-up cleanup clears selection after camera pan.
        t['right_up']: (
            '@replace:{ extern int ra2_modern_consume_right_drag_release(void); '
            'if (!ra2_modern_consume_right_drag_release()) RECOMP_CALL(%s); } '
            '/* optional F10 Modern controls */') % clear_fn,
        # The drag-selection release normally clears the selection before
        # applying the rectangle. Keep it when Shift is held in Modern mode.
        t['box_clear']: (
            '@replace:{ extern int ra2_modern_preserve_shift_selection(void); '
            'if (!ra2_modern_preserve_shift_selection()) RECOMP_CALL(%s); } '
            '/* optional F10 Modern controls */') % clear_fn,
        # The virtual mouse-up path and the same-type selection can clear
        # selection through this shared routine instead of either mouse-up
        # clear site above.
        t['clear']: (
            '{ extern int ra2_modern_preserve_global_selection_clear(void); '
            'if (ra2_modern_preserve_global_selection_clear()) goto %s; } '
            '/* preserve existing selection during a Shift-click or Shift box drag */') % t['clear_skip'],
        # Mouse-up can also clear selection while processing a target object.
        t['object_clear']: (
            '@replace:{ extern int ra2_modern_preserve_shift_selection(void); '
            'if (!ra2_modern_preserve_shift_selection()) RECOMP_CALL(%s); } '
            '/* optional F10 Modern controls */') % clear_fn,
    }
    return patches


def queue_five_patches(target):
    """Modern controls: Shift-click a sidebar build icon to queue five of it
    (docs/modern-controls.md)."""
    t = QUEUE_FIVE_TARGETS[target]

    def after_production_event():
        return (
            '{ extern int ra2_queue_five_append(uint32_t, uint32_t); '
            'extern int ra2_modern_controls(void); '
            'uint32_t _queue_five_event = eax; '
            'if (ra2_modern_controls()) { '
            'PUSH32(esp, 0x10u); '
            'RECOMP_ICALL(MEM32(0x%08Xu)); RECOMP_FLAGS_IN(); '
            'if (eax & 0x8000u) { uint32_t _queue_five_added = 0; '
            'while (_queue_five_added < 4u && MEM32(0x%08Xu) < 0x80u) { '
            'RECOMP_ICALL(MEM32(0x%08Xu)); RECOMP_FLAGS_IN(); '
            'if (!ra2_queue_five_append(_queue_five_event, eax)) break; '
            '++_queue_five_added; } } } '
            'eax = _queue_five_event; } '
            '/* Queue Five (Modern controls): Shift-click adds four matching events before the original. */'
        ) % (t['get_async_key_state'], t['count'], t['time_get_time'])

    # These are the two normal production-event branches for this target.
    return {site: after_production_event() for site in t['sites']}


def theme_song_guard(code, cs, target):
    """Ignore a song id a save names but the loaded theme pack does not have.

    A save made with another install can hold a value in the Theme's current-song
    field that is not an index (Sov12S.sav from the report holds 0x30005C1B, a
    pointer-sized value). PlaySong then reads the song array at that index,
    `mov ecx, [eax + edi*4]`, which is 3.2 GB past the heap: a wasm trap here,
    and a fault on Windows too. Treat a non-negative id past the pack's count as
    "no song" (-1), the value PlaySong already returns on; the mission then
    starts without that song. The count is at Theme+0x24 and the array at
    Theme+0x18 (src/recomp/gen_game/recomp_0044.c, Theme::PlaySong).
    """
    va = THEME_PLAYSONG_ARG[target]
    at = va - cs
    # mov ecx,[esi+0x2c]; mov edi,[esp+0x10]; test ecx,ecx
    if code[at - 3:at + 6] != b'\x8b\x4e\x2c\x8b\x7c\x24\x10\x85\xc9':
        print('[*] theme_song_guard: the PlaySong argument load does not match this build; no guard')
        return {}
    return {va: (
        'if ((int32_t)edi >= 0 && (uint32_t)edi >= MEM32(esi + 0x24)) '
        'edi = 0xFFFFFFFFu; '
        '/* remaster: a save may name a song the theme pack does not have, '
        'run_lift.py theme_song_guard */')}


def save_reference_fault_patch(code, cs, target):
    """Offer to skip an unmatched entry at either game's zero-divide assertion.

    The merge loops at RA2 0x0069FCBD / Yuri 0x006CF3DD deliberately divide by
    zero when a saved reference cannot be matched. The lifter's generic div
    fallback substitutes zero for #DE, after which the loop never makes
    progress. Ask the page whether to skip this entry or stop the load. Other
    divide instructions keep the generic fallback because some rendering paths
    intentionally divide by zero.

    Both lists are sorted. The inner loop steps through the known pointers
    while the request is larger, with no end check (ebx counts down unused), so
    a request above every known pointer walked ecx off the array. The step now
    sends that request to the same prompt once ebx says no entry is left.
    """
    # (assertion idiv, next request, known-pointer step, unresolved branch)
    sites = {'game': (0x0069FCBD, 0x0069FCC5, 0x0069FCA0, 0x0069FCAF),
             'gamemd': (0x006CF3DD, 0x006CF3E5, 0x006CF3C0, 0x006CF3CF)}
    if target not in sites:
        return {}
    va, next_entry, step, unresolved = sites[target]
    if (code[va - cs:va - cs + 4] != bytes.fromhex('f77c2410')
            or code[step - cs:step - cs + 3] != bytes.fromhex('8b5108')):
        print('[*] save_reference_fault_patch: swizzler assertion does not match; no skip prompt')
        return {}
    walk_guard = (f'@replace:if ((int32_t)ebx <= 1) goto L_{unresolved:08X}; '
                  'edx = MEM32(ecx + 0x8); '
                  '/* remaster: stop at the last known pointer, run_lift.py save_reference_fault_patch */')
    return {step: walk_guard,
            va: ('@replace:{ int64_t _dividend = 0; int32_t _dv = 0; '
                 'extern int ra2_web_save_reference_prompt(void); '
                 'if (ra2_web_save_reference_prompt()) { '
                 'fprintf(stderr, "[save] ignored unresolved object reference and continued loading\\n"); '
                 'uint32_t missing_ref = MEM32(edi + 4); if (missing_ref) MEM32(missing_ref) = 0; '
                 f'edi += 8; ebp -= 1; goto L_{next_entry:08X}; '
                 '} '
                 'fprintf(stderr, "[save] unresolved object reference; load cancelled\\n"); abort(); '
                 '/* remaster: let the player ignore an unresolved saved reference, '
                 'run_lift.py save_reference_fault_patch */')}


# Yuri's Revenge: a building's DestroyAnim in the owner's house colour.
# (va, bytes) every instruction destroy_anim_remap_patch relies on, gamemd 1.001.
DESTROY_ANIM_REMAP_SITES = (
    # BuildingClass__virtual_315, after the DestroyAnim's AnimClass ctor (edi = the anim):
    # mov edx,[esi]; mov ecx,esi; call [edx+0x84] (GetTechnoType); cmp [eax+0xDF0],ebx
    # (the type's custom Palette= scheme list); je 0x441D69 (none: anim+0xD4 stays 0);
    # mov eax,[esi]; mov ecx,esi; call [eax+0x1E4] (the owner's remap convert);
    # mov [edi+0xD4],eax (the anim's palette)
    (0x00441D25, '8b168bceff92840000003998f00d00007432'
                 '8b068bceff90e40100008987d4000000'),
    # AnimClass ctor: mov [esi+0xC8],ecx (the AnimType); mov [esi+0xD4],ebx (no remap)
    (0x00421EE5, '898ec8000000'), (0x00421EFA, '899ed4000000'),
    # AnimTypeClass INI reader: mov [esi+0x361],al (AltPalette=)
    (0x00427E14, '888661030000'),
    # AnimClass__virtual_69 (draw): mov ecx,[esi+0xD4]; test ecx,ecx; je (no remap) ...
    (0x004232A3, '8b8ed400000085c97421'),
    # ... then mov cl,[eax+0x361]; test cl,cl; je; mov edx,[0xB054D4]; mov ecx,[edx];
    # mov edx,[ecx+0x30C]: AltPalette=yes draws ColorSchemes[0]'s unit-palette convert
    (0x004232D8, '8a886103000084c97412' '8b15d454b0008b0a8b910c030000'),
    # AnimClass save: looks +0xD4 up among ColorSchemes[i]+0x30C to store an index
    (0x004253B6, '8b96d400000085d2'),
)


def destroy_anim_remap_patch(code, cs):
    """Draw an AltPalette=yes DestroyAnim with its building owner's house colour.

    BuildingClass__virtual_315 (0x004415F0) spawns the DestroyAnim and gives it
    the owner's remap (anim+0xD4 = TechnoClass vslot 121, 0x00705D70) only when
    the building type has a custom Palette= (TechnoType+0xDF0). Otherwise +0xD4
    stays 0 and the draw (AnimClass__virtual_69, 0x004232CE) uses anim.pal, or
    for AltPalette=yes the unit-palette convert of ColorSchemes[0]: a fixed
    colour whoever owns the building. Building death anims are AltPalette=yes
    (artmd.ini: "use the unit palette"), so for those take the remap branch as
    well: vslot 121 then returns ColorSchemes[owner]+0x30C, the same kind of
    convert (unit palette) as ColorSchemes[0]+0x30C, with the owner's colour.
    Anims without AltPalette keep anim.pal (a unit-palette convert would draw
    them in the wrong colours). The save code (0x004253B0) already maps a
    ColorSchemes convert in +0xD4 to an index and the load restores it.
    """
    for va, shape in DESTROY_ANIM_REMAP_SITES:
        raw = bytes.fromhex(shape)
        if code[va - cs:va - cs + len(raw)] != raw:
            print('[*] destroy_anim_remap_patch: 0x%08X does not match this build; no patch' % va)
            return {}
    return {0x00441D35: (
        '@replace:if (CMP_EQ(_flag_a, _flag_b)) { '
        'if (edi && MEM8(MEM32(edi + 0xC8) + 0x361)) goto L_00441D37; '
        'goto L_00441D69; } '
        '/* remaster: an AltPalette DestroyAnim takes the owner colour too, '
        'run_lift.py destroy_anim_remap_patch */')}


# The `mov edi, [esp+0x10]` that loads Theme::PlaySong's song id, in each exe.
THEME_PLAYSONG_ARG = {'gamemd': 0x00720BDF, 'game': 0x006E7EDF}


def web_exit_confirmation_patches(code, cs, target):

    """Replace only the main menu's Exit confirmation call on Emscripten.

    Init.CPP resolves GUI:ExitAreYouSure, OK and Cancel, then pushes the
    message and four button arguments into its reusable confirmation helper.
    The helper returns 0 for OK and 1 for Cancel and pops 20 argument bytes.
    Match that call's argument setup and result test (YR 0x0052DE1C,
    RA2 0x00513A65). Other callers of the helper keep their native dialogs.
    """
    helper = {'gamemd': 0x005D3490, 'game': 0x005B46B0}[target]
    pattern = re.compile(rb'\x53\x53\x55\x57\x56\xe8(.{4})\x85\xc0\x75', re.S)
    matches = []
    for match in pattern.finditer(code):
        call = cs + match.start() + 5
        if call + 5 + int.from_bytes(match[1], 'little', signed=True) == helper:
            matches.append(call)
    if len(matches) != 1:
        return {}  # do not guess on modified/ambiguous code
    return {matches[0]: (
        '@replace:#ifdef __EMSCRIPTEN__\n'
        '    { extern uint32_t ra2_web_exit_confirmation(void);\n'
        '      RECOMP_REGS_OUT();\n'
        '      uint32_t answer = ra2_web_exit_confirmation();\n'
        '      RECOMP_REGS_IN(); eax = answer; esp += 20; }\n'
        '    #else\n'
        '    RECOMP_CALL(sub_%08X);\n'
        '    #endif /* web Exit confirmation: no native dialog is created */' % helper)}


WEB_URL_SITES = {
    'gamemd': (
        (0x0077DC90, '81ec10030000', 0x310, 'edx'),   # wonline.cpp: void f(url, ask)
        (0x00551630, '81ec68040000', 0x468, '0'),      # ViewHTML: void f(url)
        (0x00773E90, '83ec28', 0x28, 'wol'),           # DoWebPageDialog: page key
    ),
    'game': ((0x0073C580, '81ec10030000', 0x310, 'edx'),),  # wonline.cpp: void f(url, ask)
}


def web_url_patches(code, cs, target):
    """Intercept the routines that hand a WOL-era page to the system browser.

    RA2 sub_0073C580 and YR sub_0077DC90 (both wonline.cpp: the URL in ecx,
    ask in edx), YR sub_00551630 (ViewHTML: the URL in ecx) and YR
    DoWebPageDialog (0x00773E90, the page key in ecx: the embedded WOL browser
    that wraps a registry URL) all start by allocating their frame, so the lift
    can call the host and return before the temp .html probe, FindExecutableA,
    CreateProcessA, TXT_LAUNCHBROWSER, TXT_NOBROWSER or embedded WebBrowser
    path runs. The page shows our dialog instead
    (docs/superpowers/plans/2026-10-31-web-link-dialogs.md). A different build
    fails the byte check and gets no patch."""
    patches = {}
    for va, shape, size, ask in WEB_URL_SITES[target]:
        raw = bytes.fromhex(shape)
        if code[va - cs:va - cs + len(raw)] != raw:
            print('[*] web_url_patches: 0x%08X does not match this build; no URL patch' % va)
            continue
        call = ('    { extern void ra2_open_wol_page(uint32_t);\n'
                '      ra2_open_wol_page(ecx); return; }\n') if ask == 'wol' else (
                '    { extern void ra2_open_url(uint32_t, uint32_t);\n'
                '      ra2_open_url(ecx, %s); return; }\n' % ask)
        patches[va] = (
            '@replace:#if defined(__EMSCRIPTEN__) || defined(RA2_URL_HOST)\n'
            + call +
            '#else\n'
            '    esp = esp - 0x%Xu; /* 0x%08X: sub esp, 0x%X */\n'
            '#endif /* web URL: the page shows the link, not the system browser */'
            % (size, va, size))
    return patches


# The in-match game cursor, drawn on the page (docs/web/cursor-layer.md).
# WWMouseClass::Draw_Cursor blits the cursor shape onto the primary through
# 0x004AF2A0 (YR) / 0x0049F3A0 (RA2); its `this` carries the shape, frame, hot
# spot and the position it drew at. The host can skip that blit (the page draws
# the captured sprite instead) and learns the sprite from the screen otherwise
# (src/runtime/page_cursor.c). Sites are byte-checked: a different build keeps
# the game's own cursor.
# Each Draw_Cursor records its object at the entry: the blit site's stack slot
# held 0 in a run (both a menu and a match), so the hook cannot take `this` from
# there. YR keeps it at [esp] (mov [esp],eax); RA2 keeps it in ebx (mov ebx,ecx).
PAGE_CURSOR_ENTRY = {
    'gamemd': (0x007B93F5, '89442400', 'eax'),
    'game': (0x00772744, '8bd9', 'ecx'),
}

PAGE_CURSOR_SITES = {
    'gamemd': {
        'draw': 0x007B93F0,
        'blit': 0x007B9516,
        'blit_fn': 0x004AF2A0,
        'args': 0x2C,                         # 11 stack arguments the blit pops
        'shape': '83ec488bc189442400',        # sub esp,0x48; mov eax,ecx; mov [esp],eax
        'call': 'e8855dcfff',                 # call 0x004af2a0
    },
    'game': {
        'draw': 0x00772740,
        'blit': 0x00772882,
        'blit_fn': 0x0049F3A0,
        'args': 0x28,                         # 10 arguments: this blit's ret 0x28
        'shape': '83ec48538bd9',              # sub esp,0x48; push ebx; mov ebx,ecx
        'call': 'e819cbd2ff',                 # call 0x0049f3a0
    },
}


def page_cursor_patches(code, cs, target):
    """Skip and capture the game's cursor blit, for the page (docs/web/cursor-layer.md)."""
    t = PAGE_CURSOR_SITES[target]
    shape = bytes.fromhex(t['shape'])
    call = bytes.fromhex(t['call'])
    at, blit = t['draw'] - cs, t['blit'] - cs
    if code[at:at + len(shape)] != shape or code[blit:blit + len(call)] != call:
        print('[*] page_cursor_patches: %s does not match this build; the game keeps its own cursor' % target)
        return {}
    entry_va, entry_bytes, entry_reg = PAGE_CURSOR_ENTRY[target]
    raw = bytes.fromhex(entry_bytes)
    at = entry_va - cs
    if code[at:at + len(raw)] != raw:
        print('[*] page_cursor_patches: %s entry does not match this build; no cursor hook' % target)
        return {}
    return {
        entry_va: ('{ extern void ra2_page_cursor_this(uint32_t); ra2_page_cursor_this(%s); } '
                   '/* the cursor object, run_lift.py page_cursor_patches */' % entry_reg),
        # Skipping the call must also do what its `ret n` does to esp: without
        # this the caller's frame was left 0x2C low and the next instructions
        # read and wrote the wrong stack slots (a crash in the sidebar).
        t['blit']: (
            '@replace:{ extern int ra2_page_cursor_suppress(void); '
            'extern void ra2_page_cursor_drawn(void); '
            'if (ra2_page_cursor_suppress()) esp += 0x%Xu; '
            'else { RECOMP_CALL(sub_%08X); RECOMP_FLAGS_IN(); } '
            'ra2_page_cursor_drawn(); } '
            '/* remaster: the page draws the in-match cursor, run_lift.py page_cursor_patches */'
            % (t['args'], t['blit_fn']))}


# MOUSEPAL.PAL, the cursor's own palette (docs/web/cursor-layer.md). Each game
# loads it once while it sets the video mode and builds the ConvertClass its
# cursor blit converts through (YR 0x87F6C8, RA2 0x8323C8); the load call
# returns the file's 768 bytes. Captured here for the page cursor probe.
PAGE_CURSOR_PALETTE_SITES = {
    'gamemd': dict(load=0x0052C142, loader=0x005B40B0, string=0x00826084),
    'game':   dict(load=0x00511D73, loader=0x005956C0, string=0x007DB99C),
}


def page_cursor_palette_patches(code, cs, target):
    """Hand the cursor palette to the host as the game loads it (page_cursor_palette)."""
    t = PAGE_CURSOR_PALETTE_SITES[target]
    at = t['load'] - cs
    if (at < 5 or code[at - 5] != 0xB9 or int.from_bytes(code[at - 4:at], 'little') != t['string']
            or code[at] != 0xE8):
        print('[*] page_cursor_palette_patches: %s does not match this build; no cursor palette' % target)
        return {}
    if cs + at + 5 + int.from_bytes(code[at + 1:at + 5], 'little', signed=True) != t['loader']:
        print('[*] page_cursor_palette_patches: the load does not call the file loader; no cursor palette')
        return {}
    return {t['load']: (
        '{ extern void ra2_page_cursor_palette(uint32_t); ra2_page_cursor_palette(eax); } '
        '/* the cursor palette, MOUSEPAL.PAL: run_lift.py page_cursor_palette_patches */')}


def apply_patches(body, patches):
    """Add each patch's C after the line that lifts its instruction."""
    for va, c in patches.items():
        tag = '/* 0x%08X:' % va
        k = body.find(tag)
        if k != -1:
            start = body.rfind('\n', 0, k) + 1
            e = body.index('\n', k)
            if c.startswith('@replace:'):
                body = body[:start] + '    ' + c[len('@replace:'):] + '\n' + body[e + 1:]
            else:
                body = body[:e + 1] + '    ' + c + '\n' + body[e + 1:]
    return body


# The host's TIMING events (Queue.CPP: Generate_Real_Timing_Event and the
# "precalculated network timings" one), built at [esp+0x2c]: MaxAhead is the
# word at +9 ([esp+0x35]) and FrameSendRate the byte at +0xB ([esp+0x37]).
# (va, bytes): real-path send rate store, real-path MaxAhead add (edx is the
# 10-frame fudge, esi the computed value), precalc MaxAhead store, precalc send
# rate store. Identical code in both games.
NET_TIMING_EVENT_SITES = {
    'game': ((0x006242F9, '88442437'), (0x00624305, '03d6'),
             (0x006243BF, '66894c2435'), (0x006243D3, '88442437')),
    'gamemd': ((0x00647DE9, '88442437'), (0x00647DF5, '03d6'),
               (0x00647EAF, '66894c2435'), (0x00647EC3, '88442437')),
}


def net_timing_event_patches(code, cs, target):
    """Carry the browser's WOL command delay in the host's timing events.

    A lockstep match may change MaxAhead and FrameSendRate only through a
    TIMING event: every player executes it on the same frame, and its handler
    compares the event with the live values to decide which orders to move.
    src/web/net_tuning.c supplies the tuned values here, on the host, instead of
    writing the live values on each player (which desynchronised matches as
    soon as an order was given). Outside a tuned WOL match the hooks return the
    stock value.
    """
    sites = NET_TIMING_EVENT_SITES.get(target)
    if not sites:
        return {}
    for va, shape in sites:
        raw = bytes.fromhex(shape)
        if code[va - cs:va - cs + len(raw)] != raw:
            print('[*] net_timing_event_patches: a timing event site differs; no tuned delay')
            return {}
    (real_rate, real_ahead, pre_ahead, pre_rate) = (va for va, _ in sites)
    tag = '/* browser WOL command delay, run_lift.py net_timing_event_patches */'
    rate = ('{ extern uint32_t ra2_net_tuning_timing_send_rate(uint32_t); '
            'MEM8(esp + 0x37) = (uint8_t)ra2_net_tuning_timing_send_rate(MEM8(esp + 0x37)); } ' + tag)
    return {
        real_rate: rate,
        real_ahead: ('{ extern uint32_t ra2_net_tuning_timing_max_ahead(uint32_t); '
                     'edx = edx - esi + ra2_net_tuning_timing_max_ahead(esi); } ' + tag),
        pre_ahead: ('{ extern uint32_t ra2_net_tuning_timing_max_ahead(uint32_t); '
                    'MEM16(esp + 0x35) = (uint16_t)ra2_net_tuning_timing_max_ahead(MEM16(esp + 0x35)); } ' + tag),
        pre_rate: rate,
    }


WOL_ICON_ATTACH_SITES = {
    'gamemd': (0x00603D97, '897814'),           # sub_00603D30
    'game': (0x005E1F97, '897814'),             # sub_005E1F30
}


def wol_icon_surface_patches(code, cs, target):
    """Keep RA2/YR PCX surfaces visible in the browser's WOL legend compositor."""
    va, shape = WOL_ICON_ATTACH_SITES[target]
    if code[va - cs:va - cs + len(bytes.fromhex(shape))] != bytes.fromhex(shape):
        print('[*] wol_icon_surface_patches: surface attachment site differs; no WOL icon hook')
        return {}
    return {va: ('{ extern void web_wol_icon_surface(uint32_t, uint32_t); '
                 'web_wol_icon_surface(esi, edi); } '
                 '/* browser WOL PCX surfaces, run_lift.py wol_icon_surface_patches */')}


# The chat lists' add (YR 0x005E2700, RA2 0x005C2C80; docs/wol/handoff-wolapi.md, "Chat times"): it
# formats its arguments into a zeroed 0x400-character buffer on its stack, finds the open dialog's
# list 0x53F (lobby, game room, LAN, co-op results) and hands both to the row add (YR 0x005E2820,
# RA2 0x005C2DA0), which wraps the text and starts a new row at each \n. After `lea edx, [esp+0xc]`
# edx is the buffer; the host puts the player's local time in front, and a date row when the day
# changes. Every line of those lists passes here, the player's own included; the in-match messages
# do not. Sites are byte-checked: a different build gets no times.
CHAT_TIME_SITES = {
    # (the lea, its bytes, the call after it, the row add it calls)
    'gamemd': (0x005E2775, '8d54240c', 0x005E2779, 0x005E2820),
    'game': (0x005C2CF5, '8d54240c', 0x005C2CF9, 0x005C2DA0),
}
# The MOTD's rows come from the welcome runner (YR 0x00787770, VERA's "MOTD's transcript rows"): one
# call to the chat add per row and one for the blank row after them. They keep no time. A lifted call
# pushes a placeholder, not its return address, so the chat add cannot tell who called; instead the
# host is told around each of these calls: on after the push before it (one byte, checked), off after
# the instruction after it. (the call, the chat add it calls)
CHAT_TIME_MOTD_CALLS = {
    'gamemd': ((0x00787AAE, 0x005E2700), (0x00787ADD, 0x005E2700)),
    'game': ((0x00743A70, 0x005C2C80), (0x00743A9F, 0x005C2C80)),
}


def chat_time_patches(code, cs, target):
    """Start each chat-list line with the local time (docs/wol/handoff-wolapi.md, "Chat times")."""
    va, shape, call, add = CHAT_TIME_SITES[target]
    raw = bytes.fromhex(shape)
    if code[va - cs:va - cs + len(raw)] != raw or not _call_matches(code, cs, call, add):
        print('[*] chat_time_patches: the chat add at 0x%08X does not match this build; no chat times' % va)
        return {}
    patches = {va: ('{ extern void web_chat_time(uint32_t); web_chat_time(edx); } '
                    '/* browser chat times, run_lift.py chat_time_patches */')}
    motd = CHAT_TIME_MOTD_CALLS[target]
    if all(_call_matches(code, cs, site, chat_add) and 0x50 <= code[site - 1 - cs] <= 0x57
           for site, chat_add in motd):
        for site, _ in motd:
            patches[site - 1] = ('{ extern void web_chat_motd(int); web_chat_motd(1); } '
                                 '/* the MOTD row next: no time, run_lift.py chat_time_patches */')
            patches[site + 5] = '{ extern void web_chat_motd(int); web_chat_motd(0); }'
    else:
        print('[*] chat_time_patches: the MOTD row calls do not match this build; the MOTD gets times')
    return patches


# A page shown during a match (docs/wol/handoff-wolapi.md, "Lines without the bot's name"): the UTF-16
# page sink (IChatEvent ordinal 41; YR 0x007A9550, RA2 0x00762C20) formats "(%hs) %s" into a stack
# buffer, then posts it with MessageListClass::Add_Message (YR 0x005D3BA0, RA2 0x005B4DA0) as a grey
# row. After the format's `add esp, 0x10` the buffer is at [esp+0x14] (YR) or [esp+0x10] (RA2); the host
# cuts the sender off a line the server sent as a NOTICE, so it shows as the text alone. Byte-checked.
BARE_PAGE_SITES = {
    # (the add after the format call, its bytes, the buffer's esp offset, the Add_Message call, its target)
    'gamemd': (0x007A962A, '83c410', 0x14, 0x007A965F, 0x005D3BA0),
    'game': (0x00762C6B, '83c410', 0x10, 0x00762CA0, 0x005B4DA0),
}


def bare_page_patches(code, cs, target):
    """Show a page the server marked as the bot's notice without "(sender) " during a match."""
    va, shape, offset, call, add = BARE_PAGE_SITES[target]
    raw = bytes.fromhex(shape)
    if code[va - cs:va - cs + len(raw)] != raw or not _call_matches(code, cs, call, add):
        print('[*] bare_page_patches: the page sink at 0x%08X does not match this build; pages keep the sender' % va)
        return {}
    return {va: ('{ extern void web_bare_page(uint32_t); web_bare_page(esp + 0x%Xu); } '
                 '/* browser: a bot notice without its sender, run_lift.py bare_page_patches */' % offset)}


# The browser's match chat panel (docs/web/match-chat.md). Player chat in a LAN or online match arrives
# in packet 0x0C in the shared packet buffer and is added to the message list by one call in
# Network__ProcessGlobalPackets; the player's own line is echoed by one call in the key pre-hook's send
# block (in several lifted fragments). C after each call hands the buffer to the host, which tells the
# page. To send, C after the pre-hook's `mov edx, [ebp]` puts a line the page queued into the message
# list's overflow chunk, sets the chat target and joins the game's own path for an overflowed line
# (result 4): online commands first, then the send block and the echo. Byte-checked.
MATCH_CHAT_SITES = {
    # (receive call, echo call, Add_Message, packet buffer, the chat target dword,
    #  the pre-hook's mov, its bytes, the overflow chunk, GameMode, the label the send joins)
    'gamemd': (0x0048D979, 0x0055F0F5, 0x005D3BA0, 0x00A8D638, 0x00ABCE18,
               0x0055E46C, '8b5500', 0x00A8BDCC, 0x00A8B238, 0x0055E7B3),
    'game': (0x004828A3, 0x005418F5, 0x005B4DA0, 0x00A3F640, 0x00A6EBE0,
             0x00540C6C, '8b5500', 0x00A3DDDC, 0x00A3D298, 0x00540FB3),
}
# The game's own chat keys open the page's line instead of its own: Enter (the players ticked under
# Chat in Diplomacy), Backspace (allies) and \ (everyone) set the chat target, then the key is
# consumed at `mov [ebp], edi` (bl is set when the line is a beacon's label instead, which stays the
# game's). After it the host is told, the target is cleared and the pre-hook leaves by its own exit
# (the one a frame without a key takes; nothing is left on the stack there).
MATCH_CHAT_OPEN_SITES = {
    # (the mov, its bytes, the pre-hook's exit)
    'gamemd': (0x0055E57E, '897d00', 0x0055F1C8),
    'game': (0x00540D7E, '897d00', 0x005419C8),
}

# After a page (/page, /r) sent as an overflowed line (result 4: the panel's lines), the game opens its
# own chat line again, prefilled "From <nick>:/page<to>", for the next page. That line is the game's,
# under the panel; a panel line skips it, by the game's own branch for any other line.
MATCH_CHAT_PAGE_SITES = {
    # (`cmp dword ptr [esp+0x10], ebp` before the reopen, its bytes, the branch past it)
    'gamemd': (0x0055E9EC, '396c2410', 0x0055EDAB),
    'game': (0x005411EC, '396c2410', 0x005415AB),
}


def match_chat_patches(code, cs, target):
    """Show the match's player chat in the page's panel and send the panel's lines (docs/web/match-chat.md)."""
    recv, echo, add, packet, chat_target, mov, shape, chunk, mode, label = MATCH_CHAT_SITES[target]
    raw = bytes.fromhex(shape)
    entry = bytes.fromhex('81ec4c010000')   # Add_Message's `sub esp, 0x14c`
    if (code[mov - cs:mov - cs + len(raw)] != raw or not _call_matches(code, cs, recv, add)
            or not _call_matches(code, cs, echo, add) or code[add - cs:add - cs + len(entry)] != entry):
        print('[*] match_chat_patches: the match chat sites do not match this build; no chat panel')
        return {}
    opener, opener_shape, leave = MATCH_CHAT_OPEN_SITES[target]
    raw = bytes.fromhex(opener_shape)
    opens = {}
    if code[opener - cs:opener - cs + len(raw)] == raw:
        opens[opener] = ('{ extern int web_match_chat_open(uint32_t, uint32_t); '
                         'if (!LO8(ebx) && web_match_chat_open(MEM32(0x%08Xu), MEM32(0x%08Xu))) '
                         '{ MEM32(0x%08Xu) = 0u; goto L_%08X; } } '
                         '/* browser: the chat key opens the page line, run_lift.py match_chat_patches */'
                         % (mode, chat_target, chat_target, leave))
    else:
        print('[*] match_chat_patches: the chat key site does not match this build; the game opens its own line')
    page, page_shape, past = MATCH_CHAT_PAGE_SITES[target]
    raw = bytes.fromhex(page_shape)
    if code[page - cs:page - cs + len(raw)] == raw:
        opens[page] = ('{ extern int web_match_chat_from_panel(void); '
                       'if (web_match_chat_from_panel()) goto L_%08X; } '
                       '/* browser: a page from the panel opens no game line, run_lift.py match_chat_patches */'
                       % past)
    else:
        print('[*] match_chat_patches: the page reopen site does not match this build; a page reopens the line')
    return {
        **opens,
        # every row the game adds to its message list (mission text, defeats, pages): after the frame,
        # name, text, colour scheme and style are at [esp+0x150], +0x158, +0x15C and +0x160
        add: ('{ extern void web_match_message(uint32_t, uint32_t, uint32_t, uint32_t); '
              'web_match_message(MEM32(esp + 0x150u), MEM32(esp + 0x158u), MEM32(esp + 0x15Cu), MEM32(esp + 0x160u)); } '
              '/* browser: a message row to the page, run_lift.py match_chat_patches */'),
        recv: ('{ extern void web_match_chat(uint32_t, uint32_t); web_match_chat(0x%08Xu, 0u); } '
               '/* browser: player chat to the page, run_lift.py match_chat_patches */' % packet),
        echo: ('{ extern void web_match_chat(uint32_t, uint32_t); web_match_chat(0x%08Xu, MEM32(0x%08Xu)); } '
               '/* browser: the own line to the page, run_lift.py match_chat_patches */' % (packet, chat_target)),
        mov: ('{ extern int web_match_chat_take(uint32_t, uint32_t, uint32_t); '
              'if (web_match_chat_take(MEM32(0x%08Xu), 0x%08Xu, 0x%08Xu)) '
              '{ edi = 4u; ebp = 4u; ebx = 0u; MEM32(esp + 0x10u) = 4u; goto L_%08X; } } '
              '/* browser: the panel line, as an overflowed line, run_lift.py match_chat_patches */'
              % (mode, chunk, chat_target, label)),
    }


# FA2EX's Test Map (docs/web/test-map.md): with the web host's --test-map, Select_Game skips the main
# menu into its own Skirmish case, the skirmish dialog's call is replaced by
# src/runtime/test_map_fill.inc (the dialog's writes, from the staged INI), and the match's
# end-of-scenario routine (the score screen) is left out so the page can return to the editor.
# (menu-loop compare, its bytes, the Skirmish case, its bytes, the dialog call, the dialog,
#  the end-of-scenario call, the routine). Yuri's Revenge only so far; RA2's set is not mapped.
TEST_MAP_SITES = {
    # menu: Select_Game's menu-loop compare (the menu choice is esi in YR, ebp in RA2);
    # skirmish: its Skirmish case; dialog: the skirmish dialog call; end: the end-of-scenario call;
    # single: the new-campaign difficulty block (needs eax = Scen, ebx = 0, and in RA2 esi = 1);
    # campaign: the campaign-or-file test before Start_Scenario; file: Start_Scenario on the
    # scenario's own file name, which sits at Scen + name; again: Main_Game's call back into
    # Select_Game once a match is over, won, lost or aborted; first: its first call, which returns
    # once the map has loaded; reveal: Read_Scenario's no-shroud start (the Rules byte test, then
    # MapClass::RevealEntireMap on the map object, YR with a NULL house argument); ra2_start:
    # RA2's start-cell picker (no start choice of its own: random, then farthest). RA2's set was found by aligning its
    # instructions with YR's and checked against game.exe (docs/web/test-map.md).
    'gamemd': dict(menu=(0x0052DC87, '83fe12'), skirmish=(0x0052E10F, 'c70538b2a80005000000'),
                   dialog=(0x0052E168, 0x006AE2C0), end=(0x0055D14A, 0x00685670),
                   again=(0x0048CFAA, 0x0052D9A0), first=(0x0048CDD3, 0x0052D9A0),
                   reveal=(0x006849D0, '8b0de0718800', 0x006849E7, 0x00577F30, 0x0087F7E8, True),
                   single=(0x0052E527, '8b0d64eba800'), campaign=(0x0052E6E0, '391d38b2a800'),
                   file=(0x0052E737, 'a130b2a800'), scen=0x00A8B230, name=0x125C,
                   difficulty=0x00A8EB64, single_regs=''),
    'game': dict(menu=(0x005138D6, '83fd12'), skirmish=(0x00513D93, 'c70598d2a30005000000'),
                 dialog=(0x00513DEC, 0x00683BF0), end=(0x0053F9BA, 0x0065D7F0),
                 again=(0x00481EDA, 0x005135F0), first=(0x00481D03, 0x005135F0),
                 reveal=(0x0065CB86, '8b0d48988300', 0x0065CB9B, 0x0055A1F0, 0x008324E0, False),
                 ra2_start=dict(entry=(0x005B7920, '558bec83e4f8'), site=(0x005B792C, '8b7d10'),
                                human=(0x005B7978, 0x004F52F0), ret=(0x005B79F9, 'c21000'),
                                houses=0x00A3229C),
                 single=(0x0051411E, '8b0d1c0ba400'), campaign=(0x0051429A, '391d98d2a300'),
                 file=(0x005142F1, 'a190d2a300'), scen=0x00A3D290, name=0x083C,
                 difficulty=0x00A40B1C, single_regs=' esi = 1u;'),
}


def test_map_patches(code, cs, target):
    """Start one match on the staged map with no menus, for FA2EX's Test Map: a skirmish on a
    multiplayer map, or the mission itself on a singleplayer one."""
    if target not in TEST_MAP_SITES:
        return {}
    t = TEST_MAP_SITES[target]
    raw = lambda va, shape: code[va - cs:va - cs + len(bytes.fromhex(shape))] == bytes.fromhex(shape)
    rv = t['reveal']
    st = t.get('ra2_start')
    if (not all(raw(*t[k]) for k in ('menu', 'skirmish', 'single', 'campaign', 'file'))
            or not all(_call_matches(code, cs, *t[k]) for k in ('dialog', 'end', 'again', 'first'))
            or not raw(rv[0], rv[1]) or not _call_matches(code, cs, rv[2], rv[3])
            or (st and not (all(raw(*st[k]) for k in ('entry', 'site', 'ret'))
                            and _call_matches(code, cs, *st['human'])))):
        print('[*] test_map_patches: the sites do not match this build; no Test Map')
        return {}
    patches = {
        t['menu'][0]: ('{ extern int ra2_test_map_pending(void); extern int ra2_test_map_single(char *, int); '
                       'if (ra2_test_map_pending()) { '
                       'const int tm_d = ra2_test_map_single((char *)ADDR(MEM32(0x%08Xu) + 0x%Xu), 0x104); '
                       'if (tm_d >= 0) { MEM32(0x%08Xu) = (uint32_t)tm_d; eax = MEM32(0x%08Xu); ebx = 0u;%s goto L_%08X; } '
                       'goto L_%08X; } } /* FA2EX Test Map: past the main menu, run_lift.py test_map_patches */'
                       % (t['scen'], t['name'], t['difficulty'], t['scen'], t['single_regs'], t['single'][0],
                          t['skirmish'][0])),
        t['campaign'][0]: ('{ extern int ra2_test_map_single_active(void); '
                           'if (ra2_test_map_single_active()) goto L_%08X; } '
                           '/* FA2EX Test Map: the staged mission, not the campaign\'s, run_lift.py test_map_patches */'
                           % t['file'][0]),
        t['dialog'][0]: ('@replace:{ extern int ra2_test_map_pending(void); if (ra2_test_map_pending()) {\n'
                         '#include "test_map_fill.inc"\n'
                         '    } else RECOMP_CALL(sub_%08X); } /* FA2EX Test Map: the dialog\'s work, run_lift.py test_map_patches */'
                         % t['dialog'][1]),
        t['end'][0]: ('@replace:{ extern int ra2_test_map_done(void); if (!ra2_test_map_done()) RECOMP_CALL(sub_%08X); } '
                      '/* FA2EX Test Map: no score screen, run_lift.py test_map_patches */' % t['end'][1]),
        # Every way out of a test match (its end, Abort Mission, a mission's Quit) comes back to
        # Main_Game's second Select_Game call: the page gets testMapDone and no menu opens.
        t['again'][0]: ('@replace:{ extern int ra2_test_map_hold(void); if (!ra2_test_map_hold()) RECOMP_CALL(sub_%08X); } '
                        '/* FA2EX Test Map: back to FA2EX, not to the menus, run_lift.py test_map_patches */'
                        % t['again'][1]),
        # Select_Game returns once the scenario has loaded: the page drops its loading screen.
        t['first'][0]: ('@replace:{ RECOMP_CALL(sub_%08X); { extern void ra2_test_map_loaded(void); ra2_test_map_loaded(); } } '
                        '/* FA2EX Test Map: the map has loaded, run_lift.py test_map_patches */'
                        % t['first'][1]),
        # [Settings] RevealMap=1: Read_Scenario's own no-shroud reveal, whatever the Rules byte says.
        rv[0]: ('{ extern int ra2_test_map_reveal(void); if (ra2_test_map_reveal()) { %secx = 0x%08Xu; '
                'RECOMP_CALL(sub_%08X); } } /* FA2EX Test Map: RevealMap, run_lift.py test_map_patches */'
                % ('PUSH32(esp, 0u); ' if rv[5] else '', rv[4], rv[3])),
    }
    if st:
        # RA2 [Settings] Start=: the human's house takes that start; until it does, the start is
        # held back from the AI houses (marked taken, so they pick around it). The early return
        # leaves the registers as the picker's own exit does (0x5B79E4..0x5B79F9): eax the out
        # pointer, edx the cell, ecx the list, esi the index.
        patches[st['site'][0]] = (
            '{ extern int ra2_test_map_start(void); extern int ra2_test_map_held(int); '
            'const int tm_s = ra2_test_map_start(); const uint32_t tm_list = MEM32(ebp + 0x10u); '
            'if (tm_s >= 0 && (int32_t)tm_s < (int32_t)MEM32(tm_list + 0x10u)) { '
            'const uint32_t tm_house = MEM32(MEM32(0x%08Xu) + 4u * MEM32(ebp + 0xCu)); '
            'const uint32_t tm_taken = MEM32(ebp + 0x14u); uint32_t tm_human = 0; '
            'if (tm_house) { ecx = tm_house; RECOMP_CALL(sub_%08X); tm_human = LO8(eax); } '
            'if (tm_human && (!MEM8(tm_taken + (uint32_t)tm_s) || ra2_test_map_held(-1))) { '
            'MEM8(tm_taken + (uint32_t)tm_s) = 1; ra2_test_map_held(0); '
            'ecx = MEM32(tm_list + 4u); edx = MEM32(ecx + 4u * (uint32_t)tm_s); esi = (uint32_t)tm_s; '
            'eax = MEM32(ebp + 8u); MEM32(eax) = edx; '
            'edi = POP32_VAL(esp); esi = POP32_VAL(esp); ebx = POP32_VAL(esp); esp = ebp; ebp = POP32_VAL(esp); '
            'RECOMP_FLAGS_OUT(); esp += 20; { RECOMP_REGS_OUT(); return; } } '
            'if (!tm_human && !MEM8(tm_taken + (uint32_t)tm_s)) { MEM8(tm_taken + (uint32_t)tm_s) = 1; ra2_test_map_held(1); } } } '
            '/* FA2EX Test Map: RA2 Start=, run_lift.py test_map_patches */' % (st['houses'], st['human'][1]))
    return patches


# Red Alert 2 itself (game.exe, the same install) is a second target: its own
# catalog in work/game, its lift in src/recomp/gen_game, its own seeds, hooks
# and patches. Everything address-bound the host needs comes to it through
# recomp_target.h, written beside the lifted C.
RUN_SEEDS_GAME = [
    0x00524FF0,   # a static constructor (the _initterm table at 0x007C9000)
    0x007492D0,   # a callback named only by an immediate (0x007458D8: mov edx, 0x7492d0)
]
HOOKS_GAME = {
    0x004068F0: 'debuglog',            # the bare-ret debug printf, 1,592 callers
}

# Red Alert 2's menus at 800x600, like Yuri's Revenge (docs/resolution.md, the
# plan in docs/ra2-resolution-plan.md). The mode toggle [Video] AllowModeToggle
# (byte 0xA40D0B) is read from the INI in two places; both force it on. With it
# on, the shell is 800x600 (Startup's 0x006901B1 path), the switch back to the
# shell goes to 800x600 (three copies, at 0x0065D92B, 0x0065DF5C and 0x0065E6D2),
# and the Options dialog only stores a size (its native branch at 0x0054276B).
# The INI size (0xA40B38/3C) is left as the INI gives it: the match-start switch
# at 0x0065BF98 still goes to that size. Each site is checked by its bytes
# first; a different build gets no patches at all.
RA2_SHELL_SITES = {
    # Each site: the bytes of the instruction the patch lands on (checked).
    'toggle_ini': (0x0068E9D9, 'a20b0d a400'),       # mov [AllowModeToggle], al (INI read at startup)
    'toggle_options': (0x005D8E2D, 'a20b0d a400'),   # mov [AllowModeToggle], al (Options load)
    'shell_height': (0x006901B1, 'be90010000'),      # mov esi, 0x190 (the toggle-on shell's size)
}
# The three copies of the switch back to the shell (0x0065D92B, 0x0065DF5C,
# 0x0065E6D2). Each: the width compare at cmp_w (`cmp [0x839648], 0x280`) with
# its je, the height compare at cmp_h (`cmp [0x83964C], 0x1E0`) with its jle, and
# four mov immediates: the first pair sets edx and ecx for the call to 0x5434E0
# to 640x400 (or 640x480); the second pair is its retry. done is the label the
# switch skips to.
RA2_SHELL_SWITCH_BACK = (
    dict(cmp_w=0x0065D934, je=0x0065D93E, cmp_h=0x0065D940, jle=0x0065D94A, done=0x0065D97B,
         movs=((0x0065D959, 'edx', 0x190), (0x0065D95E, 'ecx', 0x280),
               (0x0065D96C, 'edx', 0x1E0), (0x0065D971, 'ecx', 0x280))),
    dict(cmp_w=0x0065DF65, je=0x0065DF6F, cmp_h=0x0065DF71, jle=0x0065DF7B, done=0x0065DFAC,
         movs=((0x0065DF8A, 'edx', 0x190), (0x0065DF8F, 'ecx', 0x280),
               (0x0065DF9D, 'edx', 0x1E0), (0x0065DFA2, 'ecx', 0x280))),
    dict(cmp_w=0x0065E6DC, je=0x0065E6E6, cmp_h=0x0065E6E8, jle=0x0065E6F2, done=0x0065E723,
         movs=((0x0065E701, 'edx', 0x190), (0x0065E706, 'ecx', 0x280),
               (0x0065E714, 'edx', 0x1E0), (0x0065E719, 'ecx', 0x280))),
)
# The shell's size: 800 x 600 (0x320 x 0x258), what Yuri's shell uses.
RA2_SHELL_W, RA2_SHELL_H = 0x320, 0x258
RA2_SHELL_TAG = '/* remaster: shell 800x600, run_lift.py ra2_shell_patches */'


# [Video] AllowHiResModes: the Options load stores it into the options object
# (esi + 0x29, 0xA40B41) at 0x005D8DF3. Forced on, the resolution list keeps
# every size up to 4096 (the readers are 0x00542A56, 0x00543D4B and friends).
RA2_HIRES_SITE = (0x005D8DF3, '884629')            # mov byte ptr [esi + 0x29], al


# Online play's resolution range (docs/ra2-resolution-plan.md, step 3). The
# join check sub_00745780 (wonline.cpp) reads the room's flags at [room + 0x20]:
# 0x400 (ResolutionLimited800) caps the width at 800, 0x200 (ResolutionLimited640)
# at 640, neither at 1024. The plan's new range: 0x400 and neither allow 1920
# (1920x1080), 0x200 allows 1024 (1024x768). The shipping exe skips the check with
# an unconditional jump (0x007457CC); the real check replaces it, and a width over
# the limit is clamped quietly (the width compared is the match size, 0xA40B38, when the
# mode toggle is on: the shell is always 800 wide, which no limit would ever catch): the size is stored for the next game (the live
# switch is not run), and the join is accepted. At match start an online game's
# size is held to 1024x768 .. 1920x1080 (0x0065BF98; session type 4 is the online
# lobby, read by sub_00755CD0).
RA2_ONLINE_SITES = {
    # va: (hex of the instruction the patch lands on, what it is)
    'limit_800': (0x007457AA, 'bb20030000'),          # mov ebx, 0x320 (ResolutionLimited800)
    'limit_and': (0x007457BA, '2580feffff'),          # and eax, 0xfffffe80
    'limit_add': (0x007457BF, '0500040000'),          # add eax, 0x400
    'jmp_check': (0x007457CC, 'e9'),                  # jmp 0x745895 (the skipped comparison)
    'size_edi':  (0x00745859, '8bd7'),                # mov edx, edi
    'live_call': (0x0074585B, 'e8'),                  # call 0x543a70 (the live display switch)
    'after_jle': (0x00745889, '7e0a'),                # jle 0x745895 (after the clamp)
    'match_w':   (0x0065BF98, 'a1380ba400'),          # mov eax, [0xa40b38] (match-start size)
}
RA2_ONLINE_TARGETS = {
    'jmp_check': 0x00745895,
    'live_call': 0x00543A70,
    'after_jle': 0x00745895,
}
RA2_ONLINE_LABELS = {'clamp': 0x0074582A, 'accept': 0x00745895}


# Yuri's Revenge's online resolution option (docs/hires.md).
#
# The Create Game dialog's "Limit screen resolution" checkbox (control 0x71E,
# [MultiPlayer] WOLLimitResolution in RA2MD.INI) is the room's only resolution
# control. The stock game force-clears the option when the host's match width is
# 1024 or more, disables the checkbox at that size, and publishes 640/800 caps.
# That is why a normal room (option off) still advertised no bits and every
# guest was compared against the stock 1024 default.
#
# New behaviour:
#  - the option can be enabled at any host size (force-off and the two dialog
#    width gates are removed);
#  - when it is on, the room publishes 0x400 (the remaster's 1920 bit) and the
#    host's own match size (0xA8EB84) is clamped to 1920x1080 and saved;
#  - a guest whose match size is above 1920 gets the stock prompt, whose text
#    is rewritten from 640x480/800x600 to 1920x1080 by
#    ra2_wol_limit_message (src/runtime/woltext.c); Yes stores 1920x1080 and
#    saves it, No aborts the join as before;
#  - a room with neither flag has no cap and no prompt: the join check accepts
#    immediately, so a normal game never asks the guest to lower its size.
YR_ONLINE_SITES = {
    # va: (hex of the instruction the patch lands on, what it is)
    'flag_load': (0x0078997B, '8b4720'),               # mov eax, [edi + 0x20] (room flags)
    'limit_800': (0x00789988, 'be20030000'),           # mov esi, 0x320
    'limit_and': (0x00789998, '2580feffff'),           # and eax, 0xfffffe80
    'limit_add': (0x0078999D, '0500040000'),           # add eax, 0x400
    'cmp_width': (0x007899A4, '393584eba800'),         # cmp [0xa8eb84], esi
    'jle_accept': (0x007899AA, '0f8e'),                # jle 0x789a58
    'message_push': (0x007899E1, '50'),                # push eax (the CSF prompt)
    'yes_clamp': (0x00789A08, '8bc6b960'),             # mov eax, esi; mov ecx, 0xa8eb60
    'force_off': (0x00789B79, '7c07c60540b5a80000'),   # jl; mov byte [0xa8b540], 0
    'publish': (0x00789DA8, '8b1584eba800'),           # mov edx, [0xa8eb84]
    'dialog_enable': (0x0078DF75, '52'),               # push edx (EnableWindow arg)
    'dialog_check': (0x0078DF84, '8a44241c'),          # mov al, [esp + 0x1c]
}
# ('rel32'/'rel8', target) for the two stock branches the patch relies on.
YR_ONLINE_TARGETS = {'jle_accept': ('rel32', 0x00789A58),
                     'force_off': ('rel8', 0x00789B82)}


# The start-up order of the animated logo and the "Loading..." boot screen is
# a remaster setting: boot screen first is Red Alert 2's stock order, logo first
# is Yuri's Revenge's. Both editions get both orders at run time; the host's
# [present] startup setting (ra2_startup_logo_first) selects one. Yuri's stock
# logo runs early, before the loading work; boot-first moves it to the intro
# call, so the boot screen stays up while the game loads and the order becomes
# boot screen -> logo -> intro -> main menu.
YR_STARTUP_ORDER = {
    'logo': (0x0052C5EE, 0x005BED40),      # call sub_005BED40 (EA_WWLOGO)
    'boot': (0x0052C5F3, 0x005312A0),      # call sub_005312A0 (LoadingEx boot screen)
    'setup': (0x0052C5E0, '8bd5'),         # mov edx, ebp: insert the boot screen before this
    'after': (0x0052C5F8, '68105f8200'),   # push "Init Campaigns\n": the label after the logo
    'intro': (0x0052CA65, 0x0052CB50),     # call sub_0052CB50 (intro)
}
RA2_STARTUP_ORDER = {
    'boot': (0x00511808, 0x00516560),      # call sub_00516560 (LoadingEx boot screen)
    'logo': ((0x0051269A, 0x005A02D0, 0x0051269F, '8bd3'),    # logo, then mov edx, ebx
             (0x005126BB, 0x005A02B0, 0x005126C0, '8bd3'),    # logo, then mov edx, ebx
             (0x005126EE, 0x005A02D0, 0x005126F3, 'b201')),   # logo, then mov dl, 1
}
STARTUP_DECL = ('{ extern int ra2_startup_logo_first(void); '
                'extern int ra2_startup_take_boot_screen(void); ')


def _call_matches(code, cs, site, target):
    raw = code[site - cs:site - cs + 5]
    return raw[:1] == b'\xe8' and site + 5 + int.from_bytes(raw[1:5], 'little', signed=True) == target


def yr_startup_order_patches(code, cs):
    """Yuri's Revenge plays the boot screen and logo in the configured order.

    Stock is logo (0x0052C5EE), then the LoadingEx boot screen (0x0052C5F3).
    With logo-first selected that stays; otherwise the boot screen is called
    before the logo's argument setup and the later call is skipped. Every site
    is checked first, so a different build keeps the stock order.
    """
    if not _call_matches(code, cs, *YR_STARTUP_ORDER['logo']) or \
       not _call_matches(code, cs, *YR_STARTUP_ORDER['boot']):
        print('[*] yr_startup_order_patches: the start-up calls do not match this build; no order patch')
        return {}
    setup, setup_bytes = YR_STARTUP_ORDER['setup']
    after, after_bytes = YR_STARTUP_ORDER['after']
    if code[setup - cs:setup - cs + 2] != bytes.fromhex(setup_bytes):
        print('[*] yr_startup_order_patches: the edx setup does not match this build; no order patch')
        return {}
    if code[after - cs:after - cs + 5] != bytes.fromhex(after_bytes):
        print('[*] yr_startup_order_patches: the Init Campaigns push does not match this build; no order patch')
        return {}
    if not _call_matches(code, cs, *YR_STARTUP_ORDER['intro']):
        print('[*] yr_startup_order_patches: the intro call does not match this build; no order patch')
        return {}
    return {
        # Boot-first: draw the boot screen, then jump past the logo. The logo
        # plays at the intro site (0x0052CA65) after the loading work.
        setup: ('@replace:' + STARTUP_DECL +
                'if (!ra2_startup_logo_first()) { RECOMP_CALL(sub_005312A0); RECOMP_FLAGS_IN(); '
                'goto L_ra2_startup_after_logo; } } edx = ebp; '
                '/* remaster: configurable start-up order, run_lift.py yr_startup_order_patches */'),
        YR_STARTUP_ORDER['boot'][0]: ('@replace:' + STARTUP_DECL +
                                      'if (ra2_startup_logo_first()) { RECOMP_CALL(sub_005312A0); '
                                      'RECOMP_FLAGS_IN(); } }'),
        after: ('@replace:L_ra2_startup_after_logo: PUSH32(esp, 0x00825F10u); /* 0x0052C5F8: '
                'push "Init Campaigns\\n" */'),
        # Boot-first: the logo now plays after the loading work, before the intro.
        YR_STARTUP_ORDER['intro'][0]: ('@replace:{ extern int ra2_startup_logo_first(void); '
                                       'if (!ra2_startup_logo_first()) { edx = ebp; ecx = 0x00825F20u; '
                                       'PUSH32(esp, ebx); PUSH32(esp, 1); PUSH32(esp, 1); PUSH32(esp, 1); '
                                       'RECOMP_CALL(sub_005BED40); RECOMP_FLAGS_IN(); } } '
                                       'RECOMP_CALL(sub_0052CB50);'),
    }


def ra2_startup_order_patches(code, cs):
    """Red Alert 2 plays the boot screen and logo in the configured order.

    Stock is the boot screen (0x00511808) early, then the logo. With logo-first
    selected the early call is skipped and the boot screen is played after the
    logo, before the intro. The boot screen plays once per start-up, whichever
    path reaches it first.
    """
    if not _call_matches(code, cs, *RA2_STARTUP_ORDER['boot']):
        print('[*] ra2_startup_order_patches: the boot-screen call does not match this build; no order patch')
        return {}
    patches = {
        RA2_STARTUP_ORDER['boot'][0]: (
            '@replace:' + STARTUP_DECL +
            'if (!ra2_startup_logo_first()) { RECOMP_CALL(sub_00516560); RECOMP_FLAGS_IN(); } } '
            '/* remaster: configurable start-up order, run_lift.py ra2_startup_order_patches */'),
    }
    for logo, target, after, after_bytes in RA2_STARTUP_ORDER['logo']:
        if not _call_matches(code, cs, logo, target) or code[after - cs:after - cs + 2] != bytes.fromhex(after_bytes):
            print('[*] ra2_startup_order_patches: a logo site does not match this build; no order patch')
            return {}
        patches[after] = (
            '@replace:' + STARTUP_DECL +
            'if (ra2_startup_logo_first() && ra2_startup_take_boot_screen()) '
            '{ RECOMP_CALL(sub_00516560); RECOMP_FLAGS_IN(); } } ' +
            ('edx = ebx;' if after_bytes == '8bd3' else 'SET_LO8(edx, 1);'))
    return patches


# The intro is on by default and the launcher's Skip intro turns it off, for
# both editions, whatever [Intro] Play says in the INI. The two games test that
# INI flag with one conditional at the start of the intro path; the conditional
# becomes a host query. The logo is outside it and still plays.
INTRO_SITES = {
    'gamemd': (0x0052CB57, '7415', 0x0052CB6E),   # je 0x52cb6e (test [0xA8E960], 4)
    'game':   (0x00512674, '755d', 0x005126D3),   # jne 0x5126d3 (test [0xA40920], 4)
}


# The game INI's [Intro] Play is authoritative (the launcher writes it), so this
# patch is no longer applied; it stays for the lift tests.
def intro_patches(code, cs, target):
    site, raw, label = INTRO_SITES[target]
    if code[site - cs:site - cs + 2] != bytes.fromhex(raw):
        print('[*] intro_patches: the intro branch at 0x%08X does not match this build; no intro patch' % site)
        return {}
    return {site: ('@replace:{ extern int ra2_intro_enabled(void); '
                   'if (!ra2_intro_enabled()) goto L_%08X; } '
                   '/* remaster: configurable intro, run_lift.py intro_patches */' % label)}


def yr_online_patches(code, cs):
    """Yuri's Revenge's 1920 online cap and its optional prompt (see YR_ONLINE_SITES).

    Every site is checked by its bytes first; the branches' displacements must
    reach their stock targets. A different build gets no patches."""
    def at(va, hexbytes):
        raw = bytes.fromhex(hexbytes)
        return code[va - cs:va - cs + len(raw)] == raw

    checks = [at(va, shape) for name, (va, shape) in YR_ONLINE_SITES.items()
              if name not in YR_ONLINE_TARGETS]
    for name, (kind, target) in YR_ONLINE_TARGETS.items():
        va = YR_ONLINE_SITES[name][0]
        if kind == 'rel32':
            rel = int.from_bytes(code[va - cs + 2:va - cs + 6], 'little', signed=True)
            checks.append(at(va, YR_ONLINE_SITES[name][1]) and va + 6 + rel == target)
        else:
            rel = int.from_bytes(code[va - cs + 1:va - cs + 2], 'little', signed=True)
            checks.append(at(va, YR_ONLINE_SITES[name][1]) and va + 2 + rel == target)
    if not all(checks):
        print('[*] yr_online_patches: a site does not match this build; no online patches')
        return {}

    tag = '/* remaster: online resolution range, run_lift.py yr_online_patches */'
    sites = YR_ONLINE_SITES
    return {
        # No resolution bits: a normal room is uncapped and never prompts.
        # Otherwise every limited room means 1920 wide, whatever bit it set.
        sites['flag_load'][0]: ('@replace:eax = MEM32(edi + 0x20); '
                                'if (!(eax & 0x600u)) goto L_00789A58; '
                                'esi = 0x780u; goto L_007899A4; ' + tag),
        # The stock prompt names 640x480/800x600. Rewrite the looked-up text
        # (its own encoding is preserved) before it is handed to the dialog.
        sites['message_push'][0]: ('@replace:{ extern const uint16_t *ra2_wol_limit_message(const uint16_t *); '
                                   'eax = (uint32_t)(uintptr_t)ra2_wol_limit_message((const uint16_t *)(uintptr_t)eax); } '
                                   'PUSH32(esp, eax); ' + tag),
        # Yes: store the remaster size and save it, then continue to the
        # stock re-check (which now passes) and the join.
        sites['yes_clamp'][0]: ('@replace:{ MEM32(0x00A8EB84) = 0x780u; MEM32(0x00A8EB88) = 0x438u; '
                                'ecx = 0x00A8EB60u; RECOMP_CALL(sub_005FAD10); RECOMP_FLAGS_IN(); } '
                                'goto L_00789A3E; ' + tag),
        # The option survives at 1024+ instead of being cleared.
        sites['force_off'][0]: '@replace:goto L_00789B82; ' + tag,
        # The room advertises 1920 and the host's own match size is capped too.
        # The reserved value is kept in a local across SaveSettings, which
        # returns in eax (RECOMP_CALL reloads the guest register).
        sites['publish'][0]: ('@replace:{ uint32_t _reserved = eax | 0x400u; '
                              'if ((int32_t)MEM32(0x00A8EB84) > 1920) { '
                              'MEM32(0x00A8EB84) = 0x780u; MEM32(0x00A8EB88) = 0x438u; '
                              'ecx = 0x00A8EB60u; RECOMP_CALL(sub_005FAD10); RECOMP_FLAGS_IN(); } '
                              'eax = _reserved; } goto L_00789DC6; ' + tag),
        # The checkbox is usable at any host size and shows the option's state.
        sites['dialog_enable'][0]: '@replace:PUSH32(esp, 1); ' + tag,
        sites['dialog_check'][0]: '@replace:SET_LO8(eax, 0); ' + tag,
    }
    theme = sites.get('theme')
    if theme and at(*theme):
        out[theme[0]] = ('@replace:if (MEM32(esi + 0x24) == 0) goto L_%08X; '
                         'ecx = MEM32(esi + 0x24); %s'
                         % (sites['theme_target'], tag))
    return out


# World Domination (RA2, YR). The faction screen's window proc only reads
# WM_NCHITTEST for its hover and click: [this+0xC] is set by that hit test and
# WM_LBUTTONUP commits it. win32hle now sends WM_NCHITTEST, but a client can
# also deliver only WM_MOUSEMOVE (and the child dialog's client coordinates
# are the 0,0-based ones the hit test expects), so route a mouse move and the
# button-down through the same hit test as well (a click without a prior move
# still sets the side it commits). The other site skips the stock 640x480 query and
# prompt: the WDT art is 640x480, but the game no longer has to switch the
# display mode (and refuse to enter when the player says No). The WDT dialog
# stays at its native size; the display keeps the player's resolution.
WDT_SITES = {
    'game': {
        'hover': (0x00768B29, '81eb02020000'),       # sub ebx, 0x202 (messages over WM_COMMAND)
        'hover_target': 0x00768A3B,                  # the WM_NCHITTEST hit test
        'resolution': (0x00768EAA, '0f8ea0000000'),  # jle 0x768f50 (the 640 check)
        'resolution_target': 0x00768F50,
        # The WDT screen is authored for 640x480. Skip the "change to 640?"
        # prompt and take the yes path directly. The two INI writes are skipped
        # too: they used to overwrite the player's configured size with
        # 640x480, so the match and logout inherited it.
        'prompt': (0x00768EB0, '6881010000'),
        'prompt_target': 0x00768F07,
        'ini_width': (0x00768F32, '8935380ba400'),
        'ini_height': (0x00768F38, 'c7053c0ba400e0010000'),
        # A territory click commits at WDTSel: [map+0x460] = id. The update path
        # (0x72E389) tracks the pointer and the click handler (0x72E51F) commits
        # it; report both so a late click can retarget the started match.
        'pick_update': (0x0072E389, '898660040000'),
        'pick': (0x0072E51F, '898660040000'),
        'wol_to_game': (0x007690DD, '83fe060f84'),
        # Starting the game switches back to the configured size (the INI width
        # and height the WDT entry deliberately leaves alone). OnGameStart
        # (slot 23) is the deterministic point: it runs for every STARTG.
        'game_start': (0x00761570, '81ec90000000'),
        # Leaving Westwood Online returns to the 800x600 shell menu, whatever
        # the 640 WDT screen left the display at.
        'logout': (0x0075EEB0, '8b44240885c07c09'),
        'current_width': 0x8523E0,
        'mode_set': 0x00543A70,
        'mode_width': 0xA40B38,
        'mode_height': 0xA40B3C,
        # A WDT theme with no song stream leaves [theme+0x24] null; the next
        # song lookup dereferences it and aborts the screen transition.
        'theme': (0x0072A685, '8b4e248b01ff507c'),
        'theme_target': 0x0072A6C0,
        # The WDT map opening is a Bink movie; the page's Bink backend fails on
        # it and the map screen closes before drawing. Skip the movie object.
        'movie': (0x007299C0, '7432'),
        'movie_target': 0x007299F4,
        # The shipped WDT art is the 640 set (472x448 background/overlays). At
        # wider resolutions the loader reads Art_<width>/Art_800, whose assets
        # are not shipped, and the map draws blank. Force the 640 key.
        'art': (0x007295DC, '8b15e0238500'),
        # The WOL game list builds a gt%d.bmp thumbnail for each room. A room
        # with no game type yields a negative index, and the loader returns an
        # invalid bitmap that BSurface copies from (memory access out of bounds
        # on the second login after a WDT match). Skip the surface for gt<0.
        'thumbnail': (0x0075F1CB, 'e870cef2ff'),
        'thumbnail_call': 'BSurface__constructor_0068C040',
    },
    'gamemd': {
        'hover': (0x007AF829, '81eb02020000'),
        'hover_target': 0x007AF73B,
        'resolution': (0x007AFBAA, '0f8ea0000000'),
        'resolution_target': 0x007AFC50,
        'prompt': (0x007AFBB0, '6881010000'),
        'prompt_target': 0x007AFC07,
        'ini_width': (0x007AFC32, '893584eba800'),
        'ini_height': (0x007AFC38, 'c70588eba800e0010000'),
        'pick_update': (0x0076D0D9, '898660040000'),
        'pick': (0x0076D26F, '898660040000'),
        # The same three fixes the RA2 table has, found by the identical byte
        # shapes in the YR build (checked against the YR decompile's layout).
        'wol_to_game': (0x007AFDDD, '83fe060f84'),
        # The game-type menu's skin test (dialogs 0x10E and 0x11C) lists the ids the game draws as
        # its menu buttons; the "World Domination Tour" button (0x6E3) is not among them in YR.
        # The page adds the button to the template (src/web/wdt_menu.c); this makes the game draw it.
        'menu_button': (0x00609612, '3de4060000'),
        'menu_button_target': 0x00609693,
        # The menu dialog's own proc (FUN_007988C0) has no case for the button: this is the switch
        # step after "sub eax, 0x6e2"'s predecessor; 0x6E3 becomes WOLWelcomeChoice 3.
        'menu_proc': (0x00798D50, '2de2060000'),
        'menu_proc_exit': 0x00798DCA,
        # YR looks its World Domination data up under "MD" names (WDTMAPMD.INI, WDTChoiceMD.ini) that
        # no install ships: the art, the maps and the layouts are RA2's wdt.mix, whose files are
        # WDTMAP.INI and WDTChoice.ini. Each push of such a name first rewrites the name in place.
        'ini_names': [(0x0076C45B, '68188e8400', 0x00848E18, 'WDTMAP.INI'),
                      (0x0078825F, '68188e8400', 0x00848E18, 'WDTMAP.INI'),
                      (0x007AFB03, '6864d88400', 0x0084D864, 'WDTChoice.ini')],
        'theme': (0x00769355, '8b4e248b01ff507c'),
        'theme_target': 0x00769390,
        'movie': (0x00768690, '7432'),
        'movie_target': 0x007686C4,
        'game_start': (0x007A7B60, '81ec90000000'),
        'logout': (0x007A5220, '8b44240885c07c09'),
        'current_width': 0x8A00A4,
        'mode_set': 0x00561180,
        'mode_width': 0xA8EB84,
        'mode_height': 0xA8EB88,
        'art': (0x007682AC, '8b15a4008a00'),
        'thumbnail': (0x007A552B, 'e81042f1ff'),
        'thumbnail_call': 'BSurface__constructor_006B9740',
    },
}


def wdt_patches(code, cs, target):
    """World Domination: hover, territory pick and the 640x480 screen.

    WDT is authored for 640x480, so entering it switches the display to 640 and
    leaves the player's configured size alone; starting a game (or logging out)
    then uses that configured size again. Every site is checked by its bytes
    first: a different build gets none."""
    sites = WDT_SITES[target]

    def at(va, hexbytes):
        raw = bytes.fromhex(hexbytes)
        return code[va - cs:va - cs + len(raw)] == raw

    if not all(at(va, shape) for va, shape in
               (sites['hover'], sites['resolution'])):
        print('[*] wdt_patches: a site does not match this build; no World Domination patches')
        return {}
    tag = '/* remaster: World Domination hover and screen mode, run_lift.py wdt_patches */'
    hover_va = sites['hover'][0]
    # Keep the stock 640x480 display switch when WDT opens: the WDT layout, click
    # map and selection screen are authored for 640, and drawing them unscaled in
    # a wide window misplaces the map/selection. The INI writes below are skipped
    # so the switch is temporary (match and logout use the configured size).
    out = {
        hover_va: ('@replace:if (ebx == 0x200u || ebx == 0x201u) goto L_%08X; '
                   'ebx = ebx - 0x202u; %s' % (sites['hover_target'], tag)),
    }
    prompt = sites.get('prompt')
    if prompt and at(*prompt):
        out[prompt[0]] = ('@replace:goto L_%08X; '
                          '/* remaster: WDT switches to 640 without asking, run_lift.py wdt_patches */'
                          % sites['prompt_target'])
    ini_width = sites.get('ini_width')
    if ini_width and at(*ini_width):
        out[ini_width[0]] = ('@replace:/* remaster: keep the configured width, run_lift.py wdt_patches */')
    ini_height = sites.get('ini_height')
    if ini_height and at(*ini_height):
        out[ini_height[0]] = ('@replace:/* remaster: keep the configured height, run_lift.py wdt_patches */')
    pick = sites.get('pick')
    if pick and at(*pick):
        out[pick[0]] = ('@replace:{ extern void ra2_wdt_pick(int); '
                        'MEM32(esi + 0x460) = eax; ra2_wdt_pick((int)eax); } '
                        '/* remaster: report the clicked WDT territory, run_lift.py wdt_patches */')
    pick_update = sites.get('pick_update')
    if pick_update and at(*pick_update):
        out[pick_update[0]] = ('@replace:{ extern void ra2_wdt_pick(int); '
                               'MEM32(esi + 0x460) = eax; ra2_wdt_pick((int)eax); } '
                               '/* remaster: report the hovered WDT territory, run_lift.py wdt_patches */')
    wol_to_game = sites.get('wol_to_game')
    if wol_to_game and at(*wol_to_game):
        out[wol_to_game[0]] = ('@replace:{ extern int ra2_wdt_passive_peer(void); '
                               'if (ra2_wdt_passive_peer()) esi = 6; } '
                               '/* remaster: passive WDT peer takes the WDT start exit, '
                               'run_lift.py wdt_patches */')
    game_start = sites.get('game_start')
    if game_start and at(*game_start):
        width_va = sites['mode_width']
        height_va = sites['mode_height']
        mode_set = sites['mode_set']
        # The WDT entry switched to 640 but kept the configured size in the INI
        # globals. OnGameStart (the sink slot that receives STARTG) switches the
        # display back to it before the game creates its surfaces.
        out[game_start[0]] = (
            '@replace:esp = esp - 0x90u; { extern void sub_%08X(void); '
            'extern int ra2_wdt_take_mode_switch(void); '
            'if (ra2_wdt_take_mode_switch() && MEM32(0x%08Xu) > 0x280u) { '
            'ecx = MEM32(0x%08Xu); edx = MEM32(0x%08Xu); '
            'RECOMP_CALL(sub_%08X); } } /* 0x%08X: sub esp, 0x90 */ '
            '/* remaster: the match starts at the configured size, run_lift.py wdt_patches */'
            % (mode_set, width_va, width_va, height_va, mode_set, game_start[0]))
    logout = sites.get('logout')
    if logout and at(*logout):
        mode_set = sites['mode_set']
        current = sites['current_width']
        out[logout[0]] = (
            '@replace:{ extern void sub_%08X(void); '
            'if (MEM32(0x%08Xu) != 0x320u) { ecx = 0x320u; edx = 0x258u; '
            'RECOMP_CALL(sub_%08X); } } eax = MEM32(esp + 0x8); '
            '/* 0x%08X: mov eax, dword ptr [esp + 8] */ '
            '/* remaster: logout returns to the 800x600 shell, run_lift.py wdt_patches */'
            % (mode_set, current, mode_set, logout[0]))
    theme = sites.get('theme')
    if theme and at(*theme):
        out[theme[0]] = ('@replace:if (MEM32(esi + 0x24) == 0) goto L_%08X; '
                         'ecx = MEM32(esi + 0x24); %s'
                         % (sites['theme_target'], tag))
    menu_button = sites.get('menu_button')
    if menu_button and at(*menu_button):
        # The original compare stays (the jump after it reads its flags); 0x6E3 is accepted first.
        out[menu_button[0]] = ('@replace:if (eax == 0x6E3u) goto L_%08X; '
                               '_flag_a = (uint32_t)(eax); _flag_b = (uint32_t)(0x6E4u); '
                               '_cf = (uint32_t)CMP_B(_flag_a, _flag_b); _flag_k = FK_CMP; '
                               '/* remaster: the WDT menu button is a menu button in YR too, run_lift.py wdt_patches */'
                               % sites['menu_button_target'])
    for va, shape, name_va, name in sites.get('ini_names', ()):
        if at(va, shape):
            writes = ''.join('MEM8(0x%08XU) = 0x%02X; ' % (name_va + i, c) for i, c in enumerate(name.encode() + b'\0'))
            out[va] = ('@replace:' + writes + 'PUSH32(esp, 0x%08XU); ' % name_va +
                       '/* remaster: YR reads the RA2 WDT data files, run_lift.py wdt_patches */')
    menu_proc = sites.get('menu_proc')
    if menu_proc and at(*menu_proc):
        # 0x6E3 answers like the 0x771 case beside it (store the choice, hand the id to the control
        # object); every other id takes the original compare so the jumps after it still work.
        out[menu_proc[0]] = ('@replace:if (eax == 0x6E3u) { MEM32(0xA8B244) = 3; eax = MEM32(ecx); '
                             'PUSH32(esp, 0x6E3u); PUSH32(esp, esi); RECOMP_THAI_ICALL(MEM32(eax + 0x4)); '
                             'RECOMP_FLAGS_IN(); goto L_%08X; } '
                             '_flag_a = (uint32_t)(eax); _flag_b = (uint32_t)(0x6E2u); '
                             '_cf = (uint32_t)CMP_B(_flag_a, _flag_b); eax = eax - 0x6E2u; _flag_k = FK_CMP; '
                             '/* remaster: the WDT menu button works in YR too, run_lift.py wdt_patches */'
                             % sites['menu_proc_exit'])
    movie = sites.get('movie')
    if movie and at(*movie):
        out[movie[0]] = ('@replace:goto L_%08X; '
                         '/* remaster: skip the WDT opening Bink movie, run_lift.py wdt_patches */'
                         % sites['movie_target'])
    art = sites.get('art')
    if art and at(*art):
        out[art[0]] = ('@replace:edx = 0x280u; '
                       '/* remaster: WDT uses the shipped 640 art set, run_lift.py wdt_patches */')
    thumbnail = sites.get('thumbnail')
    if thumbnail and at(*thumbnail):
        out[thumbnail[0]] = (
            '@replace:if ((int32_t)esi >= 0 && (int32_t)edx >= 0) { RECOMP_CALL(%s); } '
            '/* remaster: no gt<0 thumbnail surface, run_lift.py wdt_patches */'
            % sites['thumbnail_call'])
    return out


# Leaving a match from the reconnection screen's "Leave Game" button skips the
# score screen, the path that switches the display back to the 800x600 shell.
# The WOL lobby and the menus that follow then stay at the match size. The
# reconnection dialog's state is 2 when the player leaves (cmp [state], 2);
# Wait_For_Players returns 8 or 9 from that path, and the display size is put
# back just before either return. The mode setter is the same one the score
# screen's "Toggle display mode back to shell res" uses.
RECONNECT_LEAVE = {
    'game': dict(
        state=(0x006251FB, '833dd05eab0002'),            # cmp dword [0xAB5ED0], 2
        returns=((0x00625E03, 0x0062E840), (0x00625E1A, 0x0062E840)),   # return 8, return 9
        width=0x008523E0, height=0x008523E4,             # the current display size
        mode_set=0x005434E0),                            # "About to set video mode"
    'gamemd': dict(
        state=(0x00648CFB, '833d6844b00002'),            # cmp dword [0xB04468], 2
        returns=((0x00649903, 0x006523A0), (0x0064991A, 0x006523A0)),
        width=0x008A00A4, height=0x008A00A8,
        mode_set=0x00560BF0),
}


def reconnect_patches(code, cs, target):
    """Return to the 800x600 shell when a match is left from the reconnection
    screen (RECONNECT_LEAVE). Every site is checked by its bytes first: a
    different build gets no patches."""
    t = RECONNECT_LEAVE[target]

    def at(va, raw):
        return code[va - cs:va - cs + len(raw)] == raw

    def call_bytes(va, fn):
        return b'\xe8' + (fn - (va + 5)).to_bytes(4, 'little', signed=True)

    state_va, state_raw = t['state']
    if not at(state_va, bytes.fromhex(state_raw)):
        print('[*] reconnect_patches: the leave state does not match this build; no patch')
        return {}
    for va, fn in t['returns']:
        if not at(va, call_bytes(va, fn)):
            print('[*] reconnect_patches: a leave return does not match this build; no patch')
            return {}
    tag = ('/* remaster: leaving a match from the reconnection screen returns to '
           'the 800x600 shell, run_lift.py reconnect_patches */')
    body = ('if (MEM32(0x%08Xu) != 0x%Xu || MEM32(0x%08Xu) != 0x%Xu) { ecx = 0x%Xu; edx = 0x%Xu; '
            'RECOMP_CALL(sub_%08X); } %s')
    return {va: body % (t['width'], RA2_SHELL_W, t['height'], RA2_SHELL_H,
                        RA2_SHELL_W, RA2_SHELL_H, t['mode_set'], tag)
            for va, _fn in t['returns']}


# Live resize (browser): a size chosen during a match applies at once, not at the next
# match. The game loop's top-level call of Main_Loop (Conquer.CPP) is the safe point: one
# frame has finished, and no modal menu or network wait loop is running. There the host
# (src/web/settings.c, ra2_live_resize_due) says whether a new size is waiting; if so the
# patch does what Start_Scenario does at match start (0x00683DF3): the mode switch, which
# rebuilds every screen surface, the tactical view and the sidebar, then the release of
# the screen-sized caches. Main_Loop's result in eax is kept for the test that follows.
#
# The switch also deletes the mouse object (WWMouseClass) and makes a new one, which starts
# released. At match start Start_Scenario captures it later; here nothing did, so the page,
# which holds Pointer Lock only while the game's mouse is captured, let the pointer go and
# showed the browser's arrow. A mouse captured before the switch is captured again after
# it: Capture_Mouse, the class's slot 6 (+0x18); +0x10 is its captured byte.
#
# One thing the match-start switch never needed: the command bar's rectangle set
# (0xB0FC30..0xB0FC6C, built by sub_0072FC60 for the options' size) is built in the menus
# for the size the match will have, so it already fits when a match starts. During a match
# it still describes the old size: the bar and its two buttons stayed at the old y (a
# 1280x720 -> 1600x900 switch left them at y 688, below the picture's 868). So before the
# switch the set is freed (sub_00730530) and built for the new size, the pair the menus'
# layout (sub_0072F350) uses; the switch's TabClass placement then reads the new set.
# The bar's own one-time init (MouseClass slot 53, 0x006D02B0, from 0x006D0304 on) also
# copies four values out of the set: its y (0xB0CC24), width (0xB0CC38), width less the
# button art's (0xB0CD10) and left edge (0xB0CC2C). That init loads the sidebar's art
# too and is not for a running match, so its arithmetic is repeated here.
LIVE_RESIZE = {
    'gamemd': dict(
        loop=(0x0048CE8A, 0x0055D360),              # call Main_Loop in the game loop
        scenario=(0x00683DF3, 0x00560BF0),          # Start_Scenario's mode switch
        checks=((0x00683DF8, 0x0072DEF0),           # Start_Scenario: the caches after the switch
                (0x0072F35A, 0x00730530), (0x0072F415, 0x0072FC60)),  # sub_0072F350: free, build
        # Before the switch: the bar's rectangle set for the new size, then the bar's
        # one-time init arithmetic (0x006D0304..0x006D037D: the set's rects are x, y, w,
        # h; 0xB0C148 is Button00.SHP). After it: the caches, as Start_Scenario does.
        before=('RECOMP_CALL(sub_00730530); RECOMP_FLAGS_IN(); '
                'ecx = MEM32(0x00A8EB84u); edx = MEM32(0x00A8EB88u); RECOMP_CALL(sub_0072FC60); RECOMP_FLAGS_IN(); '
                '{ uint32_t _r = MEM32(0xB0FC68u), _w = MEM32(_r + 8u); '
                'MEM32(0xB0CC2Cu) = MEM32(MEM32(0xB0FC6Cu)) - MEM32(0xB0CB54u) * _w; '
                'MEM32(0xB0CD10u) = _w - (uint32_t)(int32_t)(int16_t)MEM16(MEM32(0xB0C148u) + 2u); '
                'MEM32(0xB0CC24u) = MEM32(MEM32(0xB0FC58u) + 4u); MEM32(0xB0CC38u) = _w; }'),
        after='RECOMP_CALL(sub_0072DEF0); RECOMP_FLAGS_IN();',
        want=(0x00A8EB84, 0x00A8EB88),              # the options' size (RA2MD.INI [Video])
        now=(0x008A00A4, 0x008A00A8),               # the current display size
        session=0x00A8B238,                         # Session.Type
        mouse=0x00B78164),                          # the mouse object, set by its constructor
    # 'game' (Red Alert 2) is added after RA2_PROFILE_RESET, which it uses.
}


def live_resize_mouse(t):
    """The C that keeps the mouse captured across the switch: (before it, after it)."""
    m = t['mouse']
    return ('uint32_t _mouse = MEM32(0x%08Xu), _captured = _mouse && MEM8(_mouse + 0x10u);' % m,
            '_mouse = MEM32(0x%08Xu); if (_captured && _mouse && !MEM8(_mouse + 0x10u)) { '
            'ecx = _mouse; RECOMP_ICALL(MEM32(MEM32(_mouse) + 0x18u)); RECOMP_FLAGS_IN(); }' % m)


def live_resize_patches(code, cs, target):
    """Apply a pending size during a match (LIVE_RESIZE); browser builds only.

    Checked by bytes first: the loop's call of Main_Loop, Start_Scenario's switch, and
    the other calls the entry relies on (`checks`). A different build gets no patch."""
    t = LIVE_RESIZE.get(target)
    if not t:
        return {}

    def calls(va, fn):
        rel = int.from_bytes(code[va - cs + 1:va - cs + 5], 'little', signed=True)
        return code[va - cs] == 0xE8 and va + 5 + rel == fn

    loop_va, _main_loop = t['loop']
    _scen_va, mode_set = t['scenario']
    if not all(calls(va, fn) for va, fn in (t['loop'], t['scenario']) + tuple(t['checks'])):
        print('[*] live_resize_patches: the game loop, the match-start switch or the layout '
              'it relies on does not match this build; no patch')
        return {}
    w, h = t['want']
    keep = live_resize_mouse(t)
    return {loop_va: (
        '#ifdef __EMSCRIPTEN__\n'
        '    { extern int ra2_live_resize_due(uint32_t, uint32_t, uint32_t, uint32_t, uint32_t); '
        'uint32_t _keep = eax; '
        'if (ra2_live_resize_due(MEM32(0x%08Xu), MEM32(0x%08Xu), MEM32(0x%08Xu), MEM32(0x%08Xu), MEM32(0x%08Xu))) { '
        '%s %s '
        'ecx = MEM32(0x%08Xu); edx = MEM32(0x%08Xu); RECOMP_CALL(sub_%08X); RECOMP_FLAGS_IN(); '
        '%s %s } eax = _keep; }\n'
        '    #endif /* remaster: live resize in a match, run_lift.py live_resize_patches */'
        % (w, h, t['now'][0], t['now'][1], t['session'],
           keep[0], t['before'], w, h, mode_set, t['after'], keep[1]))}


# Live resize with the in-game menu open (Yuri's Revenge, browser). The menu of a skirmish
# or campaign (dialog 0xB5, sub_004F10E0) runs its own loop inside Main_Loop's special-
# dialog step, so the game-loop check above waits until it closes. In that loop the map is
# not drawn and the dialog keeps the layout it was made with. So when a size is due at the
# loop's step (0x004F115D): the menu is destroyed, the switch runs as in the game loop
# (LIVE_RESIZE's before, switch, after), the map is drawn whole once (its redraw flag at 2,
# then GScreenClass::Render, as Main_Loop does), and the menu is made again the way
# sub_004F10E0 makes it (0x004F1129..0x004F1150): the same dialog and proc, the result
# variable at [esp+4] stored as its DWL_USER, the new window in esi. Options, Save, Load
# and Abort's confirm run loops of their own; a size chosen there applies back in the menu.
LIVE_RESIZE_MENU = dict(
    step=(0x004F115D, 0x00623120),                  # the menu loop's call of its step
    checks=((0x004F1135, 0x00622650), (0x004F1150, 0x00622800),  # create, show
            (0x004F117A, 0x00622720), (0x0055D84F, 0x004F4480)),  # destroy; Main_Loop's render
    # push 0; mov edx, 0x4F11B0 (the proc); mov ecx, 0xB5; then SetWindowLongA's call
    shapes=((0x004F1129, '6a00bab0114f00b9b5000000'), (0x004F1148, 'ff1570147e00')),
    sessions=(0, 5),                                # campaign, skirmish: the 0xB5 menu
    map=0x0087F7E8, redraw=0x004F42F0, render=0x004F4480)


def live_resize_menu_patches(code, cs):
    """Apply a pending size while Yuri's in-game menu is open (LIVE_RESIZE_MENU).

    Checked by bytes first, with the game-loop patch's own checks; a different build gets
    no patch."""
    t, m = LIVE_RESIZE['gamemd'], LIVE_RESIZE_MENU

    def calls(va, fn):
        rel = int.from_bytes(code[va - cs + 1:va - cs + 5], 'little', signed=True)
        return code[va - cs] == 0xE8 and va + 5 + rel == fn

    sites = (t['loop'], t['scenario'], m['step']) + tuple(t['checks']) + m['checks']
    if not (all(calls(va, fn) for va, fn in sites)
            and all(code[va - cs:va - cs + len(bytes.fromhex(s))] == bytes.fromhex(s)
                    for va, s in m['shapes'])):
        print('[*] live_resize_menu_patches: the in-game menu or the switch does not match '
              'this build; no patch')
        return {}
    w, h = t['want']
    s = t['session']
    keep = live_resize_mouse(t)
    return {m['step'][0]: (
        '#ifdef __EMSCRIPTEN__\n'
        '    { extern int ra2_live_resize_due(uint32_t, uint32_t, uint32_t, uint32_t, uint32_t); '
        'uint32_t _keep = eax, _session = MEM32(0x%08Xu); '
        'if ((_session == %du || _session == %du) && '
        'ra2_live_resize_due(MEM32(0x%08Xu), MEM32(0x%08Xu), MEM32(0x%08Xu), MEM32(0x%08Xu), _session)) { '
        'uint32_t _result = esp + 4u; '
        'ecx = esi; RECOMP_CALL(sub_00622720); RECOMP_FLAGS_IN(); '
        '%s %s '
        'ecx = MEM32(0x%08Xu); edx = MEM32(0x%08Xu); RECOMP_CALL(sub_%08X); RECOMP_FLAGS_IN(); '
        '%s %s '
        'ecx = 0x%08Xu; PUSH32(esp, 2u); RECOMP_ICALL(0x%08Xu); RECOMP_FLAGS_IN(); '
        'ecx = 0x%08Xu; RECOMP_ICALL(0x%08Xu); RECOMP_FLAGS_IN(); '
        'PUSH32(esp, 0u); edx = 0x004F11B0u; ecx = 0xB5u; RECOMP_CALL(sub_00622650); RECOMP_FLAGS_IN(); '
        'esi = eax; '
        'if (esi) { PUSH32(esp, _result); PUSH32(esp, 8u); PUSH32(esp, esi); '
        'RECOMP_ICALL(MEM32(0x007E1470u)); ecx = esi; RECOMP_CALL(sub_00622800); RECOMP_FLAGS_IN(); } '
        '} eax = _keep; }\n'
        '    #endif /* remaster: live resize with the in-game menu open, '
        'run_lift.py live_resize_menu_patches */'
        % (s, m['sessions'][0], m['sessions'][1], w, h, t['now'][0], t['now'][1],
           keep[0], t['before'], w, h, t['scenario'][1], t['after'], keep[1],
           m['map'], m['redraw'], m['map'], m['render']))}


def ra2_online_patches(code, cs):
    """Red Alert 2's online resolution range (see RA2_ONLINE_SITES).

    Every site is checked by its bytes first: the opcodes, and for the jumps and
    the call the target they reach. A different build gets no patches."""
    def at(va, hexbytes):
        raw = bytes.fromhex(hexbytes.replace(' ', ''))
        return code[va - cs:va - cs + len(raw)] == raw

    def rel_target(va, length):
        """The target of the rel32 branch of `length` bytes at va."""
        rel = int.from_bytes(code[va - cs + length - 4:va - cs + length], 'little', signed=True)
        return va + length + rel

    checks = []
    for name in ('limit_800', 'limit_and', 'limit_add', 'size_edi', 'match_w'):
        va, shape = RA2_ONLINE_SITES[name]
        checks.append(at(va, shape))
    va = RA2_ONLINE_SITES['jmp_check'][0]
    checks.append(at(va, 'e9') and rel_target(va, 5) == RA2_ONLINE_TARGETS['jmp_check'])
    va = RA2_ONLINE_SITES['live_call'][0]
    checks.append(at(va, 'e8') and rel_target(va, 5) == RA2_ONLINE_TARGETS['live_call'])
    va = RA2_ONLINE_SITES['after_jle'][0]
    checks.append(at(va, '7e0a'))
    if not all(checks):
        print('[*] ra2_online_patches: a site does not match this build; no online patches')
        return {}

    tag = '/* remaster: online resolution range, run_lift.py ra2_online_patches */'
    sites = RA2_ONLINE_SITES
    out = {
        sites['limit_800'][0]: 'ebx = 0x780u; ' + tag,
        sites['limit_and'][0]: '@replace:eax = eax & 0xFFFFFC80u; ' + tag,
        sites['limit_add'][0]: '@replace:eax = eax + 0x780u; ' + tag,
        # The shipping jump makes the old clamp unreachable here, so the lifter
        # puts it in another C function. Keep the quiet stores and INI save inline
        # instead of jumping to that function's label (or its dialog cleanup).
        sites['jmp_check'][0]: ('@replace:{ uint32_t _w = MEM8(0x00A40D0B) ? MEM32(0x00A40B38) : MEM32(0x008523E0); '
                                'if ((int32_t)_w <= (int32_t)ebx) goto L_%08X; } '
                                '{ esi = (ebx == 0x400u) ? 0x400u : 0x780u; '
                                'edi = (esi == 0x400u) ? 0x300u : 0x438u; '
                                'MEM32(0x00A40B38) = esi; MEM32(0x00A40B3C) = edi; '
                                'ecx = 0x00A40B18u; RECOMP_CALL(sub_005D91B0); RECOMP_FLAGS_IN(); } '
                                'goto L_%08X; %s') % (RA2_ONLINE_LABELS['accept'], RA2_ONLINE_LABELS['accept'], tag),
        # The clamped size, for the next game: 1024x768 for the 1024 limit,
        # else 1920x1080. edx carries the height the store below uses.
        sites['size_edi'][0]: ('esi = (ebx == 0x400u) ? 0x400u : 0x780u; '
                               'edi = (esi == 0x400u) ? 0x300u : 0x438u; edx = edi; ' + tag),
        sites['live_call'][0]: '@replace:eax = 1u; /* stored, not switched live */ ' + tag,
        sites['after_jle'][0]: '@replace:goto L_%08X; %s' % (RA2_ONLINE_LABELS['accept'], tag),
        sites['match_w'][0]: ('{ if (MEM32(0x00A3D298) == 4u) { uint32_t _w = eax, _h = MEM32(0x00A40B3C); '
                              'if (_w < 1024u) _w = 1024u; if (_h < 768u) _h = 768u; '
                              'if (_w > 1920u) _w = 1920u; if (_h > 1080u) _h = 1080u; '
                              'eax = _w; MEM32(0x00A40B38) = _w; MEM32(0x00A40B3C) = _h; } } ' + tag),
    }
    return out


# The "The display mode will be changed..." confirm (dialog 0xD9, Ok/Cancel) that
# a picked size opens. Two callers: the Options resolution combo's change
# (call 0x00542719, proc 0x00542160) and Display Options' Proceed (call
# 0x00543B0C, proc 0x00543C40). Each pushes one argument (0) right before the
# call to 0x005FF610, which pops it (ret 4). The patch pops it too and treats
# the dialog as Ok: Options then stores the picked size (the toggle is forced
# on, so the store-only branch at 0x0054276B runs, not the live switch), and
# Display Options keeps the current mode (its "Keeping display mode" branch).
RA2_CONFIRM_SITES = {
    # name: (call va, expected push 0 before it, result slot offset after the pop)
    'options': (0x00542719, 0x00542705, 0x60),
    'display': (0x00543B0C, 0x00543B0A, 0x10),
}
RA2_CONFIRM_TARGET = 0x005FF610     # the dialog creator both calls reach


def ra2_confirm_patches(code, cs):
    """Skip the 0xD9 size confirm: Ok, no dialog, no live switch (RA2_CONFIRM_SITES).

    Each site is checked by bytes first: the push 0 and the call with its
    rel32 target at RA2_CONFIRM_TARGET. A different build gets no patches."""
    def at(va, hexbytes):
        raw = bytes.fromhex(hexbytes)
        return code[va - cs:va - cs + len(raw)] == raw

    out = {}
    for name, (va, push_va, slot) in RA2_CONFIRM_SITES.items():
        if not at(push_va, '6a00') or not at(va, 'e8'):
            print('[*] ra2_confirm_patches: the %s confirm call does not match this build; no patches' % name)
            return {}
        rel = int.from_bytes(code[va - cs + 1:va - cs + 5], 'little', signed=True)
        if va + 5 + rel != RA2_CONFIRM_TARGET:
            print('[*] ra2_confirm_patches: the %s confirm call targets another function; no patches' % name)
            return {}
        out[va] = ('@replace:{ esp += 4; MEM32(esp + 0x%X) = 1u; eax = 0; } '
                   '/* remaster: the size confirm is Ok, no dialog (run_lift.py ra2_confirm_patches) */' % slot)
    return out



# A saved game never reached the match-start switch (0x0065BF98 is Start_Scenario's);
# its loader (sub_00656A60's caller chain, ending at "LOADING GAME [%s] - Complete")
# runs the whole mission at the shell's 800x600. After the loader's last step
# (call 0x006F30F0, the same call Start_Scenario makes before its switch) the
# same switch runs: when the toggle is on and the INI size differs from the current
# mode, sub_005434E0 goes to it, and the switch back at the end of a game is the
# existing one (RA2_SHELL_SWITCH_BACK).
RA2_LOAD_SITE = 0x00656B1E            # call 0x006F30F0, last step of the saved-game loader
RA2_LOAD_TARGET = 0x006F30F0
RA2_LOAD_AFTER = (0x00656B23, '56')   # push esi: the "LOADING GAME ... Complete" log argument


def ra2_load_patches(code, cs):
    """Switch to the INI size when a saved game has loaded (RA2_LOAD_SITE).

    Checked by bytes first: the call and its target, the push after it. A
    different build gets no patch."""
    def at(va, hexbytes):
        raw = bytes.fromhex(hexbytes)
        return code[va - cs:va - cs + len(raw)] == raw

    va, (after_va, after) = RA2_LOAD_SITE, RA2_LOAD_AFTER
    if not at(va, 'e8') or not at(after_va, after):
        print('[*] ra2_load_patches: the saved-game loader does not match this build; no load patch')
        return {}
    rel = int.from_bytes(code[va - cs + 1:va - cs + 5], 'little', signed=True)
    if va + 5 + rel != RA2_LOAD_TARGET:
        print('[*] ra2_load_patches: the saved-game loader calls another function; no load patch')
        return {}
    return {va: ('if (MEM8(0xA40D0B) != 0u && (MEM32(0x00839648) != MEM32(0x00A40B38) || '
                 'MEM32(0x0083964C) != MEM32(0x00A40B3C))) { uint32_t _keep = eax; '
                 'ecx = MEM32(0x00A40B38); edx = MEM32(0x00A40B3C); RECOMP_CALL(sub_005434E0); '
                 'RECOMP_FLAGS_IN(); ' + RA2_PROFILE_RESET + ' eax = _keep; } '
                 '/* remaster: a loaded game switches to the INI size, run_lift.py ra2_load_patches */')}

# The display profile (sub_006F3650's objects at 0xAC1184.., the layout rectangles
# at 0xAC11B4..0xAC1200: the sidebar at x = width - 168, the bottom bar at y = height - 32)
# is built from the mode of the moment. RA2's own order for a match is the profile
# reset (sub_006F30F0), then the switch to the INI size (sub_005434E0), so the
# profile built for the 800x600 shell outlived the switch: the in-game menu drew its
# sidebar piece at x = 632. Yuri's order is the switch, then the reset. After each
# switch to the match size the profile is torn down and built again for the new mode,
# with the same steps ra2_cache_patches uses. The in-game rectangle set (0xAC11A0.., flag
# 0xAC11B0, sub_006F4620's lazy build) is a second profile with its own rebuild, sub_006F44D0.
RA2_PROFILE_RESET = ('MEM8(0xAC119C) = 1u; RECOMP_CALL(sub_006F30F0); RECOMP_FLAGS_IN(); '
                     'RECOMP_CALL(sub_0051A2B0); RECOMP_FLAGS_IN(); '
                     'RECOMP_CALL(sub_006F3D50); RECOMP_FLAGS_IN(); '
                     'ecx = MEM32(0x7F871C); edx = 0x00AC1184u; PUSH32(esp, 0x00AC1188u); '
                     'RECOMP_CALL(sub_006F1FA0); RECOMP_FLAGS_IN(); '
                     'ecx = MEM32(0x7F8720); edx = 0x00AC118Cu; PUSH32(esp, 0x00AC1190u); '
                     'RECOMP_CALL(sub_006F1FA0); RECOMP_FLAGS_IN(); '
                     'ecx = MEM32(0x7F8724); edx = 0x00AC1194u; PUSH32(esp, 0x00AC1198u); '
                     'RECOMP_CALL(sub_006F1FA0); RECOMP_FLAGS_IN(); '
                     'edx = MEM32(0x008523E4); ecx = MEM32(0x008523E0); RECOMP_CALL(sub_006F3E70); RECOMP_FLAGS_IN(); '
                     'RECOMP_CALL(sub_006F44D0); RECOMP_FLAGS_IN(); '
                     'MEM8(0xAC119C) = 1u;')
RA2_PROFILE_SITE = 0x0065BFD0         # call 0x5434E0 in Start_Scenario (the match-start switch)


def ra2_profile_patches(code, cs):
    """Rebuild the display profile after the match-start switch (RA2_PROFILE_SITE)."""
    va = RA2_PROFILE_SITE
    rel = int.from_bytes(code[va - cs + 1:va - cs + 5], 'little', signed=True)
    if code[va - cs] != 0xE8 or va + 5 + rel != 0x005434E0:
        print('[*] ra2_profile_patches: the match-start switch does not match this build; no profile patch')
        return {}
    return {va: ('{ uint32_t _eax = eax; ' + RA2_PROFILE_RESET + ' eax = _eax; } '
                 '/* remaster: the display profile follows the switch, run_lift.py ra2_profile_patches */')}


# The command bar (the tab's row of buttons along the bottom, sub_006A1880) is placed from
# the in-game rectangle set (0xAC11FC, the bar's y) cached at one-time init in 0xABE374 and
# 0xABE37C, and sub_005434E0 positions the buttons (TabClass sub_006A0C50) straight after
# its layout resize (sub_006F33B0), while the rectangles still describe the old mode. A
# match at another size drew the bar's buttons at the 800x600 shell's y, under the map, and
# only a hover or a click repainted them. Rebuild the rectangle set and the two cached
# values between the resize and the placement, at every switch.
RA2_TAB_SITE = 0x005439E9               # call 0x6F33B0 in sub_005434E0, before TabClass sub_006A0C50
RA2_TAB_TARGET = 0x006F33B0


def ra2_tab_patches(code, cs):
    """Rebuild the in-game layout before the switch places the command bar's buttons."""
    va = RA2_TAB_SITE
    rel = int.from_bytes(code[va - cs + 1:va - cs + 5], 'little', signed=True)
    if code[va - cs] != 0xE8 or va + 5 + rel != RA2_TAB_TARGET:
        print('[*] ra2_tab_patches: the layout resize in the switch does not match this build; no tab patch')
        return {}
    return {va: ('{ uint32_t _ecx = ecx, _edx = edx; RECOMP_CALL(sub_006F44D0); RECOMP_FLAGS_IN(); '
                 'MEM32(0xABE374) = MEM32(MEM32(0xAC11FC) + 4u); '
                 'ecx = MEM32(0xABE2AC); RECOMP_CALL(sub_006A0670); RECOMP_FLAGS_IN(); '
                 'ecx = _ecx; edx = _edx; } '
                 '/* remaster: the command bar follows the switch, run_lift.py ra2_tab_patches */')}


# Red Alert 2's live resize (LIVE_RESIZE, live_resize_patches). Its match start differs
# from Yuri's in order only: the cache release and profile reset (sub_006F30F0) come
# before the switch, and ra2_profile_patches rebuilds the profile after it. A live switch
# does the same as that: the switch, then RA2_PROFILE_RESET, as ra2_load_patches does for
# a loaded game. The command bar needs nothing before the switch here, unlike Yuri's:
# ra2_tab_patches rebuilds its rectangle set and the two cached values inside the switch,
# so the patch also checks that site.
LIVE_RESIZE['game'] = dict(
    loop=(0x00481DBA, 0x0053FBD0),                  # call Main_Loop in the game loop
    scenario=(RA2_PROFILE_SITE, 0x005434E0),        # Start_Scenario's mode switch
    checks=((RA2_TAB_SITE, RA2_TAB_TARGET),),       # where ra2_tab_patches places the bar
    before='',
    after=RA2_PROFILE_RESET,
    want=(0x00A40B38, 0x00A40B3C),                  # the options' size (RA2.INI [Video])
    now=(0x008523E0, 0x008523E4),                   # the current display size
    session=0x00A3D298,                             # Session.Type
    mouse=0x00B2AF5C)                               # the mouse object, set by its constructor


# A mode switch invalidates the display profile cache (sub_006F4160) and sets
# AC119C back to zero. The next resize through sub_006F33B0 previously jumped
# straight into sub_006F3E70, which dereferences the now-empty AC1010/AC1128
# profiles. Match the normal lazy-init path from sub_006F3650 before that resize.
RA2_CACHE_SITE = (0x006F3450, 'e91b0a0000')  # jmp 0x006F3E70, after deleting old surfaces


def ra2_cache_patches(code, cs):
    """Reload invalidated display profiles before the next surface resize."""
    va, shape = RA2_CACHE_SITE
    raw = bytes.fromhex(shape)
    if code[va - cs:va - cs + len(raw)] != raw:
        print('[*] ra2_cache_patches: the resize site does not match this build; not patched')
        return {}

    tag = '/* remaster: reload invalidated display profiles, run_lift.py ra2_cache_patches */'
    return {va: ('@replace:if (MEM8(0xAC119C) == 0) { '
        'RECOMP_CALL(sub_0051A2B0); RECOMP_FLAGS_IN(); '
        'RECOMP_CALL(sub_006F3D50); RECOMP_FLAGS_IN(); '
        'ecx = MEM32(0x7F871C); edx = 0x00AC1184u; PUSH32(esp, 0x00AC1188u); '
        'RECOMP_CALL(sub_006F1FA0); RECOMP_FLAGS_IN(); '
        'ecx = MEM32(0x7F8720); edx = 0x00AC118Cu; PUSH32(esp, 0x00AC1190u); '
        'RECOMP_CALL(sub_006F1FA0); RECOMP_FLAGS_IN(); '
        'ecx = MEM32(0x7F8724); edx = 0x00AC1194u; PUSH32(esp, 0x00AC1198u); '
        'RECOMP_CALL(sub_006F1FA0); RECOMP_FLAGS_IN(); '
        'MEM8(0xAC119C) = 1u; } goto L_006F3E70; ' + tag)}


def ra2_hires_patches(code, cs):
    """Force AllowHiResModes on, as the mode toggle is forced (ra2_shell_patches).

    Checked by its bytes first, like the shell patches."""
    va, shape = RA2_HIRES_SITE
    raw = bytes.fromhex(shape)
    if code[va - cs:va - cs + len(raw)] != raw:
        print('[*] ra2_hires_patches: the AllowHiResModes store does not match this build; not patched')
        return {}
    return {va: 'MEM8(esi + 0x29) = 1u; /* remaster: AllowHiResModes forced on, run_lift.py ra2_hires_patches */'}


# With AllowHiResModes set, both mode enumerators accept dimensions up to the
# constant pushed here. 5120x1440 is in the supported list, so 4096 was too low.
RA2_MODE_CAP_SITES = (
    (0x00542A5F, '6800100000'), (0x00542A64, '6800100000'),  # Options resolution combo
    (0x00543D56, '6800100000'), (0x00543D5B, '6800100000'),  # Display Options list
)


def ra2_mode_cap_patches(code, cs):
    """Raise the width and height caps in both resolution lists to 8192."""
    if not all(code[va - cs:va - cs + len(bytes.fromhex(shape))] == bytes.fromhex(shape)
               for va, shape in RA2_MODE_CAP_SITES):
        print('[*] ra2_mode_cap_patches: a cap push does not match this build; no patches')
        return {}
    tag = '/* remaster: mode enumeration cap 8192, run_lift.py ra2_mode_cap_patches */'
    return {va: '@replace:PUSH32(esp, 0x2000u); ' + tag for va, _shape in RA2_MODE_CAP_SITES}


def ra2_shell_patches(code, cs):
    """Red Alert 2's menus at 800x600, with the mode toggle forced on.

    The toggle [Video] AllowModeToggle (byte 0xA40D0B) is read from the INI at
    0x0068E9D9 and again by the Options load at 0x005D8E2D; both store it, and
    both are forced to 1 here. With it on, Startup takes the path that sets the
    shell's size (0x006901B1: 640 x 400 by default, now 800 x 600). The switch
    back to the shell goes to 800 x 600 instead of 640 x 400/480 (three copies,
    listed in RA2_SHELL_SWITCH_BACK). Options already stores its size without a
    live switch while the toggle is on (0x0054276B), so it needs no patch.
    The INI size (0xA40B38/3C) is left alone: the match-start switch at
    0x0065BF98 still goes to it.

    Each site is checked by its bytes first: a different build gets no patches
    at all (the same rule as dropdown_frame_patches).
    """
    def at(va, hexbytes):
        raw = bytes.fromhex(hexbytes.replace(' ', ''))
        return code[va - cs:va - cs + len(raw)] == raw

    def mov_imm(reg, imm):           # mov edx/ecx, imm32
        return ('ba' if reg == 'edx' else 'b9') + imm.to_bytes(4, 'little').hex()

    checks = [at(va, shape) for va, shape in RA2_SHELL_SITES.values()]
    for site in RA2_SHELL_SWITCH_BACK:
        # cmp [0x839648], 0x280 at cmp_w, its je 10 bytes on; cmp [0x83964C], 0x1E0
        # at cmp_h, its jle 10 bytes on. The je/jle opcode is short (74/7E) or near (0F 84/8E).
        checks.append(at(site['cmp_w'], '813d48968300' + '80020000'))
        checks.append(site['je'] == site['cmp_w'] + 10 and (at(site['je'], '74') or at(site['je'], '0f84')))
        checks.append(at(site['cmp_h'], '813d4c968300' + 'e0010000'))
        checks.append(site['jle'] == site['cmp_h'] + 10 and (at(site['jle'], '7e') or at(site['jle'], '0f8e')))
        checks += [at(va, mov_imm(reg, imm)) for va, reg, imm in site['movs']]
    if not all(checks):
        print('[*] ra2_shell_patches: a site does not match this build; no shell patches')
        return {}
    out = {}
    for name in ('toggle_ini', 'toggle_options'):
        va = RA2_SHELL_SITES[name][0]
        out[va] = 'MEM8(0xA40D0B) = 1u; ' + RA2_SHELL_TAG
    out[RA2_SHELL_SITES['shell_height'][0]] = 'ebx = 0x%Xu; esi = 0x%Xu; %s' % (
        RA2_SHELL_W, RA2_SHELL_H, RA2_SHELL_TAG)
    for site in RA2_SHELL_SWITCH_BACK:
        out[site['je']] = ('@replace:if (MEM32(0x839648) == 0x%Xu && MEM32(0x83964C) == 0x%Xu) '
                           'goto L_%08X; %s' % (RA2_SHELL_W, RA2_SHELL_H, site['done'], RA2_SHELL_TAG))
        out[site['jle']] = '@replace:/* width and height decided above */ ' + RA2_SHELL_TAG
        for va, reg, _old in site['movs']:
            new = RA2_SHELL_W if reg == 'ecx' else RA2_SHELL_H
            out[va] = '%s = 0x%Xu; %s' % (reg, new, RA2_SHELL_TAG)
    return out

# Route direct font-path calls through the optional translated runtime shaper.
# The original lifted function remains intact and is called by the wrapper.
THAI_FONT_CALLS = {
    # layout, glyph, direct text, measure (the TTF adapter measures and draws one layout)
    'gamemd': (0x00434CD0, 0x00434120, 0x00434500, 0x00433CF0),
    'game': (0x00432490, 0x004318E0, 0x00431CC0, 0x004314B0),
}


def thai_font_call_replacements(body, target):
    """Route direct and indirect layout/render/text calls through the shaper."""
    for font_va in THAI_FONT_CALLS.get(target, ()):
        name = 'sub_%08X' % font_va
        body = body.replace('RECOMP_CALL(%s)' % name,
                            'RECOMP_THAI_CALL(0x%08Xu, %s)' % (font_va, name))
    # The glyph renderer is reached through virtual dispatch in parts of the
    # UI (including network chat). RECOMP_CALL replacements alone miss those
    # paths, so route indirect calls through a target-aware dispatcher too.
    body = body.replace('RECOMP_ICALL(', 'RECOMP_THAI_ICALL(')
    return body


def targets():
    return {
        'gamemd': dict(exe=EXE, catalog=CATALOG, seeds=SEEDS, out=OUT, stats=STATS,
                       run_seeds=RUN_SEEDS, hooks=HOOKS, exe_name='gamemd.exe', ini_name='RA2MD.INI',
                       title="Yuri's Revenge", game_frame=0x00A8ED84, stamp=0x3BDF544E,
                       patches=lambda code, cs: {**sidebar_rows_patches(code, cs), **dropdown_frame_patches(code, cs),
                                                 **yr_random_map_option_patches(code, cs), **HD_VOXEL_PATCHES,
                                                 **modern_controls_patches('gamemd'), **queue_five_patches('gamemd'),
                                                 **theme_song_guard(code, cs, 'gamemd'),
                                                 **save_reference_fault_patch(code, cs, 'gamemd'),
                                                 **page_cursor_patches(code, cs, 'gamemd'),
                                                 **page_cursor_palette_patches(code, cs, 'gamemd'),
                                                 **yr_online_patches(code, cs), **yr_startup_order_patches(code, cs),
                                                 **wdt_patches(code, cs, 'gamemd'),
                                                 **reconnect_patches(code, cs, 'gamemd'),
                                                 **live_resize_patches(code, cs, 'gamemd'),
                                                 **live_resize_menu_patches(code, cs),
                                                 **web_exit_confirmation_patches(code, cs, 'gamemd'),
                                                 **web_url_patches(code, cs, 'gamemd'),
                                                 **wol_icon_surface_patches(code, cs, 'gamemd'), **chat_time_patches(code, cs, 'gamemd'), **bare_page_patches(code, cs, 'gamemd'), **match_chat_patches(code, cs, 'gamemd'), **test_map_patches(code, cs, 'gamemd'),
                                                 **net_timing_event_patches(code, cs, 'gamemd'),
                                                 **destroy_anim_remap_patch(code, cs)}),
        'game': dict(exe=os.path.join(_HERE, 'game', 'game.exe'),
                     catalog=os.path.join(_HERE, 'work', 'game', 'functions.json'),
                     seeds=os.path.join(_HERE, 'work', 'game', 'rtti_seeds.json'),
                     out=os.path.join(_HERE, 'src', 'recomp', 'gen_game'),
                     stats=os.path.join(_HERE, 'work', 'game', 'lift_stats.json'),
                     run_seeds=RUN_SEEDS_GAME, hooks=HOOKS_GAME, exe_name='game.exe', ini_name='RA2.INI',
                     title='Red Alert 2', game_frame=0x00A40D2C, stamp=0x3B1EBBED,
                     # Red Alert 2's sidebar: its code at 0x0067B000..0x00683000, its
                     # height 0x0083962C and top 0x00ABCD64, the globals the same divide
                     # by 50 reads as Yuri's Revenge's does.
                     patches=lambda code, cs: {**sidebar_rows_patches(code, cs, 0x0067B000, 0x00683000,
                                                                     (0x0083962C, 0x00ABCD64)),
                                               **dropdown_frame_patches(code, cs), **HD_VOXEL_PATCHES_GAME,
                                               **modern_controls_patches('game'), **queue_five_patches('game'),
                                               **theme_song_guard(code, cs, 'game'),
                                               **page_cursor_patches(code, cs, 'game'),
                                               **page_cursor_palette_patches(code, cs, 'game'),
                                               **web_exit_confirmation_patches(code, cs, 'game'),
                                               **save_reference_fault_patch(code, cs, 'game'),
                                               **ra2_shell_patches(code, cs), **ra2_hires_patches(code, cs),
                                               **ra2_online_patches(code, cs), **ra2_startup_order_patches(code, cs),
                                               **ra2_confirm_patches(code, cs),
                                               **ra2_cache_patches(code, cs), **ra2_mode_cap_patches(code, cs),
                                               **ra2_load_patches(code, cs), **ra2_profile_patches(code, cs),
                                               **ra2_tab_patches(code, cs),
                                               **wdt_patches(code, cs, 'game'),
                                               **reconnect_patches(code, cs, 'game'),
                                               **live_resize_patches(code, cs, 'game'),
                                               **web_url_patches(code, cs, 'game'),
                                               **wol_icon_surface_patches(code, cs, 'game'), **chat_time_patches(code, cs, 'game'), **bare_page_patches(code, cs, 'game'), **match_chat_patches(code, cs, 'game'), **test_map_patches(code, cs, 'game'),
                                               **net_timing_event_patches(code, cs, 'game')}),
    }


def write_target_header(out, name, t):
    """recomp_target.h: what the host needs to know about the binary it runs."""
    debuglog = [a for a, h in t['hooks'].items() if h == 'debuglog']
    with open(os.path.join(out, 'recomp_target.h'), 'w', newline='\n') as f:
        f.write('/* Generated by run_lift.py --target %s: the binary this build runs. */\n#pragma once\n' % name)
        f.write('#define RA2_TARGET_%s 1\n' % name.upper())
        f.write('#define RA2_EXE_NAME "%s"\n' % t['exe_name'])
        f.write('#define RA2_INI_NAME "%s"\n' % t['ini_name'])
        f.write('#define RA2_TITLE "%s"\n' % t['title'])
        f.write('#define RA2_HOOK_DEBUGLOG_VA 0x%08Xu\n' % (debuglog[0] if debuglog else 0))
        f.write('#define RA2_GAME_FRAME_VA 0x%08Xu   /* the game\'s frame count */\n' % t['game_frame'])
        f.write('#define RA2_EXE_STAMP 0x%08Xu   /* its PE timestamp: the build lifted */\n' % t['stamp'])
        modern = MODERN_CONTROLS_TARGETS[name]
        queue = QUEUE_FIVE_TARGETS[name]
        for key, macro in (('unit_vtable', 'RA2_MODERN_UNIT_VTABLE'),
                           ('infantry_vtable', 'RA2_MODERN_INFANTRY_VTABLE'),
                           ('aircraft_vtable', 'RA2_MODERN_AIRCRAFT_VTABLE')):
            f.write('#define %s 0x%08Xu\n' % (macro, modern[key]))
        for key, macro in (('count', 'RA2_QUEUE_FIVE_COUNT_VA'), ('index', 'RA2_QUEUE_FIVE_INDEX_VA'),
                           ('ring', 'RA2_QUEUE_FIVE_RING_VA'), ('stamps', 'RA2_QUEUE_FIVE_STAMPS_VA')):
            f.write('#define %s 0x%08Xu\n' % (macro, queue[key]))


def exe_stamp(path):
    """The PE header's TimeDateStamp: which build of the game an exe is."""
    with open(path, 'rb') as f:
        head = f.read(4096)
    nt = int.from_bytes(head[0x3C:0x40], 'little')
    return int.from_bytes(head[nt + 8:nt + 12], 'little')


def lifter_stamp():
    """What a lift depends on besides the game: the toolkit's lifter and this
    file's patches. Setup re-lifts when it differs from the one the lift wrote
    (src/recomp/gen/lift_stamp.txt), so a lifter fix reaches an existing install:
    a lift from before MMX paddusb was lifted drew every light as a black circle."""
    h = hashlib.sha1()
    for p in (os.path.join(_TOOLS, 'lift', 'lift32.py'), os.path.join(_TOOLS, 'lift', 'generate.py'),
              os.path.abspath(__file__)):
        h.update(open(p, 'rb').read().replace(b'\r\n', b'\n'))
    return h.hexdigest()[:16]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--target', choices=('gamemd', 'game'), default='gamemd',
                    help="gamemd: Yuri's Revenge (the default); game: Red Alert 2")
    ap.add_argument('--exe')
    ap.add_argument('--catalog')
    ap.add_argument('--out')
    ap.add_argument('--roots', default='', help='comma-separated extra root VAs')
    ap.add_argument('--max', type=int, default=3000, help='closure size cap')
    ap.add_argument('--all', action='store_true', help='lift every function')
    ap.add_argument('--virtual', action='store_true',
                    help='root the closure at every RTTI vtable method too')
    ap.add_argument('--split', type=int, default=400, help='functions per .c file')
    # More entries a run found, on top of RUN_SEEDS (seed_from_log.py JSON).
    ap.add_argument('--seeds', default=None,
                    help='seed_from_log.py JSON of unresolved targets from runs')
    ap.add_argument('--check', action='store_true',
                    help='exit 0 if the lift is current (this lifter, these patches), 1 if not')
    args = ap.parse_args()
    tgt = targets()[args.target]
    if args.check:
        try:
            sys.exit(0 if open(os.path.join(args.out or tgt['out'], 'lift_stamp.txt')).read().strip()
                     == lifter_stamp() else 1)
        except OSError:
            sys.exit(1)
    args.exe = args.exe or tgt['exe']
    args.catalog = args.catalog or tgt['catalog']
    args.out = args.out or tgt['out']
    if args.seeds is None:
        args.seeds = os.path.join(os.path.dirname(tgt['catalog']), 'run_seeds.json')
    if not os.path.exists(args.catalog):
        sys.exit('no catalog at %s -- run disasm32.py first (README, Step by step)' % args.catalog)
    # The names people worked out (tools/names_ledger.py). Read before the
    # lift, so a bad ledger stops it now and not after the minutes it takes.
    hook_names = {va: 'hook_%s' % hook for va, hook in tgt['hooks'].items()}
    try:
        ledger = names_ledger.load(names_ledger.path_for(args.target), args.target)
        host_names = names_ledger.merge(hook_names, ledger)
    except names_ledger.LedgerError as e:
        sys.exit(str(e))

    # The patches below are at this build's addresses; another build lifts,
    # but they land in the wrong code, and it crashes in game (issue #2).
    stamp = exe_stamp(args.exe)
    if stamp != tgt['stamp']:
        sys.exit('%s is not the build this project supports: its PE timestamp is 0x%08X, '
                 'the Steam and EA App release\'s is 0x%08X (docs/RECON.md). A different '
                 'release (a CD, a CnCNet- or mod-patched exe) needs its own addresses; '
                 'use the Steam or EA App build\'s %s.' % (args.exe, stamp, tgt['stamp'], tgt['exe_name']))
    info = analyze_pe(args.exe)
    iat = build_iat_map(info)
    cs, ce = info.code_start, info.code_end
    print('[*] base=0x%08X code=0x%08X-0x%08X IAT=%d' % (info.image_base, cs, ce, len(iat)))

    cat = json.load(open(args.catalog))
    byaddr = {f['address']: f for f in cat['functions'] if cs <= f['address'] < ce}
    print('[*] catalog: %d functions inside .text' % len(byaddr))

    # Vtable slots. Bound each by the next known entry: a slot landing mid-code
    # handed `ce` makes the extent walk descend the whole of .text.
    want = {a for a in tgt['run_seeds'] if cs <= a < ce and a not in byaddr}
    for path in [tgt['seeds']] + ([args.seeds] if args.seeds else []):
        if os.path.exists(path):
            want |= {e['address'] for e in json.load(open(path))
                     if cs <= e['address'] < ce and e['address'] not in byaddr}
    known = sorted(set(byaddr) | want)
    nxt = {a: (known[i + 1] if i + 1 < len(known) else ce) for i, a in enumerate(known)}
    for a in want:
        byaddr[a] = {'address': a, 'end': min(nxt[a], a + 0x100), 'calls_to': [],
                     'entry_kind': 'start'}
    print('[*] vtable slots not in the catalog: %d injected' % len(want))

    entry = info.image_base + info.entry_point_rva
    roots = [entry] + [int(x, 0) for x in args.roots.split(',') if x.strip()]
    if args.virtual and os.path.exists(tgt['seeds']):
        roots += sorted(e['address'] for e in json.load(open(tgt['seeds'])))
    if args.all:
        chosen = set(byaddr)
    else:
        chosen = set(closure(byaddr, roots, args.max))
    print('[*] lifting %d of %d functions (%s)'
          % (len(chosen), len(byaddr), 'all' if args.all else 'closure, cap %d' % args.max))

    md = Cs(CS_ARCH_X86, CS_MODE_32)
    md.detail = True
    text = [s for s in info.sections if s.name == '.text'][0]
    code = open(args.exe, 'rb').read()[text.raw_offset:text.raw_offset + text.raw_size]

    # Known targets become RECOMP_CALL; anything else a decoded `call` names
    # becomes RECOMP_ICALL, which reports at run time instead of failing the build.
    # precise carry: adc/sbb take their carry from the flag state that set it.
    # The default reads a `_cf` that add/sub/cmp never write, which breaks
    # every 64-bit add and subtract. The Movies lost its menu video to it
    # (its docs/bringup.md); off by default in lift32 only because Fury3 leans
    # on the imprecision.
    patches = tgt['patches'](code, cs)
    print('[*] remaster patches: %d' % len(patches))
    lifter = Lifter(iat_map=iat, lifted=set(byaddr), precise_carry=True, precise_sbb=True)
    os.makedirs(args.out, exist_ok=True)
    for fn in os.listdir(args.out):                 # a smaller lift must not leave stale chunks
        if fn.startswith('recomp_') and fn.endswith('.c'):
            os.remove(os.path.join(args.out, fn))
    entries, chunk, idx, errors, dirty = [], [], 0, 0, 0
    ordered = sorted(byaddr)
    starts = {a for a in ordered if byaddr[a].get('entry_kind') != 'alias'}
    t_split = time.time()
    splits = find_splits(md, code, cs, ce, starts)
    starts -= splits          # still dispatchable; just not a wall inside its parent
    print('[*] split entries (the middle of the function before them): %d, %.0fs'
          % (len(splits), time.time() - t_split))
    t0 = time.time()

    def flush(force=False):
        nonlocal chunk, idx
        if chunk and (force or len(chunk) >= args.split):
            write_chunk(args.out, idx, chunk)
            idx += 1
            chunk = []

    def lift_one(addr, name, end, reached):
        nonlocal errors

        if addr in tgt['hooks']:
            hook = tgt['hooks'][addr]
            chunk.append(('extern void ra2_hook_%s(void);\nvoid %s(void) { ra2_hook_%s(); }\n'
                          % (hook, name, hook), addr, name))
            entries.append((addr, name))
            return
        try:
            lo = min(reached) if reached else addr   # a chunk can sit below the entry
            insns, leaders = (linear_disassemble_function(md, code, cs, lo, end, reached=reached)
                              if end > addr else ([], None))
            if leaders is not None:
                leaders.add(addr)
            body = (lift_function_linear(lifter, name, insns, leaders, addr) if insns
                    else 'void %s(void) { }\n' % name)
            body = apply_patches(body, {va: c for va, c in patches.items() if reached and va in reached})
            body = thai_font_call_replacements(body, args.target)
        except Exception as e:                      # noqa: BLE001 -- counted, not hidden
            body = '/* ERROR %s: %s */\nvoid %s(void) { }\n' % (name, e, name)
            errors += 1
        chunk.append((body, addr, name))
        entries.append((addr, name))
        if len(chunk) >= args.split:
            flush()
            print('[*]   %d/%d (%d err)' % (len(entries), len(chosen), errors), flush=True)

    # A direct branch that leaves a body backward to an address nothing
    # catalogued is a tail call the catalog missed (__mtterm: jmp 0x00AD6FB7)
    # or a jump into shared code in a neighbour (hand-written x87 math:
    # __ffexpm1 jne 0x00AE01F0). A direct call can name one too: the catalog
    # dropped 0x00C10170, called directly, because a false start inside the
    # jump table before it decoded over it. Either way the target has to be dispatchable,
    # or the RECOMP_ITAIL cannot resolve. So each round's outside targets
    # become entries and are lifted in the next round, until none are new.
    todo, added = sorted(chosen), 0
    while todo:
        outside = set()
        for addr in todo:
            name = 'sub_%08X' % addr
            reached, behind, called = set(), set(), set()
            end, clean = true_extent(md, code, cs, addr, min(addr + EXTENT_REACH, ce), starts,
                                     reached=reached, behind=behind, called=called)
            outside |= {t for t in behind if t not in reached} | called
            dirty += not clean
            lift_one(addr, name, end, reached)
        todo = sorted(t for t in outside if cs <= t < ce and t not in byaddr)
        for t in todo:
            byaddr[t] = {'address': t, 'end': ce, 'calls_to': [], 'entry_kind': 'start'}
            chosen.add(t)
        added += len(todo)
    print('[*] branch and call targets outside the catalog, added as entries: %d' % added)

    stubs = [a for a in ordered if a not in chosen]
    for a in stubs:
        name = 'sub_%08X' % a
        chunk.append(('void %s(void) { RECOMP_NOT_LIFTED(0x%08Xu); }\n' % (name, a), a, name))
        entries.append((a, name))
        flush()
    flush(force=True)

    with open(os.path.join(args.out, 'recomp_funcs.h'), 'w', newline='\n') as f:
        f.write('/* gamemd.exe - AUTO-GENERATED by run_lift.py */\n#pragma once\n'
                '#include <stdint.h>\n\n'
                '#include "thai_font.h"\n\n'
                'void recomp_not_lifted(uint32_t va);\n'
                '#define RECOMP_NOT_LIFTED(va) recomp_not_lifted(va)\n\n')
        for a, n in entries:
            f.write('void %s(void);\n' % n)
    with open(os.path.join(args.out, 'recomp_dispatch.c'), 'w', newline='\n') as f:
        f.write('/* gamemd.exe - AUTO-GENERATED by run_lift.py */\n'
                '#include "recomp_types.h"\n#include "recomp_funcs.h"\n\n'
                'const recomp_dispatch_entry_t recomp_dispatch_table[] = {\n')
        for a, n in sorted(entries):
            f.write('    { 0x%08Xu, %s },\n' % (a, n))
        f.write('};\nconst uint32_t recomp_dispatch_count = %d;\n'
                'const uint32_t ra2_entry_va = 0x%08Xu;\n' % (len(entries), entry))

    # Readable names, and a header on every function saying what it is, from
    # what the binary itself says: RTTI's vtables, debug messages, vtable
    # stores (pcrecomp's tools/lift/name_lift.py). An older toolkit without it
    # leaves the address names; nothing else depends on them.
    try:
        import name_lift
    except ImportError:
        print('[*] names: no tools/lift/name_lift.py in this pcrecomp; functions keep their address names')
    else:
        rtti_path = os.path.join(os.path.dirname(tgt['seeds']), 'rtti.json')
        rtti = json.load(open(rtti_path)) if os.path.exists(rtti_path) else {}
        named = name_lift.name_lift(args.out, name_lift.Image(args.exe), rtti, host_names)
        print('[*] names: %d of %d functions named from the binary\'s own evidence and the ledger (%d names, %s)'
              % (sum(1 for f in named.values() if f.name), len(named), len(ledger),
                 os.path.relpath(names_ledger.path_for(args.target), _HERE)))
        for va, name in names_ledger.not_function_starts(ledger, named):
            print('[!] names: 0x%08X (%s) is not the start of a lifted function; the ledger entry names nothing'
                  % (va, name))

    lines = sum(sum(1 for _ in open(os.path.join(args.out, fn), encoding='utf-8', errors='replace'))
                for fn in os.listdir(args.out))
    stats = {'lifted': len(chosen), 'stubs': len(stubs), 'errors': errors,
             'no_terminator': dirty, 'files': idx, 'lines': lines}
    json.dump(stats, open(tgt['stats'], 'w'), indent=1)
    write_target_header(args.out, args.target, tgt)
    open(os.path.join(args.out, 'lift_stamp.txt'), 'w').write(lifter_stamp() + '\n')
    print('=' * 60)
    print('  lifted %d   not-lifted stubs %d   errors %d   no terminator %d'
          % (len(chosen), len(stubs), errors, dirty))
    print('  %s lines of C in %d files, %.1fs' % (format(lines, ','), idx, time.time() - t0))
    print('=' * 60)


if __name__ == '__main__':
    main()
