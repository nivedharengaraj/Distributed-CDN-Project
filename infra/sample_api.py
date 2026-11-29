from flask import Flask, jsonify, request
import socket
import datetime

app = Flask(__name__)


def get_local_ip():
    """Return the IP address this machine uses on the network.

    socket.gethostbyname(socket.gethostname()) often returns 127.0.1.1 on
    Linux, so instead we open a UDP socket toward an outside address and read
    which local IP the OS picks. No data is actually sent.
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "unknown"
    finally:
        s.close()


@app.route("/")
def index():
    return jsonify(
        message="API is reachable",
        host=socket.gethostname(),
        server_ip=get_local_ip(),
        # Behind nginx, remote_addr is the load balancer's IP, so prefer the
        # X-Real-IP header that your nginx config already sets.
        client_ip=request.headers.get("X-Real-IP", request.remote_addr),
    )


@app.route("/health")
def health():
    return jsonify(status="ok", time=datetime.datetime.now().isoformat())


@app.route("/echo", methods=["POST"])
def echo():
    return jsonify(received=request.get_json(silent=True), client=request.remote_addr)


if __name__ == "__main__":
    import os
    import sys

    port = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.environ.get("PORT", 8080))
    print(f"Starting on 0.0.0.0:{port}")
    app.run(host="0.0.0.0", port=port)