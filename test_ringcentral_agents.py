import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch
import ringcentral_agents as rc

def user(ext, **k): return NS(**{"token_id": "t"+ext, "user_id": ext, "display_name": None, "agency_zoom_employee_name": None, "email": None, "transfer_number": None, **k})
def person(ext, *numbers): return {"extension": ext, "name": "P"+ext, "email": f"p{ext}@x.test", "numbers": list(numbers)}

class AgentsTest(unittest.TestCase):
    def test_plan(self):
        users = [user("101", email="own@x.test"), user("102", transfer_number="+15095550199", email="b@x.test"), user("103"), user("104")]
        people = [person("101", "+15095550101"), person("102", "+15095550102"), person("103", "+15095550103", "+15095550113"), person("105", "+15095550105")]
        plan = {r["extension"]: r for r in rc.build_plan(users, people)}
        got = lambda e: (plan[e]["number"], plan[e]["email"], plan[e]["pick"], plan[e]["existing"])
        self.assertEqual(got("101"), ("+15095550101", "own@x.test", True, True))
        self.assertEqual(got("102"), ("+15095550199", "b@x.test", False, True))   # saved number kept
        self.assertEqual(got("103"), ("", "p103@x.test", False, True))            # two numbers: admin picks
        self.assertEqual(got("104"), ("", "", False, True))
        self.assertEqual(got("105"), ("+15095550105", "p105@x.test", False, False))
    def test_directory(self):
        pages = {("account/~/phone-number", 1): [{"usageType": "DirectNumber", "phoneNumber": "+15095550101", "extension": {"extensionNumber": "101"}}, {"usageType": "MainCompanyNumber", "phoneNumber": "+15095550000"}],
                 ("account/~/phone-number", 2): [{"usageType": "DirectNumber", "phoneNumber": "+15095550102", "extension": {"extensionNumber": "102"}}],
                 ("account/~/extension", 1): [{"extensionNumber": "101", "type": "User", "status": "Enabled", "name": "Al", "contact": {"email": "AL@x.test"}}, {"extensionNumber": "9", "type": "Department", "status": "Enabled"}],
                 ("account/~/extension", 2): [{"extensionNumber": "102", "type": "User", "status": "Enabled", "name": "Bo"}]}
        get = lambda path, params: NS(status_code=200, json=lambda: {"records": pages[path, params["page"]], "paging": {"totalPages": 2}})
        with patch.object(rc, "ringcentral_api_get", get):
            self.assertEqual(rc.fetch_directory(), [{"extension": "101", "name": "Al", "email": "al@x.test", "numbers": ["+15095550101"]}, {"extension": "102", "name": "Bo", "email": "", "numbers": ["+15095550102"]}])
    def test_refused(self):
        with patch.object(rc, "ringcentral_api_get", lambda *a: NS(status_code=403, text="")), self.assertRaisesRegex(rc.DirectoryError, "Read Accounts"): rc.fetch_directory()

if __name__ == "__main__": unittest.main()
