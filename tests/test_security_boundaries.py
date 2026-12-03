"""Regression checks for authorization, credential handling, and outbound policy."""

import socket
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from unittest.mock import Mock, patch

import app
from binderbridge import public_http
from tests.base import BinderBridgeTestCase


class SecurityBoundaryTests(BinderBridgeTestCase):
    def request(self, path="/login", headers=None):
        request = app.App.__new__(app.App)
        request.path = path
        request.client_address = ("127.0.0.1", 1234)
        request.headers = headers or {}
        request.html = Mock()
        request.redirect_with_session = Mock()
        return request

    def test_startup_assigns_one_owner_to_concurrent_registrations(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(app.create_user, "first-member", "test-password", "First")
            second = pool.submit(app.create_user, "second-member", "test-password", "Second")
            first.result()
            second.result()

        roles = [record["role"] for record in app.rows("SELECT role FROM users ORDER BY id")]
        self.assertEqual(roles, [app.ROLE_OWNER, app.ROLE_MEMBER])

    def test_registration_rolls_back_an_unredeemable_invite(self):
        owner_id = app.create_user("site-owner", "test-password", "Site Owner")
        app.set_invite_only_registration(True)
        invite = app.create_registration_invite(owner_id, "member@example.test")
        request = self.request("/register", {"Sec-Fetch-Site": "same-origin"})
        request.read_form = Mock(return_value={
            "username": ["invited-member"],
            "password": ["test-password"],
            "invite_token": [invite["token"]],
        })

        with patch.object(app, "accept_registration_invite", side_effect=ValueError("Invite is no longer available.")):
            request.dispatch("POST")
        self.assertEqual(request.html.call_args.args[1], HTTPStatus.BAD_REQUEST)
        self.assertIsNone(app.get_user_by_username("invited-member"))
        self.assertEqual(app.row("SELECT COUNT(*) AS count FROM registration_attempts")["count"], 0)
        request.redirect_with_session.assert_not_called()

        request.dispatch("POST")
        user = app.get_user_by_username("invited-member")
        self.assertEqual(user["email"], "member@example.test")
        self.assertIsNone(app.registration_invite_from_token(invite["token"]))
        request.redirect_with_session.assert_called_once()

    def test_backup_restore_checks_owner_before_reading_the_upload(self):
        owner_id = app.create_user("site-owner", "test-password", "Site Owner")
        request = self.request("/admin/backups/restore")
        request.not_found = Mock()
        request.read_multipart_form = Mock(return_value=({}, {}))

        request.admin_backup_restore({"role": app.ROLE_ADMIN})
        request.not_found.assert_called_once()
        request.read_multipart_form.assert_not_called()
        request.admin_backup_restore(app.row("SELECT * FROM users WHERE id = ?", (owner_id,)))
        request.read_multipart_form.assert_called_once()
        self.assertEqual(request.html.call_args.args[1], HTTPStatus.BAD_REQUEST)

    def test_recovery_email_uses_configured_origin_or_queues_manual_recovery(self):
        user_id = app.create_user("recover-member", "test-password", "Member", email="member@example.test")
        request = self.request("/password/forgot", {"Host": "other.example.test"})
        request.read_form = Mock(return_value={"identifier": ["recover-member"]})

        with patch.object(app, "email_delivery_configured", return_value=True):
            with patch.object(app, "send_password_recovery_email", return_value=(True, "")) as send:
                request.password_recovery("POST", None)
                send.assert_not_called()
                pending = app.row("SELECT status FROM password_recovery_requests WHERE user_id = ?", (user_id,))
                self.assertEqual(pending["status"], "pending")

                app.set_public_base_url_setting("https://cards.example.test")
                request.password_recovery("POST", None)
                self.assertTrue(send.call_args.args[1].startswith("https://cards.example.test/password/reset?"))

    def test_browser_auth_routes_require_same_origin_evidence(self):
        for path, handler in (
            ("/login", "login"),
            ("/login/2fa", "login_two_factor"),
            ("/login/passkey", "login_passkey_complete"),
            ("/register", "register"),
        ):
            with self.subTest(path=path):
                request = self.request(path, {"Sec-Fetch-Site": "same-site"})
                route = Mock()
                setattr(request, handler, route)
                request.dispatch("POST")
                route.assert_not_called()
                self.assertEqual(request.html.call_args.args[1], HTTPStatus.FORBIDDEN)

                request.headers = {"Sec-Fetch-Site": "same-origin"}
                request.dispatch("POST")
                route.assert_called_once()

        request = self.request(headers={"Host": "cards.example.test", "Origin": "http://cards.example.test:80"})
        self.assertTrue(request.browser_auth_request_allowed())
        request.headers["Origin"] = "null"
        self.assertFalse(request.browser_auth_request_allowed())

    def test_two_factor_budget_is_checked_before_code_verification(self):
        user_id = app.create_user("two-factor-member", "test-password", "Member")
        challenge, _ = app.create_two_factor_challenge(user_id)
        with patch.object(app, "rate_limit_allowed", return_value=False) as allowed:
            with patch.object(app, "verify_user_two_factor") as verify:
                with self.assertRaises(app.RateLimitError):
                    app.complete_two_factor_login(challenge, "")
                allowed.assert_called_once_with("two_factor_login", f"user:{user_id}")
                verify.assert_not_called()

    def test_access_log_omits_bearer_credentials(self):
        request = self.request()
        request.command = "GET"
        request.log_message = Mock()
        for path, expected in (
            ("/password/reset?token=placeholder", "/password/reset"),
            ("/register?invite=placeholder", "/register"),
            ("/share/placeholder/photos/42", "/share/[redacted]"),
            ("/collection", "/collection"),
        ):
            with self.subTest(path=path):
                request.path = path
                request.log_request(HTTPStatus.OK, 123)
                self.assertEqual(request.log_message.call_args.args[2], expected)

    def test_scryfall_label_only_links_to_scryfall_https(self):
        valid = "https://scryfall.com/card/fixture?lang=en&view=full"
        self.assertIn("lang=en&amp;view=full", app.render_scryfall_link(valid))
        for invalid in ("https://cards.example.test/card", "//scryfall.com/card", "http://scryfall.com/card"):
            with self.subTest(url=invalid):
                self.assertEqual(app.render_scryfall_link(invalid), "")

    def test_outbound_transport_connects_to_the_checked_address(self):
        destination = ("93.184.215.14", 443)
        address = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", destination)
        with patch.object(public_http.socket, "getaddrinfo", return_value=[address]) as lookup:
            with patch.object(public_http.socket, "socket") as create_socket:
                connection = public_http._PublicHTTPSConnection("cards.example.test", timeout=5)
                with patch.object(connection._context, "wrap_socket", return_value=Mock()) as wrap:
                    connection.connect()
                self.assertIsNone(connection._tunnel_host)
                wrap.assert_called_once_with(create_socket.return_value, server_hostname="cards.example.test")
                lookup.assert_called_once_with("cards.example.test", 443, type=socket.SOCK_STREAM)
                create_socket.return_value.connect.assert_called_once_with(destination)

    def test_outbound_transport_rejects_nonpublic_addresses_before_dialing(self):
        for host in ("::1", "fec0::1", "::ffff:127.0.0.1"):
            with self.subTest(host=host):
                address = (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (host, 80, 0, 0))
                with patch.object(public_http.socket, "getaddrinfo", return_value=[address]):
                    with patch.object(public_http.socket, "socket") as create_socket:
                        with self.assertRaisesRegex(ValueError, "public destination"):
                            public_http._PublicHTTPConnection("cards.example.test", timeout=5).connect()
                        create_socket.assert_not_called()
