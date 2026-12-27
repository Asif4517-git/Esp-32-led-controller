"""Palette support for Spectrum in the controller-owned LedFx 2.2 runtime.

Installed at process startup before LedFx reads schemas or saved effects. This
extends the existing Spectrum class; its audio filters and registry ID remain
unchanged. No installed package files or ESP32 firmware are modified.
"""
import numpy as np


def palette_curve(value, count):
    from ledfx.color import RGB, parse_gradient

    parsed = parse_gradient(value)
    if isinstance(parsed, RGB):
        return np.tile(np.asarray(parsed, dtype=float), (count, 1))
    stops = sorted(parsed.colors, key=lambda stop: stop[1])
    positions = [stop[1] for stop in stops]
    colors = np.asarray([stop[0] for stop in stops], dtype=float)
    points = np.linspace(0, 1, count)
    return np.column_stack([
        np.interp(points, positions, colors[:, channel]) for channel in range(3)
    ])


def install():
    from pydantic import Field
    from ledfx.configuration.fields import Gradient
    from ledfx.configuration.plugin import TypedConfig
    from ledfx.effects.spectrum import SpectrumAudioEffect

    cls = SpectrumAudioEffect
    if getattr(cls, '_controller_palette_installed', False):
        return cls

    class PaletteConfig(cls.Config):
        palette_enabled: bool = Field(
            False, title='Use palette colours',
            description='Colour the spectrum with your palette. Turn off for original RGB colours.',
        )
        gradient: Gradient = Field(
            'Rainbow', title='Gradient', description='Colours across the frequency spectrum.',
        )

    original_update = cls.config_updated
    original_render = cls.render

    def config_updated(self, config):
        original_update(self, config)
        self._controller_palette_key = None

    def render(self):
        if not self.config.palette_enabled or getattr(self.config, "controller_palette", None):
            return original_render(self)
        # Retain Spectrum's existing per-pixel envelope, including its transient
        # and decay filters. Only replace hue; silence still produces zero LEDs.
        key = (self.config.gradient, len(self.out))
        if getattr(self, '_controller_palette_key', None) != key:
            self._controller_palette_curve = palette_curve(*key)
            self._controller_palette_key = key
        level = np.clip(np.nan_to_num(np.max(self.out, axis=1), nan=0), 0, 255) / 255
        self.pixels = self._controller_palette_curve * level[:, None]

    cls.Config = PaletteConfig
    cls.config = TypedConfig(PaletteConfig)
    cls.config_updated = config_updated
    cls.render = render
    cls._controller_palette_installed = True
    return cls
