"""Retry and backoff for USAJOBS requests, with sleep mocked out."""

import io
import json
import unittest
from email.message import Message
from unittest import mock
from urllib.error import HTTPError, URLError

from usajobs_monitor import api

PAYLOAD = {"SearchResult": {"SearchResultCountAll": 0, "SearchResultItems": []}}


def ok():
    response = mock.MagicMock()
    response.__enter__.return_value.read.return_value = json.dumps(PAYLOAD).encode()
    return response


def http_error(code, retry_after=None):
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return HTTPError(api.USAJOBS_SEARCH_URL, code, "error", headers, io.BytesIO(b"body text"))


class RetryTests(unittest.TestCase):
    def fetch(self, *outcomes):
        with mock.patch.object(api, "urlopen", side_effect=list(outcomes)) as urlopen, \
             mock.patch.object(api.time, "sleep") as sleep:
            try:
                return api.fetch_usajobs({"Keyword": "x"}, "e@example.com", "key"), urlopen, sleep
            except RuntimeError as exc:
                return exc, urlopen, sleep

    def test_success_needs_no_retry(self):
        result, urlopen, sleep = self.fetch(ok())
        self.assertEqual((result, urlopen.call_count, sleep.call_count), (PAYLOAD, 1, 0))

    def test_network_error_and_5xx_retry_with_exponential_backoff(self):
        result, urlopen, sleep = self.fetch(URLError("dns"), http_error(503), http_error(500), ok())
        self.assertEqual(result, PAYLOAD)
        self.assertEqual(urlopen.call_count, 4)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [2.0, 4.0, 8.0])

    def test_429_honors_retry_after_with_cap(self):
        result, _, sleep = self.fetch(http_error(429, "7"), http_error(429, "9999"), ok())
        self.assertEqual(result, PAYLOAD)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [7.0, api.MAX_RETRY_AFTER])

    def test_client_error_is_not_retried(self):
        result, urlopen, sleep = self.fetch(http_error(401))
        self.assertIsInstance(result, RuntimeError)
        self.assertIn("HTTP 401", str(result))
        self.assertEqual((urlopen.call_count, sleep.call_count), (1, 0))

    def test_gives_up_after_max_attempts(self):
        result, urlopen, sleep = self.fetch(*[URLError("down")] * api.MAX_ATTEMPTS)
        self.assertIsInstance(result, RuntimeError)
        self.assertIn("Unable to reach USAJOBS API", str(result))
        self.assertEqual((urlopen.call_count, sleep.call_count), (api.MAX_ATTEMPTS, api.MAX_ATTEMPTS - 1))

    def test_request_headers_and_empty_params(self):
        with mock.patch.object(api, "urlopen", return_value=ok()) as urlopen:
            api.fetch_usajobs({"Keyword": "budget", "RemunerationMinimumAmount": None}, "e@example.com", "key")
        request = urlopen.call_args.args[0]
        self.assertEqual(request.get_header("Authorization-key"), "key")
        self.assertEqual(request.get_header("User-agent"), "e@example.com")
        self.assertNotIn("Remuneration", request.full_url)

    def test_date_posted_zero_is_sent(self):
        # 0 is a valid DatePosted, not an empty value to leave out.
        with mock.patch.object(api, "urlopen", return_value=ok()) as urlopen:
            api.fetch_usajobs({"Keyword": "budget", "DatePosted": 0}, "e@example.com", "key")
        self.assertIn("DatePosted=0", urlopen.call_args.args[0].full_url)


class NoRedirectTests(unittest.TestCase):
    def test_redirect_is_an_error_and_the_key_never_follows(self):
        import http.server
        import threading
        from urllib.request import Request
        from usajobs_monitor.net import open_url

        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                seen.append((self.path, self.headers.get("Authorization-Key")))
                if self.path == "/start":
                    self.send_response(302)
                    self.send_header("Location", "/elsewhere")
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"{}")

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/start"
        with mock.patch.dict("os.environ", {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}):
            with self.assertRaises(HTTPError) as caught:
                open_url(Request(url, headers={"Authorization-Key": "secret"}), 5)
        self.assertEqual(caught.exception.code, 302)
        self.assertEqual(seen, [("/start", "secret")])

    def test_api_and_delivery_share_the_no_redirect_opener(self):
        from usajobs_monitor import delivery, net
        with mock.patch.object(net, "open_url", return_value="opened") as opened:
            self.assertEqual(api.urlopen("request", 1), "opened")
            self.assertEqual(delivery._open("request", 1), "opened")
        self.assertEqual(opened.call_count, 2)


class DisplayTextTests(unittest.TestCase):
    def test_descriptor_decodes_entities_in_names_only(self):
        item = {"MatchedObjectDescriptor": {"PositionTitle": "Management &amp; Program Analyst",
                                            "OrganizationName": "Office of Budget &amp;amp; Finance",
                                            "DepartmentName": "Department of Examples",
                                            "QualificationSummary": "Keep &amp; as sent"}}
        job = api.descriptor(item)
        self.assertEqual(job["PositionTitle"], "Management & Program Analyst")
        self.assertEqual(job["OrganizationName"], "Office of Budget & Finance")
        self.assertEqual(job["QualificationSummary"], "Keep &amp; as sent")
        self.assertEqual(api.descriptor({}), {})

    def test_plain_text_leaves_plain_ampersands_and_lookalikes(self):
        from usajobs_monitor.jobs import plain_text
        for text in ("Budget & Finance", "R&D Program Analyst", "Budget &regulatory", "S&B", "AT&T", ""):
            self.assertEqual(plain_text(text), text)
        self.assertEqual(plain_text("Analyst &lt;GS-13&gt; &#38; &#x26; &quot;Lead&quot;"),
                         'Analyst <GS-13> & & "Lead"')
        self.assertEqual(plain_text(None), "")


class DedupeTests(unittest.TestCase):
    CONFIG = {"credentials": {"email": "e", "api_key": "k"},
              "search": {"target_role_keywords": ["a", "b"], "locations": ["Bethesda"]}}

    @staticmethod
    def page(*postings):
        items = [{"MatchedObjectDescriptor": {"PositionID": announcement, "PositionTitle": "Budget Analyst",
                                              **({"PositionURI": f"https://www.usajobs.gov/job/{control}"}
                                                 if control else {})}}
                 for announcement, control in postings]
        return {"SearchResult": {"SearchResultCountAll": len(items), "SearchResultItems": items}}

    def search(self, *pages):
        with mock.patch.object(api, "fetch_usajobs", side_effect=list(pages)):
            jobs, _, _ = api.search_all_jobs(self.CONFIG)
        return [(job["PositionID"], job.get("PositionURI", "").rpartition("/")[2]) for job in jobs]

    def test_a_posting_found_by_two_searches_is_kept_once(self):
        self.assertEqual(self.search(self.page(("A-1", "800000001"), ("A-2", "800000002")),
                                     self.page(("A-2", "800000002"), ("A-3", "800000003"))),
                         [("A-1", "800000001"), ("A-2", "800000002"), ("A-3", "800000003")])

    def test_two_postings_that_share_an_announcement_number_are_both_kept(self):
        # Announcement numbers are the agency's own, so two agencies can use the same one.
        self.assertEqual(self.search(self.page(("26-01", "800000001"), ("26-01", "800000002")),
                                     self.page(("26-01", "800000002"))),
                         [("26-01", "800000001"), ("26-01", "800000002")])

    def test_without_a_link_the_announcement_number_still_tells_postings_apart(self):
        self.assertEqual(self.search(self.page(("A-1", ""), ("A-2", "")), self.page(("A-2", ""), ("A-1", ""))),
                         [("A-1", ""), ("A-2", "")])


if __name__ == "__main__":
    unittest.main()
