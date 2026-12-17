"""_.bs_target_species bitmask -> triton_v4 class names (decode_species_mask)."""
import os
import sys
import unittest

_repo = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
for p in (_repo, os.path.join(_repo, 'lrauv'), os.path.join(_repo, 'lcm_types')):
    if p not in sys.path:
        sys.path.insert(0, p)

import yaml  # noqa: E402

from backseat_app.processing import SPECIES_IDS, decode_species_mask  # noqa: E402

INNER, OUTER = 'Bathochordaeus inner filter', 'Bathochordaeus outer filter'
CFG = os.path.join(_repo, 'backseat_app', 'config', 'app_cfg.yaml')


class TestDecodeSpeciesMask(unittest.TestCase):
    def test_praya_dubia_alone(self):
        self.assertEqual(decode_species_mask(2), ['Praya dubia'])

    def test_all_prayiids(self):
        self.assertEqual(decode_species_mask(4), ['Praya dubia', 'Prayiid'])

    def test_both_prayiid_bits_same_as_family_bit(self):
        self.assertEqual(decode_species_mask(6), decode_species_mask(4))

    def test_batho_filters_and_praya_dubia(self):
        self.assertEqual(decode_species_mask(3), [INNER, OUTER, 'Praya dubia'])

    def test_groups_expand_in_bit_order(self):
        self.assertEqual(decode_species_mask(1 | 256),
                         [INNER, OUTER, 'Cydippid', 'Lobate cteno', 'Cestid', 'Beroid'])

    def test_unknown_bit_warned_and_ignored(self):
        with self.assertLogs('backseat_app.processing', level='WARNING') as logs:
            names = decode_species_mask(8 | 32768)
        self.assertEqual(names, ['Nanomia'])
        self.assertIn('32768', logs.output[0])

    def test_zero_keeps_yaml_list(self):
        self.assertIsNone(decode_species_mask(0))

    def test_every_name_is_a_model_class(self):
        with open(CFG) as f:
            model_names = yaml.safe_load(f)['detection']['status_class_names']
        names = decode_species_mask(sum(SPECIES_IDS))
        self.assertEqual(len(names), 19)  # guard: 20 v4 classes minus plain Bathochordaeus
        for name in names:
            self.assertIn(name, model_names)


if __name__ == '__main__':
    unittest.main()
