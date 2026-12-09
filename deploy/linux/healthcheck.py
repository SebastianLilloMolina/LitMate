"""Comprueba que el proceso WSGI responde por su socket privado."""
import base64
import http.client
import os
from urllib.parse import urlsplit


def main():
    headers = {"Host": urlsplit(os.environ["LITMATE_PUBLIC_ORIGIN"]).netloc}
    if os.environ.get("LITMATE_ACCESS_GATE") == "basic":
        token = base64.b64encode(f'demo:{os.environ["LITMATE_BASIC_PASSWORD"]}'.encode()).decode()
        headers["Authorization"] = f"Basic {token}"
    connection = http.client.HTTPConnection("127.0.0.1", 8010, timeout=3)
    try:
        connection.request("GET", "/_health/live/", headers=headers)
        return 0 if connection.getresponse().status == 200 else 1
    finally:
        connection.close()


if __name__ == "__main__":
    raise SystemExit(main())
