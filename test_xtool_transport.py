"""Offline transport tests. All tokens and URLs are dummy values."""

from email.message import Message
import io
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from urllib.request import HTTPSHandler, Request, build_opener
from urllib.response import addinfourl

from xtool_cloud import Cloud, CloudRedirectHandler, request


class RequestTests(unittest.TestCase):
    def setUp(self):
        self.opener = self.enterContext(patch("xtool_cloud.build_opener")).return_value

    def test_overlong_stream_is_bounded_without_content_length(self):
        response = io.BytesIO(b"123456789")
        response.headers = {}
        with patch.object(self.opener, "open", return_value=response) as network:
            with self.assertRaisesRegex(ValueError, "5-byte download limit"):
                request("https://example.com/private?token=secret", max_bytes=5)
        network.assert_called_once()
        self.assertTrue(response.closed)

    def test_declared_oversize_body_is_rejected_without_reading(self):
        response = Mock(headers={"Content-Length": "6"})
        with patch.object(self.opener, "open") as network:
            network.return_value.__enter__.return_value = response
            with self.assertRaisesRegex(ValueError, "5-byte download limit"):
                request("https://example.com/private?token=secret", max_bytes=5)
        response.read1.assert_not_called()
        network.assert_called_once()

    def test_get_retries_transient_failure_but_writes_are_never_retried(self):
        response = io.BytesIO(b"okay")
        response.headers = {}
        failure = URLError("https://example.com/private?token=secret")
        with patch.object(self.opener, "open", side_effect=[failure, response]) as network, patch("xtool_cloud.time.sleep"):
            self.assertEqual(request("https://example.com/private?token=secret"), b"okay")
            self.assertEqual(network.call_count, 2)
        for method in ("POST", "PUT"):
            with self.subTest(method=method), patch.object(self.opener, "open", side_effect=failure) as network:
                with self.assertRaises(ValueError) as error:
                    request("https://example.com/private?token=secret", method=method, data=b"{}")
                self.assertNotIn("secret", str(error.exception))
                self.assertNotIn("example.com", str(error.exception))
                network.assert_called_once()

    def test_http_error_hides_signed_urls_and_is_not_retried_for_auth(self):
        failure = HTTPError("https://example.com/private?token=secret", 403, "secret", {}, None)
        with patch.object(self.opener, "open", side_effect=failure) as network:
            with self.assertRaisesRegex(ValueError, r"^Cloud request failed \(HTTP 403\)$"):
                request("https://example.com/private?token=secret")
        network.assert_called_once()

    def test_get_retry_count_is_bounded(self):
        with patch.object(self.opener, "open", side_effect=TimeoutError("secret")) as network, patch("xtool_cloud.time.sleep"):
            with self.assertRaisesRegex(ValueError, "timed out"):
                request("https://example.com/private?token=secret")
        self.assertEqual(network.call_count, 3)

    def test_slow_stream_has_a_total_deadline(self):
        response = Mock(headers={})
        with patch.object(self.opener, "open") as network, patch("xtool_cloud.time.monotonic", side_effect=[0, 0, 61, 61]):
            network.return_value.__enter__.return_value = response
            with self.assertRaisesRegex(ValueError, "timed out"):
                request("https://example.com/private?token=secret")
        response.read1.assert_not_called()
        network.assert_called_once()

    def test_api_error_does_not_echo_server_messages(self):
        cloud = Cloud("not-a-real-token")
        with patch("xtool_cloud.request", return_value=b'{"code":123,"message":"signed-url?token=secret"}'):
            with self.assertRaisesRegex(ValueError, "^xTool API error 123$"):
                cloud.api("/test")


class RedirectTests(unittest.TestCase):
    def test_authenticated_cross_origin_redirect_is_blocked_without_reading_body(self):
        for header in ("uToken", "Authorization", "Cookie", "Proxy-Authorization"):
            for target in ("https://different.example.invalid/next?secret=dummy", "https://api.example.invalid:444/next"):
                with self.subTest(header=header, target=target):
                    handler = CloudRedirectHandler(float("inf"))
                    handler.parent = Mock()
                    body = Mock()
                    headers = Message()
                    headers["Location"] = target
                    req = Request("https://api.example.invalid/file", headers={header: "dummy-secret"})
                    with self.assertRaisesRegex(ValueError, "cannot redirect to a different origin") as error:
                        handler.http_error_302(req, body, 302, "Found", headers)
                    self.assertNotIn("dummy", str(error.exception))
                    handler.parent.open.assert_not_called()
                    body.read.assert_not_called()
                    body.close.assert_called_once()

    def test_downgrades_and_url_userinfo_are_blocked_even_for_public_downloads(self):
        for target in ("http://different.example.invalid/next", "ftp://example.invalid/file",
                       "https://user:dummy@example.invalid/file", "https://@example.invalid/file",
                       "https://example.invalid:dummy/file"):
            with self.subTest(target=target):
                handler = CloudRedirectHandler(float("inf"))
                handler.parent = Mock()
                body = Mock()
                headers = Message()
                headers["Location"] = target
                with self.assertRaisesRegex(ValueError, "credential-free HTTPS") as error:
                    handler.http_error_302(Request("https://api.example.invalid/file"), body, 302, "Found", headers)
                self.assertNotIn("dummy", str(error.exception))
                handler.parent.open.assert_not_called()
                body.read.assert_not_called()
                body.close.assert_called_once()
                with patch("xtool_cloud.build_opener") as opener:
                    with self.assertRaisesRegex(ValueError, "credential-free HTTPS"):
                        request(target)
                    opener.assert_not_called()

    def test_same_origin_auth_and_public_https_redirects_keep_stdlib_method_semantics(self):
        handler = CloudRedirectHandler(float("inf"))
        same_origin = Request("https://API.EXAMPLE.INVALID:443/file", headers={"uToken": "dummy"})
        redirected = handler.redirect_request(same_origin, None, 302, "Found", {}, "https://api.example.invalid/next")
        self.assertEqual(redirected.get_header("Utoken"), "dummy")
        self.assertEqual(redirected.get_method(), "GET")
        public = handler.redirect_request(Request("https://asset.example.invalid/file"), None, 307, "Temporary", {},
                                            "https://cdn.example.invalid/file")
        self.assertEqual(public.full_url, "https://cdn.example.invalid/file")
        post = Request("https://api.example.invalid/file", data=b"{}", headers={"uToken": "dummy"}, method="POST")
        redirected = handler.redirect_request(post, None, 303, "See Other", {}, "https://api.example.invalid/result")
        self.assertEqual(redirected.get_method(), "GET")
        self.assertIsNone(redirected.data)
        for method, code in (("POST", 307), ("POST", 308), ("PUT", 302)):
            with self.subTest(method=method, code=code), self.assertRaises(HTTPError):
                handler.redirect_request(Request("https://api.example.invalid/file", data=b"{}", method=method),
                                         None, code, "Redirect", {}, "https://api.example.invalid/result")

    def test_redirect_timeout_uses_remaining_deadline_and_never_drains_body(self):
        handler = CloudRedirectHandler(60)
        handler.parent = Mock()
        body = Mock()
        headers = Message()
        headers["Location"] = "../next"
        req = Request("https://api.example.invalid/path/file", headers={"uToken": "dummy"})
        with patch("xtool_cloud.time.monotonic", return_value=59):
            handler.http_error_302(req, body, 302, "Found", headers)
        self.assertEqual(handler.parent.open.call_args.kwargs["timeout"], 1)
        self.assertEqual(handler.parent.open.call_args.args[0].full_url, "https://api.example.invalid/next")
        body.read.assert_not_called()
        body.close.assert_called_once()
        handler.parent.open.reset_mock()
        with patch("xtool_cloud.time.monotonic", return_value=60), self.assertRaises(TimeoutError):
            handler.http_error_302(req, Mock(), 302, "Found", headers)
        handler.parent.open.assert_not_called()

    def test_real_opener_follows_public_redirect_and_sanitizes_blocked_auth_redirect(self):
        # A fake HTTPS transport exercises urllib's real redirect dispatch without
        # opening sockets or using real credentials.
        requests = []
        bodies = []
        class Transport(HTTPSHandler):
            def https_open(self, req):
                requests.append(req)
                headers = Message()
                if len(requests) == 1:
                    headers["Location"] = "https://cdn.example.invalid/final"
                body = io.BytesIO(b"redirect body" if len(requests) == 1 else b"okay")
                bodies.append(body)
                response = addinfourl(body, headers, req.full_url, 302 if len(requests) == 1 else 200)
                response.msg = "Found" if len(requests) == 1 else "OK"
                return response
        for headers in ({}, {"uToken": "dummy-secret"}):
            with self.subTest(headers=bool(headers)):
                requests.clear()
                bodies.clear()
                with patch("xtool_cloud.build_opener", side_effect=lambda handler: build_opener(handler, Transport())):
                    if headers:
                        with self.assertRaisesRegex(ValueError, "cannot redirect to a different origin"):
                            request("https://api.example.invalid/file", headers=headers)
                        self.assertEqual(len(requests), 1)
                    else:
                        self.assertEqual(request("https://api.example.invalid/file"), b"okay")
                        self.assertEqual(len(requests), 2)
                self.assertTrue(all(body.closed for body in bodies))

    def test_redirect_chain_is_bounded_without_retries_or_body_reads(self):
        requests = []
        bodies = []
        class Transport(HTTPSHandler):
            def https_open(self, req):
                requests.append(req)
                headers = Message()
                headers["Location"] = f"https://cdn.example.invalid/hop/{len(requests)}"
                body = Mock()
                bodies.append(body)
                response = addinfourl(body, headers, req.full_url, 302)
                response.msg = "Found"
                return response
        with patch("xtool_cloud.build_opener", side_effect=lambda handler: build_opener(handler, Transport())):
            with self.assertRaisesRegex(ValueError, "redirect limit"):
                request("https://cdn.example.invalid/start")
        self.assertEqual(len(requests), 11)
        for body in bodies:
            body.read.assert_not_called()
            body.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
