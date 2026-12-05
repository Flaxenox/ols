use zed_extension_api::{
    self as zed,
    lsp::{Completion, CompletionKind, Symbol, SymbolKind},
    settings::LspSettings,
    CodeLabel, CodeLabelSpan, DebugAdapterBinary, DebugConfig, DebugRequest, DebugScenario,
    DebugTaskDefinition, LanguageServerId, Result, StartDebuggingRequestArguments,
    StartDebuggingRequestArgumentsRequest,
};

struct OctaveExtension;

impl OctaveExtension {
    fn resolve_tool_binary(
        &self,
        tool_name: &str,
        worktree: &zed::Worktree,
    ) -> Result<(String, Vec<(String, String)>)> {
        let env = worktree.shell_env();
        if let Some(path) = worktree.which(tool_name) {
            return Ok((path, env));
        }
        Err(format!(
            "Could not find '{tool_name}' in PATH. Ensure ~/.local/bin (or the octave-lsp venv bin directory) is in PATH."
        ))
    }

    fn resolve_server_binary(
        &self,
        language_server_id: &LanguageServerId,
        worktree: &zed::Worktree,
    ) -> Result<(String, Vec<String>, Vec<(String, String)>)> {
        let lsp_settings = LspSettings::for_worktree(language_server_id.as_ref(), worktree).ok();

        if let Some(settings) = lsp_settings {
            if let Some(binary) = settings.binary {
                if let Some(path) = binary.path {
                    let args = binary
                        .arguments
                        .unwrap_or_else(|| vec!["--stdio".to_string()]);
                    let mut env = worktree.shell_env();
                    if let Some(extra_env) = binary.env {
                        for (k, v) in extra_env {
                            env.push((k, v));
                        }
                    }
                    return Ok((path, args, env));
                }
            }
        }

        let (path, env) = self.resolve_tool_binary("octave-lsp", worktree)?;
        Ok((path, vec!["--stdio".to_string()], env))
    }
}

impl zed::Extension for OctaveExtension {
    fn new() -> Self {
        Self
    }

    fn language_server_command(
        &mut self,
        language_server_id: &LanguageServerId,
        worktree: &zed::Worktree,
    ) -> Result<zed::Command> {
        match language_server_id.as_ref() {
            "octave-lsp" => {
                let (command, args, env) =
                    self.resolve_server_binary(language_server_id, worktree)?;
                Ok(zed::Command { command, args, env })
            }
            other => Err(format!("Unknown language server: {other}")),
        }
    }

    fn language_server_initialization_options(
        &mut self,
        language_server_id: &LanguageServerId,
        worktree: &zed::Worktree,
    ) -> Result<Option<zed::serde_json::Value>> {
        let settings = LspSettings::for_worktree(language_server_id.as_ref(), worktree)
            .ok()
            .and_then(|s| s.initialization_options);
        Ok(settings)
    }

    fn language_server_workspace_configuration(
        &mut self,
        language_server_id: &LanguageServerId,
        worktree: &zed::Worktree,
    ) -> Result<Option<zed::serde_json::Value>> {
        let settings = LspSettings::for_worktree(language_server_id.as_ref(), worktree)
            .ok()
            .and_then(|s| s.settings);
        Ok(settings)
    }

    fn label_for_completion(
        &self,
        _language_server_id: &LanguageServerId,
        completion: Completion,
    ) -> Option<CodeLabel> {
        let highlight = match completion.kind? {
            CompletionKind::Function | CompletionKind::Method => Some("function".to_string()),
            CompletionKind::Variable | CompletionKind::TypeParameter => Some("variable".to_string()),
            CompletionKind::Field | CompletionKind::Property => {
                Some("variable.other.member".to_string())
            }
            CompletionKind::Class => Some("type".to_string()),
            CompletionKind::Keyword => Some("keyword".to_string()),
            CompletionKind::Constant => Some("constant".to_string()),
            _ => None,
        };

        let label = completion.label;
        let len = label.len();
        let mut spans = vec![CodeLabelSpan::literal(label.clone(), highlight)];
        let mut code = label;
        if let Some(detail) = completion.detail {
            if !detail.is_empty() {
                let suffix = format!("  {detail}");
                spans.push(CodeLabelSpan::literal(
                    suffix.clone(),
                    Some("comment".to_string()),
                ));
                code.push_str(&suffix);
            }
        }

        Some(CodeLabel {
            code,
            spans,
            filter_range: (0..len).into(),
        })
    }

    fn label_for_symbol(
        &self,
        _language_server_id: &LanguageServerId,
        symbol: Symbol,
    ) -> Option<CodeLabel> {
        let highlight = match symbol.kind {
            SymbolKind::Function | SymbolKind::Method => Some("function".to_string()),
            SymbolKind::Class => Some("type".to_string()),
            SymbolKind::Property | SymbolKind::Field => Some("variable.other.member".to_string()),
            SymbolKind::Variable => Some("variable".to_string()),
            _ => None,
        };
        let len = symbol.name.len();
        Some(CodeLabel {
            code: symbol.name.clone(),
            spans: vec![CodeLabelSpan::literal(symbol.name, highlight)],
            filter_range: (0..len).into(),
        })
    }

    fn get_dap_binary(
        &mut self,
        adapter_name: String,
        config: DebugTaskDefinition,
        user_provided_debug_adapter_path: Option<String>,
        worktree: &zed::Worktree,
    ) -> Result<DebugAdapterBinary> {
        if adapter_name != "octave" {
            return Err(format!("Unknown debug adapter: {adapter_name}"));
        }

        let (command, env) = match user_provided_debug_adapter_path {
            Some(path) => (path, worktree.shell_env()),
            None => self.resolve_tool_binary("octave-dap", worktree)?,
        };

        let parsed: zed::serde_json::Value = zed::serde_json::from_str(&config.config)
            .map_err(|e| format!("Invalid Octave debug configuration JSON: {e}"))?;
        let cwd = parsed
            .get("cwd")
            .and_then(|v| v.as_str())
            .map(ToOwned::to_owned)
            .or_else(|| Some(worktree.root_path()));

        let request = match parsed.get("request").and_then(|v| v.as_str()) {
            Some("attach") => {
                return Err(
                    "GNU Octave CLI does not support attaching to an external running Octave process."
                        .to_string(),
                )
            }
            _ => StartDebuggingRequestArgumentsRequest::Launch,
        };

        Ok(DebugAdapterBinary {
            command: Some(command),
            arguments: vec!["--stdio".to_string()],
            envs: env,
            cwd,
            connection: None,
            request_args: StartDebuggingRequestArguments {
                configuration: config.config,
                request,
            },
        })
    }

    fn dap_request_kind(
        &mut self,
        adapter_name: String,
        config: zed::serde_json::Value,
    ) -> Result<StartDebuggingRequestArgumentsRequest> {
        if adapter_name != "octave" {
            return Err(format!("Unknown debug adapter: {adapter_name}"));
        }
        match config.get("request").and_then(|v| v.as_str()) {
            Some("launch") | None => Ok(StartDebuggingRequestArgumentsRequest::Launch),
            Some("attach") => Err(
                "GNU Octave CLI does not support DAP attach; use 'launch' instead.".to_string(),
            ),
            Some(other) => Err(format!("Unsupported Octave debug request kind: '{other}'")),
        }
    }

    fn dap_config_to_scenario(&mut self, config: DebugConfig) -> Result<DebugScenario> {
        let launch = match config.request {
            DebugRequest::Launch(launch) => launch,
            DebugRequest::Attach(_) => {
                return Err(
                    "GNU Octave CLI does not support attaching to an existing process.".to_string(),
                )
            }
        };

        let scenario_config = zed::serde_json::json!({
            "request": "launch",
            "program": launch.program,
            "cwd": launch.cwd,
            "args": launch.args,
            "stopOnEntry": config.stop_on_entry.unwrap_or(false),
        });

        Ok(DebugScenario {
            label: config.label,
            adapter: config.adapter,
            build: None,
            config: scenario_config.to_string(),
            tcp_connection: None,
        })
    }
}

zed::register_extension!(OctaveExtension);
