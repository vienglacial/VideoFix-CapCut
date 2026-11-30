# -*- mode: python ; coding: utf-8 -*-


import os
ROOT = os.path.dirname(SPECPATH)
# The fast hashing library is optional: without it the program hashes in Python, only slower.
NATIVE = os.path.join(ROOT, 'native', 'bdve_hash.dll')

a = Analysis(
    [os.path.join(ROOT, 'src', 'video_fix.py')],
    pathex=[],
    binaries=[(NATIVE, '.')] if os.path.isfile(NATIVE) else [],
    datas=[(os.path.join(ROOT, 'THIRD_PARTY_LICENSES.txt'), '.')],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='VideoFix_CapCut',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='NONE',
)
