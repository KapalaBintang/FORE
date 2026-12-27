import httpx


def build_client() -> httpx.Client:
    return httpx.Client(proxies={"http://": "http://proxy.internal:8080"})
