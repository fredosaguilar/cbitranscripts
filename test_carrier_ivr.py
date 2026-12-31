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
        cfg=("x"*32,"+12025550101","+12025550102","agent_synthetic","Progressive",ivr.PROGRESSIVE_AGENT_LINE)
        response=Mock(status_code=200); response.json.return_value={"call_id":"call_synthetic12345"}
        post=Mock(return_value=response)
        with patch.object(portal,"_live_config",return_value=cfg),patch.object(portal,"_last_call",0),patch.dict(sys.modules,{"requests":SimpleNamespace(post=post)}):
            res=portal.dispatch(portal.CarrierRequest(action="start",customerId="42",policyKey="policy:1",department="policy_service",confirmed=True,policyState="WA"),**kwargs)
            self.assertEqual(post.call_args.kwargs["json"]["retell_llm_dynamic_variables"]["policy_number"],"00123456")
            self.assertNotIn("00123456",str(res)); self.assertEqual(record["number"],"00123456-2")
            with self.assertRaises(HTTPException) as err:
                portal.dispatch(portal.CarrierRequest(action="start",customerId="42",policyKey="policy:1",department="policy_service",confirmed=True,policyState="WA"),**kwargs)
            self.assertEqual(err.exception.status_code,429);self.assertEqual(post.call_count,1)
    def test_disabled_no_call(self):
        record={"policy_id":1,"carrier":"Progressive","number":"00123456-2","active":True,"status":"Active","effective":"2020-01-01","expires":"2099-01-01"}
        post=Mock()
        with patch.object(portal,"_live_config",return_value=None),patch.dict(sys.modules,{"requests":SimpleNamespace(post=post)}):
            with self.assertRaises(HTTPException):
                portal.dispatch(portal.CarrierRequest(action="start",customerId="42",policyKey="policy:1",department="policy_service",confirmed=True,policyState="WA"),search=lambda _:[],policies=lambda _:[record],scope="pilot",approved={"42":"Synthetic"})
            post.assert_not_called()

if __name__=="__main__": unittest.main()
