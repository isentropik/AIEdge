import unittest
from unittest.mock import patch

from photo_register import rim_tip_fit
from test_photo_register import dial_faces


class RimTipTests(unittest.TestCase):
    def test_recovery_requires_both_pointers_and_keeps_unresolved_turns(self):
        profile, reference, image, doc = dial_faces()
        dials = doc['dials']
        scales = [d['value_per_revolution'] for d in dials]
        positions = [6.43, 4.18, 3.23, 8.17]
        def fit(upper, lower):
            with patch('photo_register.bracketed_tip', return_value=lower):
                return rim_tip_fit(profile, image, reference-image, dials, scales,
                                   positions, [upper, None])
        bounded = fit((4.21, .03), (3.23, .02))
        self.assertGreater(len(bounded['bands_ft3']), 1)
        self.assertNotIn('photo_center_ft3', bounded)
        self.assertIsNone(fit(None, (3.23, .02)))
        self.assertIsNone(fit((4.21, .03), None))
        self.assertIsNone(fit((4.21, .03), (3.7, .02)))
        self.assertIsNone(fit((4.65, .03), (3.23, .02)))
