import unittest
from cbi_central_sso import LEGACY_FORMS_URL, destination_for, forms_portal_url_for, portal_return_url

class TestDestination(unittest.TestCase):
    def test_legacy_admin(self): self.assertEqual(destination_for("", "admin", False), "/admin/dashboard")
    def test_legacy_agent(self): self.assertEqual(destination_for("", "agent", False), "/admin/transcripts")
    def test_admin_carrier(self): self.assertEqual(destination_for("carrier", "admin", True), "/admin/carrier-connect")
    def test_disabled_carrier(self):
        with self.assertRaises(PermissionError): destination_for("carrier", "admin", False)
    def test_agent_no_carrier(self):
        with self.assertRaises(PermissionError): destination_for("carrier", "agent", True)
    def test_arbitrary_redirect(self):
        with self.assertRaises(ValueError): destination_for("https://evil.example.com", "admin", True)
    def test_configured_origin(self): self.assertEqual(portal_return_url("https://portal.example.com/"), "https://portal.example.com/portal")
    def test_invalid_origins(self):
        for url in ("http://portal.example.com","//evil.example.com","https://user@evil.example.com","https://portal.example.com/?next=evil", "https://portal.example.com:444","https://portal.example.com/a"):
            with self.subTest(url=url), self.assertRaises(ValueError): portal_return_url(url)
    def test_forms_link(self):
        tools="tools.portal.columbiabasininsurance.com"
        self.assertEqual(forms_portal_url_for(tools, "", True), "https://portal.columbiabasininsurance.com/portal")
        self.assertEqual(forms_portal_url_for("x.example.com", "https://portal.example.com", True), "https://portal.example.com/portal")
        self.assertEqual(forms_portal_url_for(tools, "https://portal.example.com", False), LEGACY_FORMS_URL)
        self.assertEqual(forms_portal_url_for("x.example.com", "bad", True), LEGACY_FORMS_URL)
if __name__=="__main__": unittest.main()
