"""Mute only the owned physical render outputs after prolonged source silence."""
import threading
import time


class IdleOutputMute:
    def __init__(self, windows, router):
        self.windows, self.router = windows, router
        self.owned = set()
        self.error = None
        self.thread = None
        self.stop_event = threading.Event()
        self.lock = threading.RLock()

    def start(self, endpoints):
        self.stop()
        self.endpoints = list(endpoints)
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True, name="quiet-physical-outputs")
        self.thread.start()

    def tick(self, silent):
        with self.lock:
            for endpoint in self.endpoints:
                if silent and endpoint not in self.owned:
                    # Never claim a mute that was already set by the user.
                    if not self.windows.get_device(endpoint).get("mute"):
                        self.windows.set_mute(endpoint, True)
                        self.owned.add(endpoint)
                elif not silent and endpoint in self.owned:
                    self.windows.set_mute(endpoint, False)
                    self.owned.discard(endpoint)

    def run(self):
        while not self.stop_event.wait(.02):
            try:
                silent = self.router.master_mute or self.router.master_gain == 0 or time.monotonic()-self.router.last_audible > 1.0
                self.tick(silent)
                self.error = None
            except Exception as exc:
                self.error = str(exc)
                self.stop_event.wait(.5)

    def stop(self):
        self.stop_event.set()
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(timeout=2)
        if self.thread and self.thread.is_alive():
            raise RuntimeError("Pause mute worker has not stopped; refusing to change audio ownership")
        self.thread = None
        with self.lock:
            for endpoint in list(self.owned):
                try:
                    self.windows.set_mute(endpoint, False)
                    self.owned.discard(endpoint)
                except Exception as exc:
                    self.error = str(exc)

    def status(self):
        with self.lock:
            return {"muted_outputs": list(self.owned), "error": self.error}
