"""Exercise the trainer against a local HTTP/1.1 node stub."""
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from shbeeb_trainer import make_rpc


class TrainerRPC(unittest.TestCase):
    def test_reuse_and_disconnect(self):
        requests = []

        class Node(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                method = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["method"]
                requests.append((method, self.client_address, self.path))
                if method == "sendrawtransaction" or len(requests) == 101:
                    self.close_connection = True
                    return
                body = b'{"result":132}' if method == "getblockcount" else b'{"error":{"message":"bad"}}'
                self.send_response(200 if method == "getblockcount" else 500)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        with ThreadingHTTPServer(("127.0.0.1", 0), Node) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            rpc = make_rpc(server.server_port, "", "", "my wallet", "test", "test")
            try:
                for _ in range(100):
                    self.assertEqual(rpc("getblockcount"), 132)
                self.assertEqual(len(set(requests)), 1)
                self.assertEqual(requests[0][2], "/wallet/my%20wallet")
                self.assertEqual(rpc("getblockcount"), 132)
                self.assertEqual(len(requests), 102)
                with self.assertRaisesRegex(RuntimeError, "bad"):
                    rpc("invalid")
                with self.assertRaises(ConnectionError):
                    rpc("sendrawtransaction")
                self.assertEqual(sum(m == "sendrawtransaction" for m, _, _ in requests), 1)
            finally:
                rpc.close()
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    unittest.main()
