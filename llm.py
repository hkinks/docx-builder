"""llm.py: LLM provider adapters for the agent loop (stdlib only).

Each provider exposes next(timeout) -> (text, [(call_id, code)]), results(results, note), a `usage` dict,
and state()/load_state() so a worker can checkpoint a job after every step and another worker can resume it
(`resumable = False` for providers whose conversation lives outside this process).
"""
import json, os, re, shutil, subprocess, tempfile, urllib.error, urllib.request

TOOL_DESC = ("Run a complete Python script in the sandbox. Preset input/output path variables "
             "(INPUT_DOCX/OUTPUT_DOCX or INPUT_XLSX/OUTPUT_XLSX, INPUT_DIR) and helpers "
             "(docxhelpers/xlsxhelpers) are preloaded. Returns exit code, stdout, stderr and validation.")
MODEL_ALIASES = {"haiku": "claude-haiku-5-5", "sonnet": "claude-sonnet-5-5", "opus": "claude-opus-5-5",
                 "hydrogen": "gemini-4-hydrogen-low", "carbon": "gemini-4-carbon-low", "neon": "gemini-4-neon-low"}
CODE_BLOCK = re.compile(r"```(?:python|py)?[ \t]*\n(.*?)```", re.S)


def http_json(url, body, headers, timeout=300):
    req = urllib.request.Request(url, json.dumps(body).encode(), {"content-type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:  # error bodies never contain our key
        raise RuntimeError(f"LLM HTTP {e.code}: {e.read()[:500].decode('utf-8', 'replace')}") from None


class Provider:
    resumable = True
    state_keys = ("usage",)
    default_timeout = 300

    def state(self):
        return {k: getattr(self, k) for k in self.state_keys} if self.resumable else None

    def load_state(self, state):
        for k in self.state_keys:
            if k in state:
                setattr(self, k, state[k])

    def _timeout(self, timeout):
        return max(1, min(self.default_timeout, timeout)) if timeout else self.default_timeout

    def close(self):
        pass


class Anthropic(Provider):
    """Messages API over raw HTTP. One custom tool; full assistant content is appended back."""
    state_keys = ("msgs", "usage")

    def __init__(self, system, user, model=None):
        self.system, self.msgs = system, [{"role": "user", "content": user}]
        self.model = model or os.environ.get("LLM_MODEL", "claude-sonnet-5-5")
        self.usage = {"input_tokens": 0, "output_tokens": 0}
        self.url = os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com").rstrip("/") + "/v1/messages"

    def next(self, timeout=None):
        body = {"model": self.model, "max_tokens": 16000, "system": self.system, "messages": self.msgs,
                "output_config": {"effort": os.environ.get("LLM_EFFORT", "medium")},
                "tools": [{"name": "run_python", "description": TOOL_DESC, "strict": True, "input_schema": {
                    "type": "object", "properties": {"code": {"type": "string"}},
                    "required": ["code"], "additionalProperties": False}}]}
        headers = {"x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01"}
        if (os.environ.get("ANTHROPIC_FALLBACKS", "1") == "1"  # server-side refusal fallback
                and self.model in ("claude-sonnet-5-5", "claude-opus-5-5", "claude-opus-5", "claude-fable-5-1")):
            body["fallbacks"] = "default"
            headers["anthropic-beta"] = "server-side-fallback-2026-07-01"
        r = http_json(self.url, body, headers, self._timeout(timeout))
        for k in self.usage:
            self.usage[k] += (r.get("usage") or {}).get(k, 0)
        if r.get("stop_reason") == "refusal":
            raise RuntimeError(f"model refused: {r.get('stop_details')}")
        self.msgs.append({"role": "assistant", "content": r["content"]})
        text = " ".join(b["text"] for b in r["content"] if b["type"] == "text")
        calls = [(b["id"], b["input"].get("code", "")) for b in r["content"]
                 if b["type"] == "tool_use" and b["name"] == "run_python"]
        return text, calls

    def results(self, results, note=None):
        content = [{"type": "tool_result", "tool_use_id": i, "content": t} for i, t in results]
        self.msgs.append({"role": "user", "content": content + ([{"type": "text", "text": note}] if note else [])})


def _tool_code(call):
    """Code argument of an OpenAI-style tool call; servers send arguments as a JSON string or an object."""
    args = call["function"]["arguments"]
    try:
        args = json.loads(args) if isinstance(args, str) else args
        return str(args.get("code", ""))
    except (ValueError, AttributeError):
        return "raise SystemExit('tool arguments were not valid JSON')"


class OpenAICompat(Provider):
    """Chat Completions with tools (OpenAI, llama.cpp server, vLLM, Ollama ...)."""
    state_keys = ("msgs", "usage")

    def __init__(self, system, user, model=None):
        self.msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        self.url = os.environ.get("LLM_BASE_URL", "http://127.0.0.1:8080/v1").rstrip("/") + "/chat/completions"
        self.model = model or os.environ.get("LLM_MODEL", "local")
        self.usage = {"input_tokens": 0, "output_tokens": 0}

    def next(self, timeout=None):
        body = {"model": self.model, "messages": self.msgs, "tools": [{"type": "function", "function": {
            "name": "run_python", "description": TOOL_DESC, "parameters": {
                "type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]}}}]}
        key = os.environ.get("LLM_API_KEY")
        r = http_json(self.url, body, {"authorization": f"Bearer {key}"} if key else {}, self._timeout(timeout))
        u = r.get("usage") or {}
        self.usage["input_tokens"] += u.get("prompt_tokens", 0)
        self.usage["output_tokens"] += u.get("completion_tokens", 0)
        msg = r["choices"][0]["message"]
        self.msgs.append({k: v for k, v in msg.items() if k in ("role", "content", "tool_calls")})
        calls = [(c["id"], _tool_code(c)) for c in msg.get("tool_calls") or []]
        return msg.get("content") or "", calls

    def results(self, results, note=None):
        self.msgs += [{"role": "tool", "tool_call_id": i, "content": t} for i, t in results]
        if note:
            self.msgs.append({"role": "user", "content": note})


class _TextProtocolCLI(Provider):
    """Shared parts of the CLI providers: temp cwd, fenced-python-block tool protocol."""
    def _make_cwd(self, prefix):
        self.cwd = tempfile.mkdtemp(prefix=prefix)

    @staticmethod
    def _calls(text, call_id):
        m = CODE_BLOCK.search(text)
        return [(call_id, m.group(1))] if m else []

    @staticmethod
    def _results_text(results, note):
        body = "\n\n".join(f"run_python result:\n{t}" for _, t in results)
        return (body + ("\n\n" + note if note else "")).strip()

    def close(self):
        shutil.rmtree(getattr(self, "cwd", ""), ignore_errors=True)

    def __del__(self):
        self.close()


class ClaudeCLI(_TextProtocolCLI):
    """Claude Code CLI in headless mode (`claude -p`), e.g. with a Claude subscription login.

    No native tool calling: text protocol (one ```python block = run it, DONE = finished). Stateless:
    the whole transcript is resent each turn (no session files, nothing to resume). Claude Code's own
    tools, MCP servers, settings, hooks and plugins are disabled; runs in an empty temp cwd.
    """
    PROTOCOL = ("\n\n## Tool protocol for this session\nYou cannot call tools directly. To execute code, reply "
                "with exactly one fenced ```python block containing the complete script (the run_python tool); "
                "text outside the block is ignored. You will get the result in the next user turn. When the "
                "last run succeeded and validation shows no problems, reply with DONE and a one-sentence "
                "summary, without any code block.")
    state_keys = ("turns", "usage")

    def __init__(self, system, user, model=None):
        self.system = system + self.PROTOCOL
        self.turns = [("user", user)]
        self.model = model or os.environ.get("LLM_MODEL", "claude-haiku-5-5")
        self.usage = {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0}
        self.default_timeout = int(os.environ.get("CLAUDE_CLI_TIMEOUT", "600"))
        self._make_cwd("claude-cli-")

    def load_state(self, state):
        super().load_state(state)
        self.turns = [tuple(t) for t in self.turns]

    def _prompt(self):
        if len(self.turns) == 1:
            return self.turns[0][1]
        parts = ["Conversation so far (you are the assistant; continue it with your next reply):"]
        parts += [f"<{role}_turn>\n{text}\n</{role}_turn>" for role, text in self.turns]
        return "\n\n".join(parts)

    def next(self, timeout=None):
        cmd = [os.environ.get("CLAUDE_BIN", "claude"), "-p", "--model", self.model, "--output-format", "json",
               "--system-prompt", self.system, "--tools", "", "--strict-mcp-config",
               "--mcp-config", '{"mcpServers":{}}', "--setting-sources", "", "--no-session-persistence",
               "--effort", os.environ.get("LLM_EFFORT", "medium")]
        r = subprocess.run(cmd, input=self._prompt(), capture_output=True, text=True, cwd=self.cwd,
                           timeout=self._timeout(timeout))
        try:
            out = json.loads(r.stdout)
        except ValueError:
            raise RuntimeError(f"claude CLI failed (exit {r.returncode}): {r.stderr[-300:]}") from None
        if out.get("is_error"):
            raise RuntimeError(f"claude CLI error: {str(out.get('result'))[:300]}")
        u = out.get("usage") or {}
        self.usage["input_tokens"] += (u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0)
                                       + u.get("cache_read_input_tokens", 0))
        self.usage["output_tokens"] += u.get("output_tokens", 0)
        self.usage["cost_usd"] = round(self.usage["cost_usd"] + (out.get("total_cost_usd") or 0), 5)
        text = out.get("result") or ""
        self.turns.append(("assistant", text))
        return text, self._calls(text, f"t{len(self.turns)}")

    def results(self, results, note=None):
        self.turns.append(("user", self._results_text(results, note)))


class AgyCLI(_TextProtocolCLI):
    """Antigravity CLI in headless print mode (`agy -p`), using the local agy subscription login.

    Text protocol (one ```python block = run it in the sandbox, DONE = finished). Runs in an empty
    temp cwd with slash commands disabled; resumes the same agy conversation across turns. agy takes
    the prompt only as one argv string (Linux caps it at 128 KiB): larger prompts fail with a clear error
    instead of E2BIG. Not resumable on another worker: the conversation lives in the CLI's own state,
    so a retried job restarts from step 1.
    """
    PROTOCOL = ("\n\n## Tool protocol for this session\nDo NOT invoke any CLI tools (no run_command, "
                "write_file, edit_file, read_file, etc.). To execute Python in the locked sandbox, reply "
                "with exactly one fenced ```python block containing the complete script (the run_python tool); "
                "text outside the block is ignored. You will receive the sandbox result in the next message. "
                "When the last run succeeded and validation shows no problems, reply with DONE and a "
                "one-sentence summary, without any code block.")
    resumable = False

    def __init__(self, system, user, model=None):
        self.model = model or os.environ.get("LLM_MODEL", "gemini-4-hydrogen-low")
        self.usage = {"input_tokens": 0, "output_tokens": 0}
        self.default_timeout = int(os.environ.get("AGY_CLI_TIMEOUT", "600"))
        self._make_cwd("agy-cli-")
        self.conv_id = None
        self.next_prompt = f"<system_instructions>\n{system}{self.PROTOCOL}\n</system_instructions>\n\n{user}"

    ARG_MAX = 128 * 1024 - 64  # Linux MAX_ARG_STRLEN for one argv string; agy reads no prompt from stdin

    def _run(self, timeout):
        arg = f"-p={self.next_prompt}"
        if len(arg.encode()) > self.ARG_MAX:
            raise RuntimeError(f"agy prompt is {len(arg.encode())} bytes, over the {self.ARG_MAX} byte argv limit "
                               "(agy -p takes the prompt as one argument); use fewer/smaller input files "
                               "or another provider")
        cmd = [os.environ.get("AGY_BIN", "agy"), "--model", self.model, "--output-format", "json",
               "--disable-slash-commands"] + (["--conversation", self.conv_id] if self.conv_id else []) + [arg]
        return subprocess.run(cmd, capture_output=True, text=True, cwd=self.cwd, timeout=self._timeout(timeout))

    def next(self, timeout=None):
        r = self._run(timeout)
        lines = [ln for ln in r.stdout.splitlines() if ln.strip().startswith("{")]
        try:
            out = json.loads(lines[-1]) if lines else None
        except ValueError:
            out = None
        if not out:
            raise RuntimeError(f"agy CLI failed (exit {r.returncode}): {(r.stderr or r.stdout)[-300:]}")
        if out.get("status") != "SUCCESS":
            raise RuntimeError(f"agy CLI error ({out.get('status')}): {str(out.get('error') or out.get('response'))[:300]}")
        self.conv_id = out.get("conversation_id") or self.conv_id
        u = out.get("usage") or {}
        self.usage["input_tokens"] += u.get("input_tokens", 0)
        self.usage["output_tokens"] += u.get("output_tokens", 0)
        text = out.get("response") or ""
        return text, self._calls(text, f"agy-{len(text)}")

    def results(self, results, note=None):
        self.next_prompt = self._results_text(results, note)


def make_llm(provider, system, user, instruction, model=None):
    if provider == "mock":
        import mock_llm
        return mock_llm.MockLLM(system, user, instruction)
    if provider in ("anthropic", "claude-cli", "agy-cli"):
        model = MODEL_ALIASES.get(model, model)
    providers = {"anthropic": Anthropic, "openai": OpenAICompat, "claude-cli": ClaudeCLI, "agy-cli": AgyCLI}
    return providers[provider](system, user, model)
