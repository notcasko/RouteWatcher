# -*- mode: python ; coding: utf-8 -*-

EXCLUDES = [
    "torch", "torchaudio", "torchvision", "transformers", "timm",
    "scipy", "numpy", "pandas", "matplotlib", "cv2", "PIL", "skimage",
    "IPython", "jupyter", "notebook", "pytest", "pylint", "Cython",
    "llvmlite", "numba", "playwright", "selenium", "onnxruntime",
    "huggingface_hub", "tokenizers", "safetensors", "accelerate",
    "bitsandbytes", "ctranslate2", "aiohttp", "fastapi", "uvicorn",
    "starlette", "pydantic", "pypdfium2", "lxml", "bs4",
]

a = Analysis(
    ["main.py"],
    pathex=["."],
    binaries=[],
    datas=[],
    hiddenimports=[
        "gui", "watcher", "scan_worker", "scanner", "esi", "sde",
        "db", "config", "notify", "sso", "route_security",
        "psutil", "winreg", "sqlite3", "ujson", "requests", "win11toast",
        "winrt.windows.ui.notifications",
        "winrt.windows.data.xml.dom",
    ],
    hookspath=[],
    runtime_hooks=[],
    excludes=EXCLUDES,
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="EveRouteWatcher",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    name="EveRouteWatcher",
)
