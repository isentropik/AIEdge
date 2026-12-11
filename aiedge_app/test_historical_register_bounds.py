from decimal import Decimal
import unittest

from register_chart import historical_register_bounds
from chart_hours import parsed, tighter_register_upper


class HistoricalRegisterTests(unittest.TestCase):
    @staticmethod
    def sample(t, upper, *, split=False, identity=1):
        basis = (identity, 'photo_anchored_fine_dial', 'format', 'meter', 'ft3')
        bounds = None if upper is None else (Decimal(100),Decimal(upper))
        return (t,Decimal(101),bounds,t,split,basis,str(t))

    def test_future_bound_caps_existing_ranges_without_creating_a_reading(self):
        rows = [self.sample(i,hi) for i,hi in enumerate((110,115,None,105),1)]
        result = historical_register_bounds(rows,[],[])
        self.assertEqual([p[2] for p in result],[(100,105),(100,105),None,(100,105)])
        self.assertEqual([p[1] for p in rows],[p[1] for p in result])
        self.assertEqual(rows[1][2],(100,115))

    def test_first_sample_after_an_interruption_does_not_cap_the_other_side(self):
        for cuts,gaps,split,identity in (([12],[],False,1),([] ,[[10,12]],False,1),
                ([],[[8,20],[9,10]],False,1),([],[],True,1),([],[],False,2)):
            with self.subTest(cuts=cuts,gaps=gaps,split=split,identity=identity):
                rows=[self.sample(10,115),self.sample(12,105,split=split,identity=identity)]
                self.assertEqual(historical_register_bounds(rows,cuts,gaps),rows)

    def test_a_cut_at_the_left_endpoint_starts_a_new_run(self):
        rows=[self.sample(10,115),self.sample(12,105)]
        self.assertEqual(historical_register_bounds(rows,[10],[[9,10]])[0][2],(100,105))

    def test_same_photo_refinement_replaces_its_earlier_published_bounds(self):
        head = dict(status='estimated',method='photo_anchored_fine_dial',measured_at='2026-12-10T12:00:00Z',
                    event_id=12,source_sha256='a'*64,value_ft3='101',lower_ft3='100',upper_ft3='115')
        def record(a):
            return dict(entity_id='meter',state='101',attributes=a)
        fixed = dict(head,upper_ft3='105')
        rows = parsed([record(head),record(fixed)],'meter',None,False)
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0][2],(100,105))
        at = rows[0][0]
        cached = dict(end=at,registerProfile=dict(registerHead=[at,101,12,'a'*64,101],registerHeadUpper=115))
        self.assertTrue(tighter_register_upper(cached,fixed))
        for wrong in (dict(fixed,source_sha256='b'*64),dict(fixed,status='held_at_last_reading'),
                      dict(fixed,bounds_event_id=11),dict(fixed,upper_ft3='100')):
            self.assertFalse(tighter_register_upper(cached,wrong))
