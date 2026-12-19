"""Durable, reversible Windows changes owned by a direct routing session."""
from __future__ import annotations

import json
from pathlib import Path
from audio_dsp import EqualizerAPOController


class RoutingRecovery:
    def __init__(self, path, windows, apo):
        self.path = Path(path)
        self.windows, self.apo = windows, apo

    def load(self):
        if not self.path.exists():
            return None
        return json.loads(self.path.read_text(encoding="utf-8"))

    def prepare(self, endpoint_ids):
        saved = self.load()
        state = self.windows.list_outputs()
        if not state.get("available"):
            raise RuntimeError(state.get("error", "Core Audio unavailable"))
        snapshot = saved or {"endpoints": [], "listen": self.windows.stereo_mix_listen(),
                             "apo": self.apo.snapshot(), "default_id": state.get("default_id")}
        known = {item["id"] for item in snapshot["endpoints"]}
        for endpoint_id in endpoint_ids:
            if endpoint_id not in known:
                endpoint = self.windows.get_device(endpoint_id)
                if endpoint.get("volume") is None or endpoint.get("mute") is None:
                    raise RuntimeError(f"Cannot back up endpoint levels for {endpoint_id}; startup left Windows unchanged.")
                snapshot["endpoints"].append(endpoint)
                known.add(endpoint_id)
        # Journal must reach disk BEFORE the first external mutation.
        EqualizerAPOController._atomic_write(self.path, json.dumps(snapshot, indent=2))
        return snapshot

    def restore(self):
        saved = self.load()
        if not saved:
            return []
        errors = []
        for action in (
            lambda: self.windows.restore_endpoints(saved["endpoints"]),
            lambda: self.apo.restore_snapshot(saved["apo"], preserve_unrelated=True),
            lambda: self._restore_listen(saved["listen"]),
        ):
            try:
                action()
            except Exception as exc:
                errors.append(str(exc))
        if not errors:
            self.path.unlink(missing_ok=True)
        return errors

    def _restore_listen(self, saved):
        if not saved.get("available"):
            return
        current = self.windows.stereo_mix_listen()
        if current.get("device_id") != saved.get("device_id"):
            raise RuntimeError("Stereo Mix endpoint changed; previous Listen state is retained in the recovery file for manual restore.")
        self.windows.stereo_mix_listen(bool(saved["enabled"]))
