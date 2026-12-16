import json, tempfile, unittest
from pathlib import Path
from grabber import spec, classify, retry, save, Cloud
from unittest.mock import Mock
import oci

class Tests(unittest.TestCase):
    def test_specs(self):
        self.assertEqual(spec(1),(1,6))
        self.assertEqual(spec(12),(2,12))
        self.assertEqual(spec(13),(1,6))
    def test_errors(self):
        self.assertEqual(classify(500,'Out of host capacity.'),'capacity')
        self.assertEqual(classify(429,'TooManyRequests'),'rate')
        self.assertEqual(classify(None,'ReadTimeout'),'uncertain')
        self.assertEqual(classify(403,'Forbidden'),'auth')
        self.assertEqual(classify(400,'LimitExceeded'),'quota')
    def test_retry(self):
        s={'delay':65}
        self.assertEqual(retry(s,'rate',3),93)
        self.assertEqual(s['delay'],70)
        self.assertEqual(retry(s,'quota',5),125)
        for _ in range(20): retry(s,'rate',0)
        self.assertEqual(s['delay'],90)
    def test_persist(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/'state.json'
            s={'pending':{'token':'fixed'},'attempts':3}
            save(p,s)
            self.assertEqual(json.loads(p.read_text()),s)
    def test_launch_model(self):
        x=Cloud.__new__(Cloud); x.d=dict(availability_domain='AD',tenancy='tenant',boot_volume='volume',subnet='subnet',name='ophelia-server')
        x.c=Mock()
        x.launch(dict(ocpu=1,ram=6,token='retry-token'))
        args,kwargs=x.c.launch_instance.call_args
        self.assertEqual(args[0].source_details.boot_volume_id,'volume')
        self.assertEqual(args[0].shape_config.ocpus,1)
        self.assertEqual(kwargs['opc_retry_token'],'retry-token')
        self.assertIsInstance(kwargs['retry_strategy'],oci.retry.NoneRetryStrategy)
if __name__=='__main__': unittest.main()
