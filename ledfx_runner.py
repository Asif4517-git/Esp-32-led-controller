"""Exit LedFx if its owning controller exits, including forced termination."""
import os
import runpy
import sys
import threading
import time
import psutil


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
    # Extend the real Spectrum renderer before schemas and saved effects load.
    from ledfx_spectrum import install
    install()
    sys.argv = ["ledfx"] + sys.argv[2:]
    runpy.run_module("ledfx", run_name="__main__")


if __name__ == "__main__":
    main()
