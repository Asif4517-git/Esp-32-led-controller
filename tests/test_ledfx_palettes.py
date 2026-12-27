import importlib.util
import threading
from types import SimpleNamespace
import unittest

import numpy as np


@unittest.skipUnless(importlib.util.find_spec("ledfx"), "Requires the isolated LedFx runtime")
class ManagedPaletteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ledfx.effects import EffectRegistry
        from ledfx_palettes import install

        install()
        cls.effects = EffectRegistry(SimpleNamespace()).classes()

    def test_all_effects_expose_palette_and_recolor_their_output(self):
        frame = np.array([[255, 0, 0], [0, 0, 160], [0, 0, 0]], dtype=float)
        self.assertGreater(len(self.effects), 1)
        for name, mode in self.effects.items():
            with self.subTest(effect=name):
                effect = object.__new__(mode)
                effect._type = name
                effect.lock = threading.Lock()
                effect.pixels = frame
                effect.flip = effect.mirror = effect.bg_color_use = False
                effect.brightness = 1
                effect._config = mode.config_model().model_validate({"controller_palette": "#00ff00"})
                np.testing.assert_allclose(effect.get_pixels(), [[0, 255, 0], [0, 160, 0], [0, 0, 0]])
                effect._config = effect.config.with_values(controller_palette=None)
                np.testing.assert_array_equal(effect.get_pixels(), frame)

    def test_gradient_keeps_hue_animation_even_when_brightness_is_constant(self):
        from ledfx_palettes import recolor_pixels

        gradient = "linear-gradient(90deg,#ff0000 0%,#0000ff 100%)"
        red = np.tile([255, 0, 0], (8, 1))
        green = np.tile([0, 255, 0], (8, 1))
        before, after = (recolor_pixels(frame, gradient) for frame in (red, green))
        self.assertFalse(np.array_equal(before, after))
        np.testing.assert_array_equal(before[[0, -1]], [[255, 0, 0], [0, 0, 255]])
        np.testing.assert_array_equal(after[:, 1], np.zeros(8))
