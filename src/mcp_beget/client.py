"""Beget REST API client with session reuse and structured errors."""

import json
import logging
import re

import requests

from .config import BegetConfig
from .errors import BegetAPIError, BegetAuthError

log = logging.getLogger(__name__)

_client: "BegetClient | None" = None


def init_client(config: BegetConfig) -> "BegetClient":
    global _client
    _client = BegetClient(config)
    return _client


def get_client() -> "BegetClient":
    if _client is None:
        raise RuntimeError("BegetClient not initialised — call init_client() first")
    return _client


class BegetClient:
    """Thin wrapper around Beget shared-hosting REST API.

    All endpoints follow ``POST /api/{section}/{method}`` with:
      - query string: ``output_format=json``
      - form body: ``login``, ``passwd``, and when ``params`` is given
        ``input_format=json`` + ``input_data=<json>``.

    Credentials go in the POST body (not query string) so they don't leak into
    access logs / proxy logs. Log lines here redact ``passwd``.
    """

    def __init__(self, config: BegetConfig) -> None:
        self._cfg = config
        self._http = requests.Session()

    def _post(self, endpoint: str, data: dict) -> requests.Response:
        """POST, проходящий anti-bot cookie-челлендж cp.beget.com.

        Перед API стоит страница, которая ставит cookie через
        ``document.cookie='name=value'`` и делает reload. Парсим имя/значение
        из JS, кладём в session и повторяем POST — живой JSON приходит со
        второй попытки.
        """
        for _ in range(3):
            resp = self._http.post(
                endpoint,
                params={"output_format": "json"},
                data=data,
                timeout=self._cfg.timeout,
            )
            cookie = _challenge_cookie(resp)
            if cookie is None:
                return resp
            name, value = cookie
            self._http.cookies.set(name, value)
            log.debug("anti-bot challenge: set cookie %r, retrying", name)
        raise BegetAPIError(
            "Beget anti-bot challenge did not clear after 3 attempts",
            code="CHALLENGE_LOOP",
        )

    def call(self, section: str, method: str, params: dict | None = None) -> dict:
        """Execute an API method and return the parsed answer.

        Raises:
            BegetAuthError: credentials rejected.
            BegetAPIError: any other API-level failure.
            requests.HTTPError: transport-level failure.
        """
        endpoint = f"{self._cfg.api_base}/{section}/{method}"

        data: dict = {
            "login": self._cfg.login,
            "passwd": self._cfg.password,
        }
        if params is not None:
            data["input_format"] = "json"
            data["input_data"] = json.dumps(params)

        log.debug("%s/%s params=%s", section, method, params)

        resp = self._post(endpoint, data)
        resp.raise_for_status()

        body: dict = resp.json()

        if body.get("status") == "success":
            answer = body.get("answer", {})
            # Beget отдаёт HTTP-200 и status:success на конверте, а собственную
            # ошибку метода кладёт внутрь answer (METHOD_FAILED, INVALID_DATA).
            # Без этой ветки error-объект уходит наверх как валидный ответ:
            # вызывающий код видит "успех", а except BegetAPIError не срабатывает.
            if isinstance(answer, dict) and answer.get("status") == "error":
                errs = answer.get("errors") or []
                first = errs[0] if errs and isinstance(errs[0], dict) else {}
                err_text = first.get("error_text") or "Method failed"
                err_code = first.get("error_code", "")
                if err_code == "AUTH_ERROR":
                    raise BegetAuthError(err_text, code=err_code, details=body)
                raise BegetAPIError(err_text, code=err_code, details=body)
            return answer

        err_msg = body.get("error_text", "")
        err_code = body.get("error_code", "")

        # nested errors (some endpoints wrap errors in answer.errors[])
        if not err_msg and "answer" in body:
            answer = body["answer"]
            if isinstance(answer, dict) and "errors" in answer:
                errs = answer["errors"]
                if errs:
                    err_msg = errs[0].get("error_text", "Unknown error")
                    err_code = errs[0].get("error_code", err_code)

        if err_code == "AUTH_ERROR":
            raise BegetAuthError(err_msg or "Bad credentials", code=err_code)

        raise BegetAPIError(
            err_msg or "Unknown error",
            code=err_code,
            details=body,
        )


_CHALLENGE_RE = re.compile(r"document\.cookie\s*=\s*'([^']+)'")


def _challenge_cookie(resp: requests.Response) -> "tuple[str, str] | None":
    """Вернуть (name, value), если ответ — JS cookie-челлендж, иначе None."""
    if "json" in resp.headers.get("Content-Type", ""):
        return None
    m = _CHALLENGE_RE.search(resp.text)
    if not m:
        return None
    name, _, value = m.group(1).partition("=")
    if not name or not _:
        return None
    return name, value
