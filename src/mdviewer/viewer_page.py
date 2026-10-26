"""Eine Seite (Tab): WebView + Dokument + Nachrichtenkanal zum Viewer."""

from __future__ import annotations

import json
import logging
from typing import Any, Callable

from . import __version__, paths
from .compat import (
    Toolkit,
    WebViewAdapter,
    apply_webview_settings,
    connect_script_message,
    create_webview,
)
from .documents import Document
from .settings import Settings

log = logging.getLogger(__name__)

MESSAGE_CHANNEL = "app"


def js_literal(value: Any) -> str:
    """Serialisiert einen Wert als JavaScript-Literal (sicher fuer evaluate_javascript).

    ``u2028``/``u2029`` sind in aelteren JS-Engines Zeilentrenner und wuerden den
    Ausdruck zerreissen - deshalb escapen.
    """
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return text.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def build_payload(
    *,
    kind: str = "document",
    text: str = "",
    path: str | None = None,
    file_name: str | None = None,
    base_href: str | None = None,
    url: str | None = None,
    encoding: str | None = None,
    size: int | None = None,
    modified: float | None = None,
    notice: str | None = None,
    footer: str | None = None,
    settings: dict[str, Any] | None = None,
    render_options: dict[str, Any] | None = None,
    keep_scroll: bool = False,
) -> dict[str, Any]:
    """Baut die Nutzlast, die der Viewer im WebView erwartet (siehe viewer.js)."""
    payload: dict[str, Any] = {
        "kind": kind,
        "text": text,
        "appVersion": __version__,
        "keepScroll": bool(keep_scroll),
    }
    optional = {
        "path": path,
        "fileName": file_name,
        "baseHref": base_href,
        "url": url,
        "encoding": encoding,
        "size": size,
        "modified": modified,
        "notice": notice,
        "footer": footer,
        "settings": settings,
        "renderOptions": render_options,
    }
    for key, value in optional.items():
        if value is not None:
            payload[key] = value
    return payload


def document_payload(
    document: Document,
    *,
    settings: Settings,
    notice: str | None = None,
    footer: str | None = None,
    keep_scroll: bool = False,
) -> dict[str, Any]:
    """Nutzlast fuer eine Datei auf der Festplatte."""
    return build_payload(
        kind="document",
        text=document.text,
        path=str(document.path),
        file_name=document.name,
        base_href=document.base_href,
        url=document.url,
        encoding=document.encoding,
        size=document.size,
        modified=document.modified,
        notice=notice if notice is not None else document.notice(),
        footer=footer,
        settings=settings.viewer_settings(),
        render_options=settings.render_options(),
        keep_scroll=keep_scroll,
    )


def welcome_payload(*, settings: Settings, text: str, footer: str | None = None) -> dict[str, Any]:
    return build_payload(
        kind="welcome",
        text=text,
        footer=footer,
        settings=settings.viewer_settings(),
        render_options=settings.render_options(),
    )


class ViewerPage:
    """Haelt ein WebView, das genau ein Dokument darstellt."""

    def __init__(self, toolkit: Toolkit, settings: Settings, *, developer: bool = False) -> None:
        self.toolkit = toolkit
        self.settings = settings
        self.webview = create_webview(toolkit)
        apply_webview_settings(toolkit, self.webview, developer=developer)
        self.adapter = WebViewAdapter(toolkit, self.webview)

        self.index_url = paths.web_index().as_uri()
        self.page_loaded = False
        self.stats: dict[str, Any] = {}
        self.document: Document | None = None
        self.kind = "welcome"
        self._pending: dict[str, Any] | None = None

        #: Callbacks, die das Fenster setzt
        self.on_ready: Callable[[], None] | None = None
        self.on_rendered: Callable[[dict[str, Any]], None] | None = None
        self.on_open_external: Callable[[str], None] | None = None
        self.on_open_path: Callable[[str], None] | None = None
        self.on_copy_text: Callable[[str], None] | None = None
        self.on_error: Callable[[str], None] | None = None

        connect_script_message(toolkit, self.webview, MESSAGE_CHANNEL, self._handle_message)
        self.webview.connect("load-changed", self._on_load_changed)
        self.webview.connect("decide-policy", self._on_decide_policy)
        self.webview.connect("create", self._on_create)
        self.webview.connect("load-failed", self._on_load_failed)
        # Older WebKitGTK releases may not expose this signal.
        try:
            self.webview.connect("web-process-terminated", self._on_web_process_terminated)
        except (TypeError, ValueError):  # pragma: no cover - versionsabhaengig
            log.debug("WebKit-Signal web-process-terminated nicht verfuegbar")

    # ------------------------------------------------------------ Navigation

    @property
    def container(self) -> Any:
        """Das Widget, das in den Tab wandert."""
        return self.webview

    def load_page(self) -> None:
        self.webview.load_uri(self.index_url)

    def reload_page(self) -> None:
        if self._pending is not None:
            self._push(self._pending)
        else:
            self.webview.reload()

    # ------------------------------------------------------------- Nachrichten

    def _on_load_changed(self, webview: Any, event: Any) -> None:
        try:
            uri = webview.get_uri()
        except Exception:  # pragma: no cover - defensive
            uri = self.index_url
        log.debug("WebView-Ladeereignis: event=%r uri=%s", event, uri or self.index_url)

        finished = getattr(self.toolkit.WebKit.LoadEvent, "FINISHED", 3)
        if event != finished:
            return
        self.page_loaded = True
        if self._pending is not None:
            payload = self._pending
            source = payload.get("path") or payload.get("fileName") or payload.get("kind", "unbekannt")
            text = payload.get("text")
            log.debug(
                "WebView-Seite geladen; sende %s an den Viewer (%d Zeichen)",
                source,
                len(text) if isinstance(text, str) else 0,
            )
            self._push(payload)
        else:
            log.debug("WebView-Seite geladen, aber es liegt keine Render-Nutzlast vor")
        if self.on_ready:
            self.on_ready()

    def _on_load_failed(self, _webview: Any, event: Any, uri: str, error: Any) -> bool:
        log.error("WebView konnte Seite nicht laden (event=%r uri=%s): %s", event, uri, error)
        return False

    def _on_web_process_terminated(self, _webview: Any, reason: Any) -> None:
        log.error("WebKit-Webprozess wurde beendet (Grund: %s)", reason)

    def _on_decide_policy(self, _webview: Any, decision: Any, decision_type: Any) -> bool:
        """Nur die eigene Seite darf navigieren - alles andere wird blockiert."""
        types = self.toolkit.WebKit.PolicyDecisionType
        try:
            if decision_type == types.RESPONSE or decision_type == types.NEW_WINDOW_ACTION:
                decision.ignore()
                return True
            if decision_type == types.NAVIGATION_ACTION:
                uri = decision.get_navigation_action().get_request().get_uri() or ""
                if uri == self.index_url or uri.startswith(self.index_url + "#") or uri == "about:blank":
                    decision.use()
                else:
                    log.debug("Navigation blockiert: %s", uri)
                    decision.ignore()
                return True
        except Exception:  # pragma: no cover - defensiv
            log.exception("Fehler in decide-policy")
        return False

    def _on_create(self, _webview: Any, navigation_action: Any) -> Any:
        """Fenster, die das Dokument selbst oeffnen moechte, unterbinden."""
        log.debug("Popup blockiert")
        return None

    def _handle_message(self, _value: Any, raw: str | None) -> None:
        if not raw:
            return
        try:
            message = json.loads(raw)
        except (TypeError, ValueError):
            log.debug("Unlesbare Nachricht aus dem Viewer: %r", raw)
            return
        if not isinstance(message, dict):
            return
        kind = message.get("type")
        if kind == "ready":
            log.debug("Viewer-JavaScript meldet sich bereit: %s", message)
            if self.on_ready:
                self.on_ready()
        elif kind == "rendered":
            stats = message.get("stats")
            self.stats = stats if isinstance(stats, dict) else {}
            payload_text = self._pending.get("text", "") if self._pending else ""
            payload_chars = len(payload_text) if isinstance(payload_text, str) else 0
            if message.get("empty") and payload_chars:
                source = (self._pending or {}).get("path") or (self._pending or {}).get("fileName") or "unbekannt"
                log.warning(
                    "Viewer meldet ein leeres Dokument, obwohl %d Zeichen gesendet wurden (%s)",
                    payload_chars,
                    source,
                )
            else:
                log.debug(
                    "Viewer hat Dokument gerendert: leer=%s, Wörter=%s, Überschriften=%s",
                    message.get("empty"),
                    self.stats.get("words"),
                    self.stats.get("headings"),
                )
            if self.on_rendered:
                self.on_rendered(message)
        elif kind == "open-external" and message.get("url"):
            url = str(message["url"])
            # Nur sichere, explizit erlaubte Schemas nach aussen weiterreichen.
            if url.lower().startswith(("http://", "https://", "mailto:", "tel:")):
                if self.on_open_external:
                    self.on_open_external(url)
        elif kind == "open-path" and message.get("url"):
            url = str(message["url"])
            # Nur lokale Datei-URLs duerfen als Dokument geoeffnet werden.
            if url.lower().startswith("file:"):
                if self.on_open_path:
                    self.on_open_path(url)
        elif kind == "copy-text" and message.get("text") is not None:
            if self.on_copy_text:
                self.on_copy_text(str(message["text"]))
        elif kind == "warning":
            log.warning("Viewer-Hinweis: %s", message.get("message"))
        elif kind == "error":
            text = str(message.get("message") or "Unbekannter Fehler")
            log.warning("Viewer meldet Fehler: %s", text)
            if self.on_error:
                self.on_error(text)
        elif kind == "action":
            self._handle_action(str(message.get("name", "")))

    def _handle_action(self, name: str) -> None:
        """Aktionen, die die Seite selbst ausloest (z. B. Startseite)."""
        log.debug("Aktion aus der Seite: %s", name)

    # ---------------------------------------------------------------- Inhalt

    def _push(self, payload: dict[str, Any]) -> None:
        # Nicht stillschweigend abbrechen, wenn das lokale Bundle nicht startet.
        # Der Rueckfallhinweis nutzt textContent und wird nie als HTML interpretiert.
        script = f"""(() => {{
  const payload = {js_literal(payload)};
  const showFailure = (message) => {{
    const target = document.getElementById('doc');
    if (!target) return;
    const paragraph = document.createElement('p');
    paragraph.textContent = message;
    while (target.firstChild) target.removeChild(target.firstChild);
    target.appendChild(paragraph);
  }};
  if (!window.MDViewer || typeof window.MDViewer.load !== 'function') {{
    const message = 'MD Viewer: Das JavaScript-Bundle wurde nicht initialisiert.';
    showFailure(message);
    return JSON.stringify({{ ok: false, stage: 'bundle', error: message }});
  }}
  try {{
    const rawResult = window.MDViewer.load(payload);
    let renderResult = null;
    try {{
      renderResult = typeof rawResult === 'string' ? JSON.parse(rawResult) : rawResult;
    }} catch (_parseError) {{
      renderResult = {{ rawResult: String(rawResult) }};
    }}
    return JSON.stringify({{
      ok: true,
      ready: Boolean(window.MDViewer.ready),
      version: window.MDViewer.version || null,
      bridgeAvailable: Boolean(window.MDViewer.bridgeAvailable),
      render: renderResult,
    }});
  }} catch (error) {{
    const detail = error && error.message ? String(error.message) : String(error);
    const message = 'MD Viewer: Dokument konnte nicht gerendert werden: ' + detail;
    showFailure(message);
    return JSON.stringify({{ ok: false, stage: 'render', error: detail }});
  }}
}})()"""
        self._last_script = script
        self.adapter.evaluate(script, lambda text, error: self._log_result(text, error, payload))

    @staticmethod
    def _log_result(text: str | None, error: Exception | None, payload: dict[str, Any] | None = None) -> None:
        source = "unbekannt"
        char_count = 0
        if payload is not None:
            source = str(payload.get("path") or payload.get("fileName") or payload.get("kind") or source)
            value = payload.get("text")
            char_count = len(value) if isinstance(value, str) else 0

        if error is not None:
            log.warning("Viewer-JavaScript fehlgeschlagen (%s, %d Zeichen): %s", source, char_count, error)
            return
        if text is None:
            log.warning("Viewer-JavaScript lieferte kein Ergebnis (%s)", source)
            return
        try:
            result = json.loads(text)
        except (TypeError, ValueError):
            log.debug("Viewer-JavaScript-Ergebnis (%s): %s", source, text)
            return
        if not isinstance(result, dict):
            log.debug("Viewer-JavaScript-Ergebnis (%s): %r", source, result)
            return
        if not result.get("ok"):
            log.warning(
                "Viewer konnte Dokument nicht rendern (%s, Stufe %s): %s",
                source,
                result.get("stage", "unbekannt"),
                result.get("error", "unbekannter Fehler"),
            )
            return
        if not result.get("ready"):
            log.warning("Viewer-Bundle ist nicht bereit (%s, Version %s)", source, result.get("version"))
        if not result.get("bridgeAvailable"):
            log.warning("Viewer-Nachrichtenkanal fehlt (%s); Render-Rueckmeldungen sind nicht verfuegbar", source)
        render = result.get("render")
        if isinstance(render, dict) and render.get("empty") and char_count:
            log.warning("Viewer meldet leeren Inhalt trotz %d gesendeter Zeichen (%s)", char_count, source)
        else:
            log.debug(
                "Viewer-Auswertung abgeschlossen (%s): Version %s, %d Zeichen, Ergebnis %r",
                source,
                result.get("version"),
                char_count,
                render,
            )

    def show_payload(self, payload: dict[str, Any]) -> None:
        """Zeigt eine Nutzlast; wartet, bis die Seite geladen ist."""
        self._pending = payload
        self.kind = payload.get("kind", "document")
        if self.page_loaded:
            self._push(payload)

    def show_document(self, document: Document, *, notice: str | None = None, keep_scroll: bool = False) -> None:
        self.document = document
        self.show_payload(
            document_payload(document, settings=self.settings, notice=notice, footer=None, keep_scroll=keep_scroll)
        )

    def show_welcome(self, text: str, footer: str | None = None) -> None:
        self.document = None
        self.show_payload(welcome_payload(settings=self.settings, text=text, footer=footer))

    def show_error(self, markdown_text: str) -> None:
        self.document = None
        self.show_payload(welcome_payload(settings=self.settings, text=markdown_text, footer=None))

    def set_theme(self, theme: str) -> None:
        """Designwechsel ohne Neu-Rendern."""
        self._eval(f"window.MDViewer && window.MDViewer.setTheme({js_literal(theme)})")

    def update_settings(self) -> None:
        """Nutzlast mit den aktuellen Einstellungen erneut an den Viewer schicken.

        Da sich Rendereinstellungen (Zeilenumbrueche, Highlighting, ...) nur beim
        Rendern auswirken, wird das Dokument dabei neu aufgebaut - die
        Scrollposition bleibt erhalten (``keepScroll``).
        """
        if self._pending is None:
            return
        updated = dict(self._pending)
        updated["settings"] = self.settings.viewer_settings()
        updated["renderOptions"] = self.settings.render_options()
        updated["keepScroll"] = True
        self._pending = updated
        if self.page_loaded:
            self._push(updated)

    def open_find(self) -> None:
        self._eval("window.MDViewer && window.MDViewer.openFind()")

    def close_find(self) -> None:
        self._eval("window.MDViewer && window.MDViewer.closeFind()")

    def find_again(self) -> None:
        self._eval("window.MDViewer && window.MDViewer.findNext()")

    def find_previous(self) -> None:
        self._eval("window.MDViewer && window.MDViewer.findPrev()")

    def set_zoom(self, percent: int) -> None:
        """Schriftgroesse aendern, ohne das Dokument neu zu rendern."""
        try:
            value = max(50, min(250, int(percent)))
        except (TypeError, ValueError):
            return
        self._eval(f"window.MDViewer && window.MDViewer.setZoom({value})")

    def scroll_top(self) -> None:
        self._eval("window.MDViewer && window.MDViewer.scrollTop()")

    def toast(self, message: str) -> None:
        self._eval(f"window.MDViewer && window.MDViewer.toast({js_literal(message)})")

    def _eval(self, script: str) -> None:
        if not self.page_loaded:
            return
        self.adapter.evaluate(script)

    # ------------------------------------------------------------------ Export

    def request_body_html(self, callback: Callable[[str | None], None]) -> None:
        """Holt das gerenderte HTML aus der Seite (fuer den HTML-Export)."""

        def done(text: str | None, error: Exception | None) -> None:
            if error is not None:
                log.warning("HTML konnte nicht gelesen werden: %s", error)
                callback(None)
                return
            callback(text or "")

        if not self.page_loaded:
            callback(None)
            return
        self.adapter.evaluate("window.MDViewer && window.MDViewer.bodyHtml()", done)

    def print_page(self) -> bool:
        from .compat import print_webview

        return print_webview(self.toolkit, self.webview)

    def grab_focus(self) -> None:
        try:
            self.webview.grab_focus()
        except Exception:  # pragma: no cover
            pass
