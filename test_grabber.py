import json, tempfile, unittest
from pathlib import Path
from grabber import spec, classify, retry, save, Cloud, throttle_delay, capacity_diagnostic, capacity_staged_diagnostic, STAGED_GAPS, STAGED_COUNT
from unittest.mock import Mock, patch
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
    def test_capacity_report(self):
        x=Cloud.__new__(Cloud); x.d=dict(availability_domain='AD',tenancy='tenant')
        x.c=Mock()
        row=Mock()
        row.instance_shape_config.ocpus=1
        row.instance_shape_config.memory_in_gbs=6
        row.availability_status='OUT_OF_HOST_CAPACITY'
        row.available_count=0
        x.c.create_compute_capacity_report.return_value.data.shape_availabilities=[row]
        rows,elapsed=x.capacity()
        args,kwargs=x.c.create_compute_capacity_report.call_args
        self.assertEqual([(a.instance_shape_config.ocpus,a.instance_shape_config.memory_in_gbs) for a in args[0].shape_availabilities],[(1,6),(2,12)])
        self.assertEqual(rows,[dict(ocpus=1,ram=6,status='OUT_OF_HOST_CAPACITY',count=0)])
        self.assertIsInstance(kwargs['retry_strategy'],oci.retry.NoneRetryStrategy)
    def test_retry_after(self):
        e=Mock(); e.headers={'Retry-After':'180'}
        self.assertEqual(throttle_delay(e,120),180)
        e.headers={'retry-after':'2'}
        self.assertEqual(throttle_delay(e,120),120)
        e.headers={}
        self.assertEqual(throttle_delay(e,120),120)
    def test_diagnostic_is_opt_in_and_one_shot(self):
        cloud=Mock()
        state={'next_at':1000,'capacity_diagnostic_done':True}
        with patch.dict('os.environ',{'CAPACITY_DIAGNOSTIC':'1'}):
            capacity_diagnostic(cloud,Mock(),state)
        cloud.capacity.assert_not_called()
        with patch.dict('os.environ',{'CAPACITY_DIAGNOSTIC':'0'}):
            capacity_diagnostic(cloud,Mock(),{'next_at':1000})
        cloud.capacity.assert_not_called()
    def test_staged_diagnostic_all_stages(self):
        import grabber
        clock=[1000.0]
        cloud=Mock()
        cloud.capacity.return_value=([dict(ocpus=1,ram=6,status='OUT_OF_HOST_CAPACITY',count=None)],0.6)
        s={'next_at':0}
        with patch.dict('os.environ',{'CAPACITY_STAGED_DIAGNOSTIC':'1'}), patch.object(grabber,'time') as tm, patch.object(grabber,'wait',side_effect=lambda n: clock.__setitem__(0,clock[0]+n)), patch.object(grabber,'save'), patch.object(grabber,'report'), patch.object(grabber,'STOP',False):
            tm.time.side_effect=lambda: clock[0]
            for _ in range(100):
                s['next_at']=clock[0]+90
                capacity_staged_diagnostic(cloud,Mock(),s)
                if s.get('capacity_staged_v1',{}).get('done'): break
                clock[0]=s['next_at']
        d=s['capacity_staged_v1']
        self.assertTrue(d['done'])
        self.assertEqual(d['outcome'],'completed all stages')
        self.assertEqual(d['sent'],250)
        self.assertEqual(cloud.capacity.call_count,250)
        self.assertEqual([d['results'][str(g)]['ok'] for g in STAGED_GAPS],[STAGED_COUNT]*5)
    def test_staged_stops_on_429(self):
        import grabber
        cloud=Mock()
        cloud.capacity.side_effect=oci.exceptions.ServiceError(429,'TooManyRequests',{'retry-after':'180'},'throttled')
        s={'next_at':1090.0}
        with patch.dict('os.environ',{'CAPACITY_STAGED_DIAGNOSTIC':'1'}), patch.object(grabber.time,'time',return_value=1000.0), patch.object(grabber,'save'), patch.object(grabber,'report'), patch.object(grabber,'STOP',False):
            capacity_staged_diagnostic(cloud,Mock(),s)
            capacity_staged_diagnostic(cloud,Mock(),s)
        self.assertEqual(cloud.capacity.call_count,1)
        self.assertTrue(s['capacity_staged_v1']['done'])
        self.assertEqual(s['capacity_staged_v1']['outcome'],'HTTP 429')
        self.assertEqual(s['next_at'],1180.0)
    def test_live_default_gap(self):
        import grabber
        with patch.dict('os.environ',{},clear=True):
            self.assertEqual(grabber.live_base(),0.5)
    def test_live_shape_selection(self):
        from grabber import available_spec
        self.assertIsNone(available_spec([dict(ocpus=1,ram=6,status='OUT_OF_HOST_CAPACITY',count=None)]))
        self.assertIsNone(available_spec([dict(ocpus=2,ram=12,status='AVAILABLE',count=0)]))
        self.assertIsNone(available_spec([dict(ocpus=4,ram=24,status='AVAILABLE',count=1)]))
        self.assertEqual(available_spec([dict(ocpus=1,ram=6,status='AVAILABLE',count=None),dict(ocpus=2,ram=12,status='AVAILABLE',count=1)]),(2,12))
    def test_live_throttle_preserves_cooldown(self):
        import grabber
        e=Mock(); e.headers={'Retry-After':'300'}
        s={'capacity_delay':0.5,'next_at':1090}
        with patch.dict('os.environ',{'CAPACITY_LIVE_DELAY':'0.5'}), patch.object(grabber.time,'time',return_value=1000), patch.object(grabber.random,'randint',return_value=0):
            self.assertEqual(grabber.live_throttle(s,e),300)
            self.assertEqual(s['capacity_delay'],1.0)
            self.assertEqual(s['oci_cooldown_until'],1300)
            self.assertEqual(s['next_at'],1300)
            self.assertEqual(s['capacity_next_at'],1300)
if __name__=='__main__': unittest.main()
