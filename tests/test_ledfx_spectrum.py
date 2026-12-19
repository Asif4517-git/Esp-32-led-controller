"""Run with .ledfx-runtime/Scripts/python.exe; no audio or network is used."""
import importlib.util
import unittest

import numpy as np


@unittest.skipUnless(importlib.util.find_spec('ledfx'), 'Requires the isolated LedFx runtime')
class SpectrumPaletteTests(unittest.TestCase):
    def setUp(self):
        from ledfx_spectrum import install
        self.cls = install()

    def effect(self, output, **config):
        effect = object.__new__(self.cls)
        effect._config = self.cls.Config.model_validate(config)
        effect.out = np.asarray(output, dtype=float)
        return effect

    def test_legacy_is_unchanged_and_install_is_idempotent(self):
        from ledfx_spectrum import install
        effect = self.effect([[10, 20, 30], [0, 255, 5]])
        effect.render()
        np.testing.assert_array_equal(effect.pixels, effect.out)
        self.assertIs(install(), self.cls)

    def test_palette_changes_hue_preserves_envelope_and_does_not_mutate_input(self):
        effect = self.effect([[255, 0, 0], [0, 127.5, 0], [0, 0, 0]],
                             palette_enabled=True,
                             gradient='linear-gradient(90deg,#ff0000 0%,#0000ff 100%)')
        before = effect.out.copy()
        effect.render()
        np.testing.assert_allclose(effect.pixels, [[255, 0, 0], [63.75, 0, 63.75], [0, 0, 0]])
        np.testing.assert_array_equal(effect.out, before)

    def test_solid_palette_live_changes_and_pixel_resize(self):
        effect = self.effect([[255, 0, 0]] * 8, palette_enabled=True, gradient='#00ff00')
        effect.render()
        np.testing.assert_array_equal(effect.pixels, [[0, 255, 0]] * 8)
        effect._config = effect.config.with_values(gradient='#0000ff')
        effect.out = np.array([[128, 0, 0]], dtype=float)
        effect.render()
        np.testing.assert_array_equal(effect.pixels, [[0, 0, 128]])

    def test_silence_and_overrange_stay_finite_and_bounded(self):
        effect = self.effect([[0, 0, 0], [1000, -10, 0], [np.nan, 0, 0]],
                             palette_enabled=True, gradient='#ffffff')
        effect.render()
        np.testing.assert_array_equal(effect.pixels, [[0, 0, 0], [255, 255, 255], [0, 0, 0]])

    def test_real_schema_exposes_palette_and_validates_gradient(self):
        from pydantic import ValidationError
        schema = self.cls.config_model().model_json_schema()['properties']
        self.assertEqual(schema['gradient']['format'], 'gradient')
        self.assertFalse(schema['palette_enabled']['default'])
        with self.assertRaises(ValidationError):
            self.cls.Config.model_validate({'gradient': 'not-a-real-palette'})


if __name__ == '__main__':
    unittest.main()
