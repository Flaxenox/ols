"""LSP server entry point and lifecycle handlers for GNU Octave."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from typing import Any

from lsprotocol import types
from pygls.exceptions import JsonRpcInvalidParams
from pygls.lsp.server import LanguageServer
from pygls.uris import to_fs_path

from octave_lsp import __version__
from octave_lsp.actions import provide_code_actions
from octave_lsp.completion import (
    provide_completions,
    provide_signature_help,
    resolve_completion_item,
)
from octave_lsp.config import ServerConfig
from octave_lsp.diagnostics import compute_diagnostics
from octave_lsp.folding import provide_folding_ranges
from octave_lsp.formatting import format_document, format_range
from octave_lsp.hover import provide_hover
from octave_lsp.introspection import OctaveIntrospector
from octave_lsp.navigation import (
    provide_definition,
    provide_document_highlights,
    provide_prepare_rename,
    provide_references,
    provide_rename,
)
from octave_lsp.octave import (
    OctaveClient,
    OctaveError,
    OctaveNotFoundError,
    OctaveUnsupportedVersionError,
)
from octave_lsp.runner import OctaveRunner, RuntimeResult
from octave_lsp.semantic_tokens import SEMANTIC_TOKENS_LEGEND, provide_semantic_tokens
from octave_lsp.symbols import provide_document_symbols, provide_workspace_symbols
from octave_lsp.workspace import WorkspaceIndex

logger = logging.getLogger("octave_lsp")


def configure_logging(level_name: str = "INFO") -> None:
    """Configure root logging strictly on stderr so stdout stays pure JSON-RPC."""
    level = getattr(logging, level_name.upper(), logging.INFO)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    )
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)


class OctaveLanguageServer(LanguageServer):
    """Language Server Protocol implementation backed by GNU Octave CLI."""

    def __init__(self, config: ServerConfig | None = None) -> None:
        super().__init__("octave-lsp", __version__)
        self.config = config or ServerConfig.from_env()
        self.octave = OctaveClient(
            octave_path=self.config.octave_path,
            request_timeout=self.config.request_timeout,
            startup_timeout=self.config.startup_timeout,
            min_octave_major=self.config.min_octave_major,
        )
        self.introspector = OctaveIntrospector(self.octave)
        self.workspace_index = WorkspaceIndex()
        self.runner = OctaveRunner(
            octave_path=self.config.octave_path,
            default_timeout=max(self.config.request_timeout, 30.0),
        )
        self._startup_warning: str | None = None
        self._startup_info_msg: str | None = None
        self._warmup_task: asyncio.Task[None] | None = None
        self._diag_tasks: dict[str, asyncio.Task[None]] = {}

    def schedule_diagnostics(self, uri: str, delay_seconds: float = 0.0) -> None:
        """Schedule debounced diagnostics publication for `uri`."""
        existing = self._diag_tasks.pop(uri, None)
        if existing is not None and not existing.done():
            existing.cancel()

        async def _run() -> None:
            try:
                if delay_seconds > 0:
                    await asyncio.sleep(delay_seconds)
                entry = self.workspace_index.get(uri)
                if entry is None:
                    return
                text = _get_document_text(self, uri)
                diags = await compute_diagnostics(
                    uri=uri,
                    text=text,
                    workspace=self.workspace_index,
                    octave=self.octave,
                    introspector=self.introspector,
                    config=self.config,
                )
                # Ensure document wasn't edited to a newer version while running
                latest = self.workspace_index.get(uri)
                if latest is not None and latest.version != entry.version:
                    return
                self.text_document_publish_diagnostics(
                    types.PublishDiagnosticsParams(
                        uri=uri,
                        version=entry.version,
                        diagnostics=diags,
                    )
                )
            except asyncio.CancelledError:
                return
            except Exception:
                logger.exception("Failed computing diagnostics for %s", uri)

        self._diag_tasks[uri] = asyncio.create_task(_run())

    def cancel_diagnostics(self, uri: str) -> None:
        """Cancel pending diagnostics and clear published markers for `uri`."""
        existing = self._diag_tasks.pop(uri, None)
        if existing is not None and not existing.done():
            existing.cancel()
        self.text_document_publish_diagnostics(
            types.PublishDiagnosticsParams(uri=uri, diagnostics=[])
        )

    async def probe_and_prepare_octave(self) -> None:
        """Verify Octave availability without blocking protocol initialization."""
        self._startup_warning = None
        self._startup_info_msg = None
        try:
            info = await self.octave.start()
            self._startup_info_msg = (
                f"GNU Octave Language Server v{__version__} connected to "
                f"GNU Octave {info.version} ({info.executable})."
            )
            logger.info("%s", self._startup_info_msg)
        except OctaveNotFoundError as exc:
            self._startup_warning = (
                f"{exc} Install GNU Octave or configure octave.octavePath."
            )
            logger.warning("%s", self._startup_warning)
        except OctaveUnsupportedVersionError as exc:
            self._startup_warning = str(exc)
            logger.warning("%s", self._startup_warning)
        except OctaveError as exc:
            self._startup_warning = f"GNU Octave initialization failed: {exc}"
            logger.error("%s", self._startup_warning)


def _get_document_text(server: OctaveLanguageServer, uri: str) -> str:
    try:
        doc = server.workspace.get_text_document(uri)
        return doc.source
    except Exception:
        entry = server.workspace_index.get(uri)
        return entry.text if entry is not None else ""


def create_server(config: ServerConfig | None = None) -> OctaveLanguageServer:
    """Construct and wire all LSP handlers on an OctaveLanguageServer instance."""
    server = OctaveLanguageServer(config=config)

    @server.feature(types.INITIALIZE)
    async def on_initialize(params: types.InitializeParams) -> None:
        if isinstance(params.initialization_options, dict):
            server.config.update_from_mapping(params.initialization_options)
            configure_logging(server.config.log_level)
            server.octave.configure(
                octave_path=server.config.octave_path,
                request_timeout=server.config.request_timeout,
                startup_timeout=server.config.startup_timeout,
                min_octave_major=server.config.min_octave_major,
            )

        root_uris: list[str] = []
        if params.workspace_folders:
            root_uris.extend(f.uri for f in params.workspace_folders if f.uri)
        elif params.root_uri:
            root_uris.append(params.root_uri)
        server.workspace_index.set_roots(root_uris)

        logger.info(
            "Initializing octave-lsp v%s (client=%s, roots=%d)",
            __version__,
            params.client_info.name if params.client_info else "unknown",
            len(root_uris),
        )
        await server.probe_and_prepare_octave()

    @server.feature(types.INITIALIZED)
    async def on_initialized(_params: types.InitializedParams) -> None:
        if server._startup_info_msg:
            server.window_log_message(
                types.LogMessageParams(
                    type=types.MessageType.Info,
                    message=server._startup_info_msg,
                )
            )
        if server._startup_warning:
            server.window_log_message(
                types.LogMessageParams(
                    type=types.MessageType.Warning,
                    message=server._startup_warning,
                )
            )
            server.window_show_message(
                types.ShowMessageParams(
                    type=types.MessageType.Warning,
                    message=server._startup_warning,
                )
            )

        async def _background_warm() -> None:
            await asyncio.to_thread(server.workspace_index.index_workspace)
            if server.octave.is_running:
                await server.introspector.ensure_warmed()

        server._warmup_task = asyncio.create_task(_background_warm())

    @server.feature(types.SHUTDOWN)
    async def on_shutdown(_params: Any) -> None:
        logger.info("Shutting down octave-lsp and Octave worker")
        if server._warmup_task is not None and not server._warmup_task.done():
            server._warmup_task.cancel()
        for task in list(server._diag_tasks.values()):
            if not task.done():
                task.cancel()
        server._diag_tasks.clear()
        await server.runner.stop()
        await server.octave.stop()

    @server.feature(types.TEXT_DOCUMENT_DID_OPEN)
    def on_did_open(params: types.DidOpenTextDocumentParams) -> None:
        doc = params.text_document
        server.workspace_index.open_document(doc.uri, doc.text, version=doc.version)
        server.schedule_diagnostics(doc.uri, delay_seconds=0.0)
        logger.debug("Opened document: %s", doc.uri)

    @server.feature(types.TEXT_DOCUMENT_DID_CHANGE)
    def on_did_change(params: types.DidChangeTextDocumentParams) -> None:
        uri = params.text_document.uri
        text = _get_document_text(server, uri)
        server.workspace_index.update_document(
            uri, text, version=params.text_document.version
        )
        server.schedule_diagnostics(
            uri, delay_seconds=server.config.diagnostics_debounce_ms / 1000.0
        )
        logger.debug("Changed document: %s (version=%s)", uri, params.text_document.version)

    @server.feature(types.TEXT_DOCUMENT_DID_SAVE)
    def on_did_save(params: types.DidSaveTextDocumentParams) -> None:
        uri = params.text_document.uri
        text = params.text if params.text is not None else _get_document_text(server, uri)
        server.workspace_index.update_document(uri, text)
        server.schedule_diagnostics(uri, delay_seconds=0.0)

    @server.feature(types.TEXT_DOCUMENT_DID_CLOSE)
    def on_did_close(params: types.DidCloseTextDocumentParams) -> None:
        uri = params.text_document.uri
        server.cancel_diagnostics(uri)
        server.workspace_index.close_document(uri)
        logger.debug("Closed document: %s", uri)

    @server.feature(types.WORKSPACE_DID_CHANGE_WATCHED_FILES)
    def on_did_change_watched_files(params: types.DidChangeWatchedFilesParams) -> None:
        for change in params.changes:
            if change.uri.endswith(".m"):
                server.workspace_index.refresh_file(change.uri)

    @server.feature(types.WORKSPACE_DID_CHANGE_CONFIGURATION)
    async def on_did_change_configuration(
        params: types.DidChangeConfigurationParams,
    ) -> None:
        if isinstance(params.settings, dict):
            server.config.update_from_mapping(params.settings)
            configure_logging(server.config.log_level)
            changed = server.octave.configure(
                octave_path=server.config.octave_path,
                request_timeout=server.config.request_timeout,
                startup_timeout=server.config.startup_timeout,
                min_octave_major=server.config.min_octave_major,
            )
            if changed:
                server.runner.configure(server.config.octave_path)
                await server.runner.stop()
                server.introspector.invalidate_all()
                await server.octave.stop()
                await server.probe_and_prepare_octave()
                if server.octave.is_running:
                    await server.introspector.ensure_warmed()

    @server.feature(
        types.TEXT_DOCUMENT_COMPLETION,
        types.CompletionOptions(
            trigger_characters=[".", "(", "/", "\\"],
            resolve_provider=True,
        ),
    )
    async def on_completion(
        params: types.CompletionParams,
    ) -> types.CompletionList | None:
        uri = params.text_document.uri
        text = _get_document_text(server, uri)
        return await provide_completions(
            uri=uri,
            text=text,
            position=params.position,
            workspace=server.workspace_index,
            introspector=server.introspector,
        )

    @server.feature(types.COMPLETION_ITEM_RESOLVE)
    async def on_completion_resolve(
        item: types.CompletionItem,
    ) -> types.CompletionItem:
        return await resolve_completion_item(item, server.introspector)

    @server.feature(
        types.TEXT_DOCUMENT_SIGNATURE_HELP,
        types.SignatureHelpOptions(
            trigger_characters=["(", ","],
            retrigger_characters=[","],
        ),
    )
    async def on_signature_help(
        params: types.SignatureHelpParams,
    ) -> types.SignatureHelp | None:
        uri = params.text_document.uri
        text = _get_document_text(server, uri)
        return await provide_signature_help(
            uri=uri,
            text=text,
            position=params.position,
            workspace=server.workspace_index,
            introspector=server.introspector,
        )

    @server.feature(types.TEXT_DOCUMENT_HOVER)
    async def on_hover(params: types.HoverParams) -> types.Hover | None:
        uri = params.text_document.uri
        text = _get_document_text(server, uri)
        return await provide_hover(
            uri=uri,
            text=text,
            position=params.position,
            workspace=server.workspace_index,
            introspector=server.introspector,
        )

    @server.feature(types.TEXT_DOCUMENT_DOCUMENT_SYMBOL)
    def on_document_symbol(
        params: types.DocumentSymbolParams,
    ) -> list[types.DocumentSymbol]:
        uri = params.text_document.uri
        text = _get_document_text(server, uri)
        return provide_document_symbols(uri, text, server.workspace_index)

    @server.feature(types.WORKSPACE_SYMBOL)
    def on_workspace_symbol(
        params: types.WorkspaceSymbolParams,
    ) -> list[types.WorkspaceSymbol]:
        return provide_workspace_symbols(params.query, server.workspace_index)

    @server.feature(types.TEXT_DOCUMENT_DEFINITION)
    async def on_definition(
        params: types.DefinitionParams,
    ) -> types.Location | None:
        uri = params.text_document.uri
        text = _get_document_text(server, uri)
        return await provide_definition(
            uri=uri,
            text=text,
            position=params.position,
            workspace=server.workspace_index,
            introspector=server.introspector,
        )

    @server.feature(types.TEXT_DOCUMENT_REFERENCES)
    async def on_references(
        params: types.ReferenceParams,
    ) -> list[types.Location]:
        uri = params.text_document.uri
        text = _get_document_text(server, uri)
        return await provide_references(
            uri=uri,
            text=text,
            position=params.position,
            include_declaration=params.context.include_declaration,
            workspace=server.workspace_index,
            introspector=server.introspector,
        )

    @server.feature(types.TEXT_DOCUMENT_DOCUMENT_HIGHLIGHT)
    async def on_document_highlight(
        params: types.DocumentHighlightParams,
    ) -> list[types.DocumentHighlight]:
        uri = params.text_document.uri
        text = _get_document_text(server, uri)
        return await provide_document_highlights(
            uri=uri,
            text=text,
            position=params.position,
            workspace=server.workspace_index,
            introspector=server.introspector,
        )

    @server.feature(types.TEXT_DOCUMENT_PREPARE_RENAME)
    async def on_prepare_rename(
        params: types.PrepareRenameParams,
    ) -> types.PrepareRenamePlaceholder | None:
        uri = params.text_document.uri
        text = _get_document_text(server, uri)
        return await provide_prepare_rename(
            uri=uri,
            text=text,
            position=params.position,
            workspace=server.workspace_index,
            introspector=server.introspector,
        )

    @server.feature(
        types.TEXT_DOCUMENT_RENAME,
        types.RenameOptions(prepare_provider=True),
    )
    async def on_rename(
        params: types.RenameParams,
    ) -> types.WorkspaceEdit | None:
        uri = params.text_document.uri
        text = _get_document_text(server, uri)
        try:
            return await provide_rename(
                uri=uri,
                text=text,
                position=params.position,
                new_name=params.new_name,
                workspace=server.workspace_index,
                introspector=server.introspector,
            )
        except ValueError as exc:
            raise JsonRpcInvalidParams(str(exc)) from exc

    @server.feature(
        types.TEXT_DOCUMENT_CODE_ACTION,
        types.CodeActionOptions(
            code_action_kinds=[
                types.CodeActionKind.QuickFix,
                types.CodeActionKind.Refactor,
                types.CodeActionKind.RefactorRewrite,
            ]
        ),
    )
    def on_code_action(
        params: types.CodeActionParams,
    ) -> list[types.CodeAction]:
        uri = params.text_document.uri
        text = _get_document_text(server, uri)
        return provide_code_actions(
            uri=uri,
            text=text,
            action_range=params.range,
            context=params.context,
            workspace=server.workspace_index,
            introspector=server.introspector,
        )

    @server.feature(types.TEXT_DOCUMENT_FORMATTING)
    def on_formatting(
        params: types.DocumentFormattingParams,
    ) -> list[types.TextEdit]:
        uri = params.text_document.uri
        text = _get_document_text(server, uri)
        return format_document(text, params.options, server.config)

    @server.feature(types.TEXT_DOCUMENT_RANGE_FORMATTING)
    def on_range_formatting(
        params: types.DocumentRangeFormattingParams,
    ) -> list[types.TextEdit]:
        uri = params.text_document.uri
        text = _get_document_text(server, uri)
        return format_range(text, params.range, params.options, server.config)

    @server.feature(
        types.TEXT_DOCUMENT_SEMANTIC_TOKENS_FULL,
        SEMANTIC_TOKENS_LEGEND,
    )
    async def on_semantic_tokens_full(
        params: types.SemanticTokensParams,
    ) -> types.SemanticTokens:
        uri = params.text_document.uri
        text = _get_document_text(server, uri)
        if server.octave.is_running:
            await server.introspector.ensure_warmed()
        return provide_semantic_tokens(
            uri=uri,
            text=text,
            workspace=server.workspace_index,
            introspector=server.introspector,
        )

    @server.feature(types.TEXT_DOCUMENT_FOLDING_RANGE)
    def on_folding_range(
        params: types.FoldingRangeParams,
    ) -> list[types.FoldingRange]:
        uri = params.text_document.uri
        text = _get_document_text(server, uri)
        return provide_folding_ranges(
            uri=uri,
            text=text,
            workspace=server.workspace_index,
        )

    @server.feature(types.TEXT_DOCUMENT_CODE_LENS)
    def on_code_lens(params: types.CodeLensParams) -> list[types.CodeLens]:
        uri = params.text_document.uri
        entry = server.workspace_index.get(uri)
        if entry is None:
            return []
        parsed = entry.parse_result
        if parsed.classes:
            return []
        # Offer Run lens for scripts and 0-arg entry functions
        if parsed.functions and parsed.functions[0].params:
            return []
        target_line = parsed.functions[0].range.start.line if parsed.functions else 0
        return [
            types.CodeLens(
                range=types.Range(
                    start=types.Position(line=target_line, character=0),
                    end=types.Position(line=target_line, character=0),
                ),
                command=types.Command(
                    title="▶ Run Octave File",
                    command="octave.runFile",
                    arguments=[uri],
                ),
            )
        ]

    def _report_runtime_result(label: str, result: RuntimeResult) -> None:
        if result.stdout:
            server.window_log_message(
                types.LogMessageParams(
                    type=types.MessageType.Info,
                    message=f"[{label} stdout]\n{result.stdout}",
                )
            )
        if result.stderr:
            server.window_log_message(
                types.LogMessageParams(
                    type=types.MessageType.Error if not result.ok else types.MessageType.Warning,
                    message=f"[{label} stderr]\n{result.stderr}",
                )
            )
        if result.frames:
            locs = "\n".join(f"  {f.format_clickable()}" for f in result.frames)
            server.window_log_message(
                types.LogMessageParams(
                    type=types.MessageType.Error,
                    message=f"[{label} stack]\n{locs}",
                )
            )
        if not result.ok and result.error_message:
            server.window_show_message(
                types.ShowMessageParams(
                    type=types.MessageType.Error,
                    message=f"Octave error: {result.error_message}",
                )
            )

    @server.command("octave.runFile")
    async def cmd_run_file(uri: str) -> dict[str, Any]:
        from pathlib import Path

        fs_path = to_fs_path(uri)
        if not fs_path:
            return RuntimeResult(
                ok=False,
                stdout="",
                stderr=f"Unsupported non-file URI: {uri}",
                error_message=f"Unsupported non-file URI: {uri}",
            ).to_dict()
        result = await server.runner.run_file(Path(fs_path))
        _report_runtime_result(Path(fs_path).name, result)
        return result.to_dict()

    @server.command("octave.runSelection")
    async def cmd_run_selection(uri: str, code: str) -> dict[str, Any]:
        from pathlib import Path

        fs_path = to_fs_path(uri)
        fpath = Path(fs_path) if fs_path else None
        result = await server.runner.run_selection(code, file_path=fpath)
        _report_runtime_result("selection", result)
        return result.to_dict()

    @server.command("octave.evalCommand")
    async def cmd_eval_command(code: str) -> dict[str, Any]:
        result = await server.runner.run_selection(code)
        _report_runtime_result("eval", result)
        return result.to_dict()

    @server.command("octave.cancelExecution")
    async def cmd_cancel_execution() -> dict[str, Any]:
        cancelled = await server.runner.cancel()
        return {"cancelled": cancelled}

    @server.command("octave.resetSession")
    async def cmd_reset_session() -> dict[str, Any]:
        await server.runner.reset()
        server.window_log_message(
            types.LogMessageParams(
                type=types.MessageType.Info,
                message="GNU Octave runtime session reset.",
            )
        )
        return {"reset": True}

    return server


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for starting the GNU Octave Language Server."""
    parser = argparse.ArgumentParser(
        prog="octave-lsp",
        description="GNU Octave Language Server over LSP STDIO.",
    )
    parser.add_argument(
        "--stdio",
        action="store_true",
        help="Communicate over standard input/output (default).",
    )
    parser.add_argument(
        "--log-level",
        default=None,
        help="Logging level on stderr (DEBUG, INFO, WARNING, ERROR).",
    )
    parser.add_argument(
        "--octave-path",
        default=None,
        help="Path to the octave-cli executable.",
    )
    parser.add_argument(
        "--version",
        action="store_true",
        help="Print octave-lsp version and exit.",
    )

    args = parser.parse_args(argv)
    if args.version:
        sys.stdout.write(f"octave-lsp {__version__}\n")
        return 0

    config = ServerConfig.from_env()
    if args.log_level:
        config.log_level = args.log_level.upper()
    if args.octave_path:
        config.octave_path = args.octave_path

    configure_logging(config.log_level)
    server = create_server(config=config)
    logger.info("Starting octave-lsp v%s on stdio", __version__)
    server.start_io()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
