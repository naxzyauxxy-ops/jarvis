# PyInstaller spec — one-folder build (fast start-up, no temp-dir extraction on every launch).
# Voice model WEIGHTS are not bundled: they download on the first call into %APPDATA%\JARVIS\models.
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_submodules

ROOT = Path(SPECPATH)
sys.path.insert(0, str(ROOT / "src"))  # so collect_submodules sees lazily-imported modules (phone carriers etc.)
datas = [(str(ROOT / "src" / "jarvis" / "web"), "jarvis/web")]
binaries = []
hiddenimports = collect_submodules("jarvis")
if "jarvis.comms.lines.sip_trunk" not in hiddenimports:
    raise SystemExit("jarvis submodules not found — check pathex")

# Packages that ship data files / native libraries PyInstaller can't infer.
for pkg in ("kokoro_onnx", "espeakng_loader", "phonemizer", "faster_whisper", "ctranslate2", "onnxruntime", "tokenizers", "sounddevice", "_sounddevice_data", "serial"):
    try:
        d, b, h = collect_all(pkg)
        datas += d
        binaries += b
        hiddenimports += h
    except Exception as exc:  # noqa: BLE001
        print(f"warning: could not collect {pkg}: {exc}")

if sys.platform == "win32":
    hiddenimports += ["pystray._win32", "webview.platforms.edgechromium", "webview.platforms.winforms", "clr_loader", "pynvml"]
    for pkg in ("webview", "clr_loader", "pythonnet"):
        try:
            d, b, h = collect_all(pkg)
            datas += d
            binaries += b
            hiddenimports += h
        except Exception as exc:  # noqa: BLE001
            print(f"warning: could not collect {pkg}: {exc}")

a = Analysis(
    [str(ROOT / "scripts" / "entry.py")],
    pathex=[str(ROOT / "src")],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=["av", "hf_xet", "tkinter", "matplotlib", "torch", "tensorflow", "IPython", "jupyter", "pytest", "scipy", "pandas"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="JARVIS",
    console=False,  # tray app: no console window
    icon=str(ROOT / "assets" / "jarvis.ico"),
    version=str(ROOT / "installer" / "version_info.txt") if sys.platform == "win32" else None,
    upx=False,
)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="JARVIS")
