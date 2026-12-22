import unittest
from rulecheck.law import Law


class T(unittest.TestCase):
    def test_number_alone_never_means_institution_rule(self):
        self.assertEqual(Law.rule_page('InfoR', '2200000108423'), 'admRulInfoR.do?admRulSeq=2200000108423')
        self.assertEqual(Law.rule_page('InfoR', 'P2200000108423'), 'schlPubRulInfoR.do?schlPubRulSeq=2200000108423')


if __name__ == '__main__':
    unittest.main()
