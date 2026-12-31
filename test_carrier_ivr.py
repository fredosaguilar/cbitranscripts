import datetime, os, sys, unittest
from types import SimpleNamespace
from unittest.mock import patch, Mock
from fastapi import HTTPException
import carrier_ivr as ivr
import carrier_connect_portal as portal

class RuleTest(unittest.TestCase):
    def test_wa_preserves_zero(self):
        self.assertEqual(ivr.prepare_policy_number("Progressive","00123456-2",confirmed_state="WA"),("00123456",True))
    def test_or_preserves_suffix(self):
        self.assertEqual(ivr.prepare_policy_number("Progressive","00123456-2",confirmed_state="OR"),("00123456-2",False))
    def test_other_carrier_untouched(self):
        self.assertEqual(ivr.prepare_policy_number("Other","00123456-2",confirmed_state="WA"),("00123456-2",False))
    def test_no_dash(self):
        self.assertEqual(ivr.prepare_policy_number("Progressive","00123456"),("00123456",False))
    def test_unknown_state_raises(self):
        with self.assertRaises(ivr.PolicyInputError):
            ivr.prepare_policy_number("Progressive","00123456-2")
    def test_conflicting_state_raises(self):
        with self.assertRaises(ivr.PolicyInputError):
            ivr.prepare_policy_number("Progressive","00123456-2",authoritative_state="OR",confirmed_state="WA")
    def test_ambiguous_base_raises(self):
        for value in ("AB23456-2","00123456-","-00123456"):
            with self.subTest(value=value), self.assertRaises(ivr.PolicyInputError):
                ivr.prepare_policy_number("Progressive",value,confirmed_state="WA")
    def test_unmapped_route_never_suggests_digit(self):
        self.assertNotIn("press 1",ivr.route_instructions("Progressive",ivr.PROGRESSIVE_AGENT_LINE,"policy_service"))
    def test_stale_or_single_observation_not_used(self):
        today=datetime.date(2026,12,30)
        route=dict(ivr.ROUTE_MAP,status="reviewed",reviewed_on="2026-10-01",steps=[{"prompt":"press 7 for example","digit":"7","observed_twice":True}])
        self.assertNotIn("press 7 once",ivr.route_instructions("Progressive",ivr.PROGRESSIVE_AGENT_LINE,"policy_service",route,today))
        route["reviewed_on"]="2026-12-30";route["steps"][0]["observed_twice"]=False
        self.assertNotIn("press 7 once",ivr.route_instructions("Progressive",ivr.PROGRESSIVE_AGENT_LINE,"policy_service",route,today))
        route["steps"][0]["observed_twice"]=True
        self.assertIn("press 7 once",ivr.route_instructions("Progressive",ivr.PROGRESSIVE_AGENT_LINE,"policy_service",route,today))
        self.assertNotIn("press 7 once",ivr.route_instructions("Progressive",ivr.PROGRESSIVE_AGENT_LINE,"billing",route,today))
    def test_review_requires_matching_public_observations(self):
        a=[{"prompt":"For sample service, press 7","digit":"7"}]
        today=datetime.date.today().isoformat()
        self.assertEqual(ivr.review_observations(a,a,reviewed_on=today,reviewer_confirmed=True)["status"],"reviewed")
        for b in ([{"prompt":"For sample service, press 6","digit":"6"}],a):
            with self.assertRaises(ValueError):
                ivr.review_observations(a,b,reviewed_on=today,reviewer_confirmed=b!=a)
        private=[{"prompt":"Synthetic policy 12345678","digit":"7"}]
        with self.assertRaises(ValueError):
            ivr.review_observations(private,private,reviewed_on=today,reviewer_confirmed=True)
    def test_metrics_include_failed_attempts(self):
        result=ivr.summarize_calls([{"result":"transfer_reported","seconds":100,"cost_cents":20},{"result":"failed","seconds":50,"cost_cents":10}])
        self.assertEqual(result["cost_per_reported_transfer_cents"],30)
        self.assertEqual(result["mean_seconds"],75)
    def test_synthetic_only_call_payload(self):
        record={"policy_id":1,"carrier":"Progressive","number":"00123456-2","active":True,"status":"Active","effective":"2020-01-01","expires":"2099-01-01"}
        kwargs=dict(search=lambda _:[],policies=lambda _:[record],scope="pilot",approved={"42":"Synthetic business"})
        lookup=portal.dispatch(portal.CarrierRequest(action="lookup",customerId="42"),**kwargs)
        self.assertTrue(lookup["policies"][0]["requiresPolicyState"])
        with self.assertRaises(HTTPException):
            portal.dispatch(portal.CarrierRequest(action="validate",customerId="42",policyKey="policy:1",department="policy_service",confirmed=True),**kwargs)
        dry=portal.dispatch(portal.CarrierRequest(action="validate",customerId="42",policyKey="policy:1",department="policy_service",confirmed=True,policyState="WA"),**kwargs)
        self.assertTrue(dry["waSuffixRemoved"]);self.assertTrue(dry["dryRun"])
        self.assertNotIn("00123456",str(dry))
        cfg=("x"*32,"+12025550101","agent_synthetic","Progressive",ivr.PROGRESSIVE_AGENT_LINE)
        response=Mock(status_code=200); response.json.return_value={"call_id":"call_synthetic12345"}
        post=Mock(return_value=response)
        with patch.object(portal,"_live_config",return_value=cfg),patch.dict(portal._placed,clear=True),patch.dict(sys.modules,{"requests":SimpleNamespace(post=post)}):
            res=portal.dispatch(portal.CarrierRequest(action="start",customerId="42",policyKey="policy:1",department="policy_service",confirmed=True,policyState="WA"),caller="a@x.test",transfer="+12025550102",**kwargs)
            self.assertEqual(post.call_args.kwargs["json"]["retell_llm_dynamic_variables"]["policy_number"],"00123456")
            self.assertNotIn("00123456",str(res)); self.assertEqual(record["number"],"00123456-2")
            with self.assertRaises(HTTPException) as err:
                portal.dispatch(portal.CarrierRequest(action="start",customerId="42",policyKey="policy:1",department="policy_service",confirmed=True,policyState="WA"),caller="a@x.test",transfer="+12025550102",**kwargs)
            self.assertEqual(err.exception.status_code,429);self.assertEqual(post.call_count,1)
    def _start(self,post,caller,transfer,dept="policy_service",carrier="Progressive",cfg=("x"*32,"+12025550101","agent_synthetic","Progressive",ivr.PROGRESSIVE_AGENT_LINE)):
        record={"policy_id":1,"carrier":carrier,"number":"00123456","active":True,"status":"Active","effective":"2020-01-01","expires":"2099-01-01"}
        with patch.object(portal,"_live_config",return_value=cfg),patch.dict(sys.modules,{"requests":SimpleNamespace(post=post)}):
            return portal.dispatch(portal.CarrierRequest(action="start",customerId="42",policyKey="policy:1",department=dept,confirmed=True),search=lambda _:[],policies=lambda _:[record],scope="all",approved={},caller=caller,transfer=transfer)
    def _status(self,*a,**k):
        with self.assertRaises(HTTPException) as err: self._start(*a,**k)
        return err.exception.status_code
    def test_transfers_to_the_person_who_called(self):
        response=Mock(status_code=201); response.json.return_value={"call_id":"call_synthetic12345"}; post=Mock(return_value=response)
        sent=lambda: post.call_args.kwargs["json"]["retell_llm_dynamic_variables"]["ringcentral_number"]
        with patch.dict(portal._placed,clear=True):
            self._start(post,"a@x.test","+12025550102"); self.assertEqual(sent(),"+12025550102")
            self.assertEqual(self._status(post,"b@x.test","+12025550103"),429)   # same request, other agent
            self._start(post,"b@x.test","202-555-0103","billing"); self.assertEqual(sent(),"+12025550103")
            self.assertEqual(self._status(post,"A@x.test","+12025550102","claims"),429)   # same agent again
            self.assertEqual(post.call_count,2)
    def test_no_call_without_own_number(self):
        post=Mock()
        with patch.dict(portal._placed,clear=True):
            for bad in (None,"","101","+442071234567","+12025550101",ivr.PROGRESSIVE_AGENT_LINE):
                with self.subTest(bad=bad): self.assertEqual(self._status(post,"a@x.test",bad),409)
            self.assertEqual(self._status(post,"a@x.test","+12025550102",carrier="Other"),403)
        post.assert_not_called()
    def test_refused_call_can_be_retried_but_unclear_cannot(self):
        for code,again in ((401,502),(500,429)):
            with self.subTest(code=code),patch.dict(portal._placed,clear=True):
                post=Mock(return_value=Mock(status_code=code))
                self.assertEqual(self._status(post,"a@x.test","+12025550102"),502)
                self.assertEqual(self._status(post,"a@x.test","+12025550102"),again)
    GOOD={"CBI_CARRIER_LIVE_ENABLED":"true","CBI_CARRIER_RETELL_API_KEY":"k"*30,"CBI_CARRIER_RETELL_FROM":"+15095550100","CBI_CARRIER_RETELL_AGENT":"agent_abc123","CBI_CARRIER_LIVE_CARRIER":"Progressive","CBI_CARRIER_LIVE_TO":"+18777762436"}
    def test_live_settings(self):
        want=("k"*30,"+15095550100","agent_abc123","Progressive","+18777762436")
        with patch.dict(os.environ,self.GOOD): self.assertEqual(portal._live_config(),want)
        messy={k:f' "{v}" ' for k,v in self.GOOD.items()}; messy["CBI_CARRIER_LIVE_TO"]="(877) 776-2436"
        with patch.dict(os.environ,messy): self.assertEqual(portal._live_config(),want)
        for name in self.GOOD:
            for value in ("","bad!"):
                if name=="CBI_CARRIER_LIVE_CARRIER" and value: continue
                with self.subTest(name=name,value=value),patch.dict(os.environ,{**self.GOOD,name:value}):
                    self.assertIsNone(portal._live_config())
                    problems=portal._live_settings()[1]
                    self.assertEqual(len(problems),1); self.assertTrue(problems[0].startswith(name)); self.assertNotIn("bad!",problems[0])
    def test_us_number(self):
        for good in ("5095550123","(509) 555-0123","+15095550123","1-509-555-0123"): self.assertEqual(portal.us_number(good),"+15095550123")
        for bad in (None,"","101","555-0123","+5095550123","0115095550123","509-555-0123 x101"): self.assertIsNone(portal.us_number(bad))
    def test_disabled_no_call(self):
        record={"policy_id":1,"carrier":"Progressive","number":"00123456-2","active":True,"status":"Active","effective":"2020-01-01","expires":"2099-01-01"}
        post=Mock()
        with patch.object(portal,"_live_config",return_value=None),patch.dict(sys.modules,{"requests":SimpleNamespace(post=post)}):
            with self.assertRaises(HTTPException):
                portal.dispatch(portal.CarrierRequest(action="start",customerId="42",policyKey="policy:1",department="policy_service",confirmed=True,policyState="WA"),search=lambda _:[],policies=lambda _:[record],scope="pilot",approved={"42":"Synthetic"})
            post.assert_not_called()

if __name__=="__main__": unittest.main()
