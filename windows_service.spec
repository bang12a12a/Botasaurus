# -*- mode: python ; coding: utf-8 -*-
import glob
from PyInstaller.utils.hooks import collect_all

datas = []
# pywintypesXX.dll / pythoncomXX.dll live in pywin32_system32/, which PyInstaller's
# default hooks do NOT pick up on their own — without them the frozen service exits
# before StartServiceCtrlDispatcher() runs and sc.exe start fails with error 1053.
binaries = [
    (dll, '.') for dll in glob.glob('.venv/Lib/site-packages/pywin32_system32/*.dll')
]
hiddenimports = [
    'fastapi', 'main', 'config', 'log_setup', 'models', 'scraper', 'rate_limiter', 'utils',
    'win32timezone', 'win32serviceutil', 'servicemanager', 'win32service', 'win32event',
]

# Gom đầy đủ data-files + submodules cho các thư viện phức tạp (botasaurus điều khiển
# Chrome, fpdf2 có font, curl_cffi có binary TLS, …) để exe chạy độc lập trên máy khác.
for _pkg in ('uvicorn', 'curl_cffi', 'botasaurus', 'botasaurus_driver', 'fpdf', 'filetype', 'pypdf'):
    _d, _b, _h = collect_all(_pkg)
    datas += _d
    binaries += _b
    hiddenimports += _h


a = Analysis(
    ['windows_service.py'],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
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
    [],
    exclude_binaries=True,
    name='BotasaurusService',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='BotasaurusService',
)

# The pywin32 hook nests pywintypesXX.dll/pythoncomXX.dll under _internal/pywin32_system32/,
# but Windows only auto-searches the exe's own directory — without this copy the service
# process dies before StartServiceCtrlDispatcher() runs and sc.exe start fails with error 1053.
import os
import shutil

_dist_dir = os.path.join(DISTPATH, 'BotasaurusService')
_pywin32_dir = os.path.join(_dist_dir, '_internal', 'pywin32_system32')
if os.path.isdir(_pywin32_dir):
    for _f in os.listdir(_pywin32_dir):
        shutil.copy2(os.path.join(_pywin32_dir, _f), _dist_dir)

# config.json is runtime config, not an import PyInstaller can trace — copy it next to
# the exe so dist/BotasaurusService is deployable as-is without a separate manual step.
if os.path.exists('config.json'):
    shutil.copy2('config.json', _dist_dir)
