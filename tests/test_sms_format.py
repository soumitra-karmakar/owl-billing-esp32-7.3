import unittest
from sms_format import pdus, ALPHABET, DEFAULTS
class PduTests(unittest.TestCase):
    def test_alphabet(self):
        self.assertEqual(len(ALPHABET),128)
        self.assertEqual(ALPHABET.index('A'),65)
    def test_roundtrip(self):
        for n in (1, 153, 160, 161, 306, 500):
            body=('Hello OWL 123\n'*50)[:n]; out=pdus('+919876543210',body); decoded=''; refs=[]
            for i,part in enumerate(out):
                raw=bytes.fromhex(part['pdu']); self.assertEqual(part['length'],len(raw)-1)
                multi=len(out)>1; self.assertEqual(raw[1],0x41 if multi else 1)
                udl=raw[13]; ud=raw[14:]; self.assertLessEqual(len(ud),140)
                if multi:
                    self.assertEqual(ud[:3],bytes([5,0,3])); refs.append(ud[3]); self.assertEqual(ud[4:6],bytes([len(out),i+1]))
                packed=int.from_bytes(ud,'little'); offset=49 if multi else 0
                decoded+=''.join(ALPHABET[(packed>>(offset+7*j))&127] for j in range(udl-(7 if multi else 0)))
            self.assertEqual(decoded,body); self.assertLessEqual(len(set(refs)),1)
    def test_defaults(self):
        for t in DEFAULTS.values():
            self.assertEqual(len(pdus('+919876543210',t.format(name='Customer',order='OWL-261224-12345678',amount='1250.00',link='https://owldigital.shop/b/'+'x'*76))),2)
if __name__=='__main__': unittest.main()
