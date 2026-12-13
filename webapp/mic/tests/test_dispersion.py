import unittest
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dispersion import evaluate


class DispersionTests(unittest.TestCase):
    def test_nominal_example_and_rejections(self):
        cfg = {"calibration": [(0,3), (5,2), (10,1), (20,.5)], "sensor_noise_v": .001}
        points = [(t,1.) for t in range(21,61)]
        self.assertEqual(evaluate(cfg,1,.1,points,60,60), (100.,True))
        self.assertFalse(evaluate(cfg,1,.1,points,60,59)[1])
        self.assertFalse(evaluate(cfg,1,.1,points[:-1],60,60)[1])
        self.assertFalse(evaluate(cfg,2,.1,points,60,60)[1])
        self.assertFalse(evaluate(dict(cfg,sensor_noise_v=.2),1,.1,points,60,60)[1])
        self.assertFalse(evaluate(cfg,1,.1,[(t,v+.1*(t%2)) for t,v in points],60,60)[1])
