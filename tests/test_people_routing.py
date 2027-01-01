"""The real server on pawed.io: creator-page addresses must reach the creator-page code, not the host gate."""
import http.client
import threading
import unittest
from http.server import ThreadingHTTPServer

import helpers  # noqa: F401
import app


class Routing(unittest.TestCase):
    def test_creator_pages_pass_the_pawed_host_gate(self):
        app.Handler.log_message = lambda *a: None
        srv = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            for path in ("/person/dana-cohen?lang=en", "/vidsum/people"):
                c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
                c.request("GET", path, headers={"Host": "pawed.io"})
                r = c.getresponse()
                r.read()
                # a signed-out visitor gets the creator code's own plain 404; the gate's 404 is JSON
                self.assertEqual((r.status, r.getheader("Content-Type")), (404, "text/html; charset=utf-8"), path)
        finally:
            srv.shutdown()
            srv.server_close()
