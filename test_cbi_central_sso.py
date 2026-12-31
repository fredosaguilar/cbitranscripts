import unittest
from cbi_central_sso import LEGACY_HUB, destination_for, hub_origin, portal_return_url, valid_origin

class TestDestination(unittest.TestCase):
    def test_legacy_admin(self): self.assertEqual(destination_for("", "admin", False), "/admin/dashboard")
    def test_legacy_agent(self): self.assertEqual(destination_for("", "agent", False), "/admin/transcripts")
    def test_admin_carrier(self): self.assertEqual(destination_for("carrier", "admin", True), "/admin/carrier-connect")
    def test_disabled_carrier(self):
        with self.assertRaises(PermissionError): destination_for("carrier", "admin", False)
    def test_agent_carrier(self): self.assertEqual(destination_for("carrier", "agent", True), "/admin/carrier-connect")
    def test_unknown_role_no_carrier(self):
        with self.assertRaises(PermissionError): destination_for("carrier", "guest", True)
    def test_arbitrary_redirect(self):
        with self.assertRaises(ValueError): destination_for("https://evil.example.com", "admin", True)
    def test_configured_origin(self): self.assertEqual(portal_return_url("https://portal.example.com/"), "https://portal.example.com/portal")
    def test_invalid_origins(self):
        for url in ("http://portal.example.com","//evil.example.com","https://user@evil.example.com","https://portal.example.com/?next=evil", "https://portal.example.com:444","https://portal.example.com/a"):
            with self.subTest(url=url), self.assertRaises(ValueError): portal_return_url(url)
    def test_hub_origin(self):
        self.assertEqual(hub_origin("https://sign.example.com", "https://forms.example.com"), "https://sign.example.com")
        self.assertEqual(hub_origin("javascript:alert(1)", "https://forms.example.com/"), "https://forms.example.com")
        self.assertEqual(hub_origin(None, None), LEGACY_HUB)
        for bad in (None, "", "http://a.example.com", "https://a.example.com/x", 5): self.assertIsNone(valid_origin(bad))
if __name__=="__main__": unittest.main()
