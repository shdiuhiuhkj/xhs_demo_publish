"""A bounded JSON transport with no automatic retries or redirects."""

import json
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request_json(url, body=None, token="", timeout=60):
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = Request(url, data=data, headers=headers)
    try:
        with build_opener(NoRedirect).open(request, timeout=timeout) as response:
            raw = response.read(2_000_001)
            if len(raw) > 2_000_000:
                raise RuntimeError("接口响应超过Demo大小限制")
            return json.loads(raw)
    except HTTPError as error:
        code = error.code
        error.close()
        raise RuntimeError(f"接口返回 HTTP {code}") from None
    except (URLError, TimeoutError, OSError):
        raise RuntimeError("接口连接失败或超时") from None
