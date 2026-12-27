"""Exit LedFx if its owning controller exits, including forced termination."""
import os
from pathlib import Path
import runpy
import sys
import threading
import time
import psutil


def load_windows_loopback():
    """Load LedFx's bundled loopback driver only in its own process."""
    if sys.platform != "win32":
        return
    import ctypes.util

    source = Path(__file__).resolve().parent / "LedFx-main" / "LedFx-main"
    library = source / "loopback" / "libportaudio64bit.dll"
    if not library.is_file():
        return
    find_library = ctypes.util.find_library

    def find_with_loopback(name):
        return str(library) if name == "portaudio" else find_library(name)

    ctypes.util.find_library = find_with_loopback
    try:
        import sounddevice  # Opens PortAudio while the bundled library is selected.
    finally:
        ctypes.util.find_library = find_library


def main():
    parent = psutil.Process(int(sys.argv[1]))
    created = parent.create_time()
    def watch():
        while True:
            time.sleep(.3)
            try:
                if not parent.is_running() or parent.create_time() != created:
                    os._exit(0)
            except psutil.Error:
                os._exit(0)
    threading.Thread(target=watch, daemon=True).start()
    load_windows_loopback()
    # Load the extensions before LedFx reads effect schemas and saved settings.
    from ledfx_palettes import install as install_palettes
    from ledfx_spectrum import install as install_spectrum
    install_spectrum()
    install_palettes()
    sys.argv = ["ledfx"] + sys.argv[2:]
    runpy.run_module("ledfx", run_name="__main__")


if __name__ == "__main__":
    main()
