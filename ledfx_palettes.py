"""Apply controller palettes to the rendered output of managed LedFx effects."""
from functools import lru_cache

import numpy as np

from ledfx_spectrum import palette_curve


@lru_cache(maxsize=128)
def palette_lookup(gradient):
    return palette_curve(gradient, 256)


def recolor_pixels(pixels, gradient, *, spatial_only=False):
    """Keep the effect's brightness and translate its moving hues to the palette."""
    from ledfx.color import rgb_to_hsv_vect

    rgb = np.clip(np.nan_to_num(pixels), 0, 255)
    hsv = rgb_to_hsv_vect(rgb)
    positions = np.linspace(0.0, 1.0, len(rgb))
    if not spatial_only:
        # Reflect the gradient at its ends so a full hue rotation is continuous.
        positions = 1 - np.abs(1 - (positions + 2 * hsv[:, 0]) % 2)
    indices = np.rint(positions * 255).astype(np.intp)
    return palette_lookup(gradient)[indices] * hsv[:, 2, None]


def install():
    from ledfx.configuration.fields import Gradient
    from ledfx.configuration.plugin import TypedConfig
    from ledfx.effects import Effect, EffectRegistry
    from pydantic import create_model

    if getattr(EffectRegistry, "_controller_palettes_installed", False):
        return
    original_init = EffectRegistry.__init__
    original_pixels = Effect.get_pixels

    def init(self, ledfx):
        original_init(self, ledfx)
        for cls in self.classes().values():
            model = cls.config_model()
            if "controller_palette" not in model.model_fields:
                cls.Config = create_model(
                    f"{model.__name__}WithControllerPalette", __base__=model,
                    controller_palette=(Gradient | None, None),
                )
                cls.config = TypedConfig(cls.Config)

    def get_pixels(self):
        pixels = original_pixels(self)
        gradient = getattr(self.config, "controller_palette", None)
        if gradient is None or pixels is None or not len(pixels):
            return pixels
        return recolor_pixels(pixels, gradient, spatial_only=self.type == "spectrum")

    EffectRegistry.__init__ = init
    Effect.get_pixels = get_pixels
    EffectRegistry._controller_palettes_installed = True
