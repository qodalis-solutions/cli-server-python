"""The server's own pages (404, 403, 500, 503) for a browser, and the generic JSON answer of an unexpected error under /api.

The core owns the final answer for a request no route took (server.errorPages service, plugin service name as in Node): an unmatched
GET/HEAD that accepts text/html outside /api and /ws answers an HTML page (no script, ever) instead of the framework's JSON; a
plugin that owns an address (a site at the root) answers first, Maintenance (503) next.  Port of src/error-pages/error-pages.ts and the final
handler of create-qd-server.ts.

Differences from Node: the final answer is a Starlette exception handler for 404 (so a route that raises HTTPException(404) outside /api for a
browser also gets the page), and an unexpected error is the Exception handler of ServerErrorMiddleware (uvicorn logs the detail once, the
exception is re-raised after the answer is sent)."""

from __future__ import annotations

import html as _html
import inspect
import re
from typing import Any, Awaitable, Callable, Optional, Union

from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response

#: The kinds of page the server answers itself.
ERROR_PAGE_STATUSES = (404, 403, 500, 503)
#: The most bytes a customized page may have.
ERROR_PAGE_MAX_BYTES = 256 * 1024
#: The Content-Security-Policy of every page: no script, ever.
ERROR_PAGE_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; base-uri 'none'; form-action 'none'"
#: Seconds a client is asked to wait on a 503.
MAINTENANCE_RETRY_AFTER = 120
#: The languages of the Qodalis Console, in the order the Console lists them.
ERROR_PAGE_LANGUAGES = ("en", "de", "es", "fr", "it", "ja", "ko", "pt", "ro", "ru", "zh")
#: The service name the pages are published under.
ERROR_PAGES_SERVICE = "server.errorPages"
#: The settings (section errorPages of the console provider) that hold a page, by status.
ERROR_PAGE_SETTINGS = {404: "notFound", 403: "noAccess", 500: "serverError", 503: "maintenancePage"}

WORDS: dict[str, dict[Any, Any]] = {
    "en": {
        404: ("Page not found", "Nothing is served at this address."),
        403: ("No access", "You do not have access to this page."),
        500: ("Something went wrong", "The server could not complete the request. Try again later."),
        503: ("Maintenance", "The server is being worked on and will be back soon."),
        "home": "Go to the start page",
    },
    "de": {
        404: ("Seite nicht gefunden", "Unter dieser Adresse wird nichts angeboten."),
        403: ("Kein Zugriff", "Sie haben keinen Zugriff auf diese Seite."),
        500: ("Etwas ist schiefgelaufen", "Der Server konnte die Anfrage nicht abschließen. Versuchen Sie es später erneut."),
        503: ("Wartung", "Der Server wird gewartet und ist bald wieder erreichbar."),
        "home": "Zur Startseite",
    },
    "es": {
        404: ("Página no encontrada", "No hay nada en esta dirección."),
        403: ("Sin acceso", "No tienes acceso a esta página."),
        500: ("Algo salió mal", "El servidor no pudo completar la solicitud. Inténtalo de nuevo más tarde."),
        503: ("Mantenimiento", "El servidor está en mantenimiento y volverá pronto."),
        "home": "Ir a la página de inicio",
    },
    "fr": {
        404: ("Page introuvable", "Rien n'est servi à cette adresse."),
        403: ("Accès refusé", "Vous n'avez pas accès à cette page."),
        500: ("Une erreur s'est produite", "Le serveur n'a pas pu terminer la requête. Réessayez plus tard."),
        503: ("Maintenance", "Le serveur est en maintenance et sera bientôt de retour."),
        "home": "Aller à la page d'accueil",
    },
    "it": {
        404: ("Pagina non trovata", "Non c’è nulla a questo indirizzo."),
        403: ("Nessun accesso", "Non hai accesso a questa pagina."),
        500: ("Qualcosa è andato storto", "Il server non ha potuto completare la richiesta. Riprova più tardi."),
        503: ("Manutenzione", "Il server è in manutenzione e tornerà presto."),
        "home": "Vai alla pagina iniziale",
    },
    "ja": {
        404: ("ページが見つかりません", "このアドレスには何もありません。"),
        403: ("アクセスできません", "このページへのアクセス権がありません。"),
        500: ("問題が発生しました", "サーバーはリクエストを完了できませんでした。後でもう一度お試しください。"),
        503: ("メンテナンス中", "サーバーはメンテナンス中です。まもなく復旧します。"),
        "home": "トップページへ",
    },
    "ko": {
        404: ("페이지를 찾을 수 없습니다", "이 주소에는 제공되는 내용이 없습니다."),
        403: ("접근 권한 없음", "이 페이지에 접근할 권한이 없습니다."),
        500: ("문제가 발생했습니다", "서버가 요청을 완료하지 못했습니다. 나중에 다시 시도하세요."),
        503: ("점검 중", "서버를 점검 중입니다. 곧 다시 이용할 수 있습니다."),
        "home": "시작 페이지로 이동",
    },
    "pt": {
        404: ("Página não encontrada", "Não há nada neste endereço."),
        403: ("Sem acesso", "Você não tem acesso a esta página."),
        500: ("Algo deu errado", "O servidor não conseguiu concluir a solicitação. Tente novamente mais tarde."),
        503: ("Manutenção", "O servidor está em manutenção e voltará em breve."),
        "home": "Ir para a página inicial",
    },
    "ro": {
        404: ("Pagina nu a fost găsită", "Nu există nimic la această adresă."),
        403: ("Fără acces", "Nu ai acces la această pagină."),
        500: ("Ceva nu a mers bine", "Serverul nu a putut finaliza cererea. Încearcă din nou mai târziu."),
        503: ("Mentenanță", "Serverul este în mentenanță și va reveni în curând."),
        "home": "Mergi la pagina de start",
    },
    "ru": {
        404: ("Страница не найдена", "По этому адресу ничего нет."),
        403: ("Нет доступа", "У вас нет доступа к этой странице."),
        500: ("Что-то пошло не так", "Серверу не удалось выполнить запрос. Повторите попытку позже."),
        503: ("Техническое обслуживание", "Сервер на обслуживании и скоро снова заработает."),
        "home": "На главную страницу",
    },
    "zh": {
        404: ("找不到页面", "此地址没有任何内容。"),
        403: ("无权访问", "您无权访问此页面。"),
        500: ("出了点问题", "服务器无法完成请求，请稍后再试。"),
        503: ("维护中", "服务器正在维护，很快恢复。"),
        "home": "前往起始页",
    },
}


def pick_language(header: Optional[str]) -> str:
    """The language of an ``Accept-Language`` value among the Console's languages (by quality, then order; the base of a region tag counts); English otherwise."""
    wanted: list[tuple[str, float, int]] = []
    for index, part in enumerate((header or "").split(",")):
        tag, *params = part.strip().split(";")
        q = 1.0
        for p in params:
            m = re.match(r"^\s*q\s*=\s*([\d.]+)\s*$", p, re.I)
            if m:
                try:
                    q = float(m.group(1))
                except ValueError:
                    q = 0.0
                break
        tag = tag.strip().lower()
        if tag and tag != "*" and q > 0:
            wanted.append((tag, q, index))
    wanted.sort(key=lambda w: (-w[1], w[2]))
    for tag, _q, _i in wanted:
        base = tag.split("-")[0]
        if base in ERROR_PAGE_LANGUAGES:
            return base
    return "en"


def escape_html(text: str) -> str:
    """HTML text and attribute escaping (the same five characters and the backtick as Node)."""
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;").replace("'", "&#39;").replace("`", "&#96;"))


_TOKEN = re.compile(r"\{\{(path|status|serverName|homeUrl)\}\}")


def fill_error_page(page: str, *, path: str, status: int, server_name: str, home_url: str) -> str:
    """Fills the tokens ``{{path}}``, ``{{status}}``, ``{{serverName}}`` and ``{{homeUrl}}`` (escaped) in one pass, so a value is never read as a token."""
    values = {"path": path, "status": str(status), "serverName": server_name, "homeUrl": home_url}
    return _TOKEN.sub(lambda m: escape_html(values[m.group(1)]), page)


def default_error_page(status: int, language: str = "en") -> str:
    """The built-in page of a kind, in a language, with the tokens still in it (so a host can start from it)."""
    w = WORDS.get(language) or WORDS["en"]
    title, text = w[status]
    path_row = "<code>{{path}}</code>\n" if status == 404 else ""
    return f"""<!doctype html>
<html lang="{language}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>{{{{status}}}} {escape_html(title)} · {{{{serverName}}}}</title>
<style>
:root{{color-scheme:light dark;--bg:#f6f7f9;--fg:#1c2128;--muted:#5b6573;--card:#fff;--line:#dfe3e8;--accent:#2563eb}}
@media (prefers-color-scheme:dark){{:root{{--bg:#0f1317;--fg:#e6e9ee;--muted:#9aa4b2;--card:#171c22;--line:#2a323b;--accent:#6ea0ff}}}}
*{{box-sizing:border-box}}
body{{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--bg);color:var(--fg);font:16px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;padding:24px}}
main{{width:100%;max-width:520px;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:32px}}
.server{{margin:0 0 20px;color:var(--muted);font-size:14px;letter-spacing:.04em;text-transform:uppercase}}
.status{{margin:0;color:var(--accent);font-size:44px;font-weight:700;line-height:1}}
h1{{margin:8px 0 12px;font-size:24px}}
p{{margin:0 0 12px;color:var(--muted)}}
code{{display:block;margin:0 0 20px;padding:8px 10px;background:var(--bg);border:1px solid var(--line);border-radius:6px;color:var(--fg);font:14px ui-monospace,Menlo,Consolas,monospace;overflow-wrap:anywhere}}
a{{color:var(--accent)}}
</style>
</head>
<body>
<main>
<p class="server">{{{{serverName}}}}</p>
<p class="status">{{{{status}}}}</p>
<h1>{escape_html(title)}</h1>
<p>{escape_html(text)}</p>
{path_row}<a href="{{{{homeUrl}}}}">{escape_html(w["home"])}</a>
</main>
</body>
</html>
"""


_TAG = re.compile(r"<\s*/?\s*(script|iframe|object|embed|base)\b", re.I)
_ELEMENT = re.compile(r"""<[a-zA-Z](?:"[^"]*"|'[^']*'|[^>"'])*>""")
_HANDLER = re.compile(r"""[\s"'/]on[a-z]+\s*=""", re.I)


def error_page_refusal(page: Any) -> Optional[str]:
    """The reason a customized page is refused on save, or ``None`` when it is fine.  The server's CSP blocks all of it anyway; the check tells the author early."""
    if not isinstance(page, str):
        return "must be text"
    if len(page.encode("utf-8")) > ERROR_PAGE_MAX_BYTES:
        return "must be at most 256 KB"
    tag = _TAG.search(page)
    if tag:
        return f"must not contain <{tag.group(1).lower()}>"
    if re.search(r"http-equiv", page, re.I):
        return "must not use http-equiv"
    for m in _ELEMENT.finditer(page):
        if _HANDLER.search(m.group(0)[1:]):
            return "must not contain event handler attributes (on...)"
    return None


_HTML_ACCEPT = re.compile(r"(^|[\s,;])(text/html|application/xhtml\+xml)\s*(;|,|$)", re.I)
_HTML_REFUSED = re.compile(r"(^|,)\s*text/html\s*;\s*q\s*=\s*0(\.0*)?\s*(,|$)", re.I)


def wants_html_page(method: str, accept: str) -> bool:
    """Whether the request is one a person's browser makes: ``GET``/``HEAD`` that accepts ``text/html`` (``*/*`` or no header does not count)."""
    if method not in ("GET", "HEAD"):
        return False
    return bool(_HTML_ACCEPT.search(accept or "")) and not _HTML_REFUSED.search(accept or "")


_API_OR_SOCKET = re.compile(r"^/(api|ws)(/|$)", re.I)
_RESERVED = re.compile(r"^/(api|ws|qd)(/|$)", re.I)


def is_api_path(path: str) -> bool:
    """Under ``/api`` and ``/ws`` the requests keep their own (JSON) answers."""
    return bool(_API_OR_SOCKET.match(path))


def is_reserved_path(path: str) -> bool:
    """``/api``, ``/ws`` and ``/qd``: no site, no maintenance."""
    return bool(_RESERVED.match(path))


def request_wants_html(request: Request) -> bool:
    return wants_html_page(request.method, request.headers.get("accept", ""))


NotFoundOwner = Callable[[Request], Awaitable[Optional[Response]]]


class ServerErrorPagesService:
    """The plugin service ``server.errorPages``: the admin plugin plugs its settings in, a plugin that owns an address asks first."""

    def __init__(self, app_name: Callable[[], Optional[str]]) -> None:
        self._app_name = app_name
        #: A customized page for a kind (the setting, else the builder's), or ``None`` for the built-in one.
        self.custom: Optional[Callable[[int], Optional[str]]] = None
        #: Whether maintenance is on.
        self.maintenance: Optional[Callable[[], bool]] = None
        #: The name shown on the pages.
        self.server_name: Optional[Callable[[], Optional[str]]] = None
        #: The start address a page links to (default ``/``); may be a coroutine function.
        self.home_url: Optional[Callable[[Request], Union[str, Awaitable[str]]]] = None
        #: Plugins that own an address answer an unmatched request before the server's page: the response, or ``None``.  Run after every route, in the order added.
        self.not_found: list[NotFoundOwner] = []

    def refusal(self, page: Any) -> Optional[str]:
        """The reason a customized page is refused on save (see :func:`error_page_refusal`), for plugins that cannot import the core."""
        return error_page_refusal(page)

    def default_page(self, status: int, language: Optional[str] = None) -> str:
        """The built-in page of a kind in a language, tokens still in it."""
        return default_error_page(status, pick_language(language))

    def is_maintenance(self) -> bool:
        try:
            return bool(self.maintenance and self.maintenance() is True)
        except Exception:  # noqa: BLE001 - a setting that cannot be read leaves the server up
            return False

    async def render(self, request: Request, status: int) -> Response:
        """The page of a kind as a response (``HEAD``: the headers only)."""
        home = "/"
        try:
            if self.home_url is not None:
                value = self.home_url(request)
                home = (await value if inspect.isawaitable(value) else value) or "/"
        except Exception:  # noqa: BLE001
            home = "/"
        name = ""
        try:
            name = ((self.server_name() if self.server_name else None) or self._app_name() or "").strip()
        except Exception:  # noqa: BLE001
            name = ""
        name = name or "Qodalis Server"
        raw = request.scope.get("raw_path")
        raw_path = (raw.decode("latin-1") if raw else request.url.path).split("?", 1)[0] or "/"
        path = _safe_decode(raw_path[:500])
        page = None
        try:
            page = self.custom(status) if self.custom else None
        except Exception:  # noqa: BLE001
            page = None
        if not isinstance(page, str) or not page.strip():
            page = default_error_page(status, pick_language(request.headers.get("accept-language")))
        body = fill_error_page(page, path=path, status=status, server_name=name, home_url=home)
        headers = {
            "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": ERROR_PAGE_CSP, "Referrer-Policy": "no-referrer", "Vary": "Accept, Accept-Language",
        }
        if status == 503:
            headers["Retry-After"] = str(MAINTENANCE_RETRY_AFTER)
        return Response(content=b"" if request.method == "HEAD" else body.encode("utf-8"), status_code=status, headers=headers)


def _safe_decode(path: str) -> str:
    from urllib.parse import unquote

    try:
        return unquote(path, errors="strict")
    except UnicodeDecodeError:
        return path


def install_final_handlers(app: Any, pages: ServerErrorPagesService) -> None:
    """The final answers of the app: the page for an unmatched address (owners, then Maintenance, then 404), and the generic 500 (JSON under ``/api``)."""
    from fastapi.exception_handlers import http_exception_handler
    from starlette.exceptions import HTTPException as StarletteHTTPException

    async def on_http_exception(request: Request, exc: Exception) -> Response:
        assert isinstance(exc, StarletteHTTPException)
        # A route that raised 404 with its own detail keeps it (the answer of the route, not an unmatched address); the framework's "Not Found" is an unmatched address
        route_answer = exc.status_code == 404 and "endpoint" in request.scope and exc.detail != "Not Found"
        if exc.status_code == 404 and not route_answer and request.method in ("GET", "HEAD") and not is_api_path(request.url.path):
            if not is_reserved_path(request.url.path):
                if pages.is_maintenance():
                    return await pages.render(request, 503)
                for owner in list(pages.not_found):
                    try:
                        answer = await owner(request)
                    except Exception:  # noqa: BLE001 - an owner that fails does not own
                        continue
                    if answer is not None:
                        return answer
            if request_wants_html(request):
                return await pages.render(request, 404)
        if exc.status_code == 404 and is_api_path(request.url.path) and exc.detail == "Not Found":
            # An unknown path under /api or /ws is JSON for every method (a route that raised 404 with its own detail keeps it)
            return JSONResponse({"error": "Not found", "code": "not_found"}, status_code=404)
        if exc.status_code == 405 and is_api_path(request.url.path) and exc.detail == "Method Not Allowed":
            # Node has no 405: a method no route answers is the same JSON 404 as an unknown path
            return JSONResponse({"error": "Not found", "code": "not_found"}, status_code=404)
        return await http_exception_handler(request, exc)

    async def on_server_error(request: Request, exc: Exception) -> Response:
        # Never the message or the stack in the answer; the detail is logged by the server that re-raises it after this answer is sent
        if is_api_path(request.url.path):
            return JSONResponse({"error": "Internal server error", "code": "internal"}, status_code=500)
        if request_wants_html(request):
            return await pages.render(request, 500)
        return PlainTextResponse("Internal Server Error", status_code=500)

    app.add_exception_handler(StarletteHTTPException, on_http_exception)
    app.add_exception_handler(Exception, on_server_error)
