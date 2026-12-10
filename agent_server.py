#!/usr/bin/env python3
"""agent_server.py: REST API + LLM agent loop that builds/edits .docx and .xlsx files via sandbox_run.

Stdlib only. The LLM gets one tool, run_python(code), executed by sandbox_run.run() with the
uploaded document/workbook read-only and a per-job output dir. See README.md for the API.
"""
import base64, email.parser, email.policy, hmac, json, os, re, shutil, sys, tempfile
import threading, time, traceback, urllib.error, urllib.request, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import sandbox_run

HERE = os.path.dirname(os.path.abspath(__file__))


def load_env_file():
    """KEY=VALUE lines from ENV_FILE, ./.env, or ~/.config/sandbox-run/env (values are never printed)."""
    candidates = ([os.environ["ENV_FILE"]] if os.environ.get("ENV_FILE")
                  else [os.path.join(HERE, ".env"), os.path.expanduser("~/.config/sandbox-run/env")])
    path = next((p for p in candidates if os.path.isfile(p)), None)
    if not path:
        return
    if os.stat(path).st_mode & 0o077:
        print(f"warning: {path} is readable by group/others, chmod 600 it", file=sys.stderr)
    with open(path) as f:
        for line in f:
            k, sep, v = line.strip().partition("=")
            if sep and k and not k.startswith("#"):
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    print(f"loaded env file {path}", file=sys.stderr)


load_env_file()
CFG = {
    "token": os.environ.get("API_TOKEN", ""),
    "allow_no_auth": os.environ.get("ALLOW_NO_AUTH", "") == "1",
    "provider": os.environ.get("LLM_PROVIDER") or ("anthropic" if os.environ.get("ANTHROPIC_API_KEY") else "openai"),
    "max_steps": int(os.environ.get("MAX_STEPS", "8")),
    "timeout": int(os.environ.get("SANDBOX_TIMEOUT", "60")),
    "mem_mb": int(os.environ.get("SANDBOX_MEM_MB", "1024")),
    "max_upload": int(os.environ.get("MAX_UPLOAD_MB", "20")) << 20,
    "max_files": int(os.environ.get("MAX_FILES", "6")),
    "max_total": int(os.environ.get("MAX_TOTAL_UPLOAD_MB", "50")) << 20,
    "ttl": int(os.environ.get("JOB_TTL", "3600")),
    "concurrency": int(os.environ.get("MAX_CONCURRENT_JOBS", "2")),
    "helpers": os.environ.get("HELPERS_DIR", os.path.join(HERE, "sandbox_lib")),
    "data": os.environ.get("DATA_DIR", tempfile.gettempdir()),
    "docx_version": os.environ.get("DOCX_VERSION", "1.2.0"),
    "openpyxl_version": os.environ.get("OPENPYXL_VERSION", "3.1.5"),
    "extra_ro": [p for p in os.environ.get("SANDBOX_EXTRA_RO", "").split(":") if p],  # e.g. /nix/store
}
FORMATS = {
    "docx": {
        "ext": ".docx",
        "mime": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "prompt": "system.md",
        "helper": "docxhelpers",
        "in_var": "INPUT_DOCX",
        "out_var": "OUTPUT_DOCX",
    },
    "xlsx": {
        "ext": ".xlsx",
        "mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "prompt": "xlsx.md",
        "helper": "xlsxhelpers",
        "in_var": "INPUT_XLSX",
        "out_var": "OUTPUT_XLSX",
    },
}
DOCX_MIME = FORMATS["docx"]["mime"]
TOOL_DESC = ("Run a complete Python script in the sandbox. Preset input/output path variables "
             "(INPUT_DOCX/OUTPUT_DOCX or INPUT_XLSX/OUTPUT_XLSX, INPUT_DIR) and helpers "
             "(docxhelpers/xlsxhelpers) are preloaded. Returns exit code, stdout, stderr and validation.")
JOBS, LOCK, SLOTS = {}, threading.Lock(), threading.BoundedSemaphore(CFG["concurrency"])


def system_prompt(fmt="docx"):
    with open(os.path.join(HERE, "prompts", FORMATS[fmt]["prompt"])) as f:
        s = f.read()
    for k in ("docx_version", "openpyxl_version", "max_steps", "timeout", "mem_mb"):
        s = s.replace("{" + k + "}", str(CFG[k]))
    return s


# ------------------------------------------------------------------ LLM providers
def http_json(url, body, headers, timeout=300):
    req = urllib.request.Request(url, json.dumps(body).encode(), {"content-type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:  # error bodies never contain our key
        raise RuntimeError(f"LLM HTTP {e.code}: {e.read()[:500].decode('utf-8', 'replace')}") from None


class Anthropic:
    """Messages API over raw HTTP. One custom tool; full assistant content is appended back."""
    def __init__(self, system, user, model=None):
        self.system, self.msgs = system, [{"role": "user", "content": user}]
        self.model = model or os.environ.get("LLM_MODEL", "claude-sonnet-5-5")
        self.usage = {"input_tokens": 0, "output_tokens": 0}
        self.url = os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com").rstrip("/") + "/v1/messages"

    def next(self):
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
        r = http_json(self.url, body, headers)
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


class OpenAICompat:
    """Chat Completions with tools (OpenAI, llama.cpp server, vLLM, Ollama ...)."""
    def __init__(self, system, user, model=None):
        self.msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        self.url = os.environ.get("LLM_BASE_URL", "http://127.0.0.1:8080/v1").rstrip("/") + "/chat/completions"
        self.model = model or os.environ.get("LLM_MODEL", "local")
        self.usage = {"input_tokens": 0, "output_tokens": 0}

    def next(self):
        body = {"model": self.model, "messages": self.msgs, "tools": [{"type": "function", "function": {
            "name": "run_python", "description": TOOL_DESC, "parameters": {
                "type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]}}}]}
        key = os.environ.get("LLM_API_KEY")
        r = http_json(self.url, body, {"authorization": f"Bearer {key}"} if key else {})
        u = r.get("usage") or {}
        self.usage["input_tokens"] += u.get("prompt_tokens", 0)
        self.usage["output_tokens"] += u.get("completion_tokens", 0)
        msg = r["choices"][0]["message"]
        self.msgs.append({k: v for k, v in msg.items() if k in ("role", "content", "tool_calls")})
        calls = []
        for c in msg.get("tool_calls") or []:
            try:
                calls.append((c["id"], json.loads(c["function"]["arguments"]).get("code", "")))
            except (ValueError, AttributeError):
                calls.append((c["id"], "raise SystemExit('tool arguments were not valid JSON')"))
        return msg.get("content") or "", calls

    def results(self, results, note=None):
        self.msgs += [{"role": "tool", "tool_call_id": i, "content": t} for i, t in results]
        if note:
            self.msgs.append({"role": "user", "content": note})


class ClaudeCLI:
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

    def __init__(self, system, user, model=None):
        self.system = system + self.PROTOCOL
        self.turns = [("user", user)]
        self.model = model or os.environ.get("LLM_MODEL", "claude-haiku-5-5")
        self.usage = {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0}
        self.cwd = tempfile.mkdtemp(prefix="claude-cli-")

    def _prompt(self):
        if len(self.turns) == 1:
            return self.turns[0][1]
        parts = ["Conversation so far (you are the assistant; continue it with your next reply):"]
        parts += [f"<{role}_turn>\n{text}\n</{role}_turn>" for role, text in self.turns]
        return "\n\n".join(parts)

    def next(self):
        import subprocess
        cmd = [os.environ.get("CLAUDE_BIN", "claude"), "-p", "--model", self.model, "--output-format", "json",
               "--system-prompt", self.system, "--tools", "", "--strict-mcp-config",
               "--mcp-config", '{"mcpServers":{}}', "--setting-sources", "", "--no-session-persistence",
               "--effort", os.environ.get("LLM_EFFORT", "medium")]
        r = subprocess.run(cmd, input=self._prompt(), capture_output=True, text=True, cwd=self.cwd,
                           timeout=int(os.environ.get("CLAUDE_CLI_TIMEOUT", "600")))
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
        m = re.search(r"```(?:python|py)?[ \t]*\n(.*?)```", text, re.S)
        return text, ([(f"t{len(self.turns)}", m.group(1))] if m else [])

    def results(self, results, note=None):
        body = "\n\n".join(f"run_python result:\n{t}" for _, t in results)
        self.turns.append(("user", (body + ("\n\n" + note if note else "")).strip()))

    def close(self):
        shutil.rmtree(getattr(self, "cwd", ""), ignore_errors=True)

    def __del__(self):
        self.close()


class AgyCLI:
    """Antigravity CLI in headless print mode (`agy -p`), using the local agy subscription login.

    Text protocol (one ```python block = run it in the sandbox, DONE = finished). Runs in an empty
    temp cwd with slash commands disabled; resumes the same agy conversation across turns.
    """
    PROTOCOL = ("\n\n## Tool protocol for this session\nDo NOT invoke any CLI tools (no run_command, "
                "write_file, edit_file, read_file, etc.). To execute Python in the locked sandbox, reply "
                "with exactly one fenced ```python block containing the complete script (the run_python tool); "
                "text outside the block is ignored. You will receive the sandbox result in the next message. "
                "When the last run succeeded and validation shows no problems, reply with DONE and a "
                "one-sentence summary, without any code block.")

    def __init__(self, system, user, model=None):
        self.model = model or os.environ.get("LLM_MODEL", "gemini-4-hydrogen-low")
        self.usage = {"input_tokens": 0, "output_tokens": 0}
        self.cwd = tempfile.mkdtemp(prefix="agy-cli-")
        self.conv_id = None
        self.next_prompt = f"<system_instructions>\n{system}{self.PROTOCOL}\n</system_instructions>\n\n{user}"

    def next(self):
        import subprocess
        cmd = [os.environ.get("AGY_BIN", "agy"), "--model", self.model, "--output-format", "json",
               "--disable-slash-commands"]
        if self.conv_id:
            cmd += ["--conversation", self.conv_id]
        cmd.append(f"-p={self.next_prompt}")
        r = subprocess.run(cmd, capture_output=True, text=True, cwd=self.cwd,
                           timeout=int(os.environ.get("AGY_CLI_TIMEOUT", "600")))
        lines = [l for l in r.stdout.splitlines() if l.strip().startswith("{")]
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
        m = re.search(r"```(?:python|py)?[ \t]*\n(.*?)```", text, re.S)
        return text, ([(f"agy-{len(text)}", m.group(1))] if m else [])

    def results(self, results, note=None):
        body = "\n\n".join(f"run_python result:\n{t}" for _, t in results)
        self.next_prompt = (body + ("\n\n" + note if note else "")).strip()

    def close(self):
        shutil.rmtree(getattr(self, "cwd", ""), ignore_errors=True)

    def __del__(self):
        self.close()


MODEL_ALIASES = {"haiku": "claude-haiku-5-5", "sonnet": "claude-sonnet-5-5", "opus": "claude-opus-5-5",
                 "hydrogen": "gemini-4-hydrogen-low", "carbon": "gemini-4-carbon-low", "neon": "gemini-4-neon-low"}


def make_llm(system, user, instruction, model=None):
    if CFG["provider"] == "mock":
        import mock_llm
        return mock_llm.MockLLM(system, user, instruction)
    if CFG["provider"] in ("anthropic", "claude-cli", "agy-cli"):
        model = MODEL_ALIASES.get(model, model)
    providers = {"anthropic": Anthropic, "openai": OpenAICompat, "claude-cli": ClaudeCLI, "agy-cli": AgyCLI}
    return providers[CFG["provider"]](system, user, model)


# ------------------------------------------------------------------ agent loop
def preamble(job):
    spec = FORMATS[job["format"]]
    in_path = os.path.join(job["in"], "input" + spec["ext"]) if job["has_input"] else None
    out_path = os.path.join(job["out"], "output" + spec["ext"])
    files = {f["name"]: os.path.join(job["in"], f["stored"]) for f in job.get("files", [])}
    return (f"import sys; sys.path.insert(0, {CFG['helpers']!r})\n"
            f"INPUT_DIR = {job['in']!r}\n"
            f"INPUT_FILES = {files!r}  # uploaded name -> path (the first one is also INPUT_FILE)\n"
            f"INPUT_FILE = {in_path!r}\nOUTPUT_FILE = {out_path!r}\n"
            f"{spec['in_var']} = {in_path!r}\n{spec['out_var']} = {out_path!r}\n")


def sandbox(job, code):
    return sandbox_run.run(preamble(job) + code, job["in"], job["out"],
                           timeout=CFG["timeout"], mem=CFG["mem_mb"] << 20, cap=64 << 10,
                           extra_ro=[CFG["helpers"]] + CFG["extra_ro"])


def outline_of(job, path):
    spec = FORMATS[job["format"]]
    r = sandbox(job, f"import json, {spec['helper']} as _h\n"
                     f"print(json.dumps(_h.outline({path!r}), ensure_ascii=True))")
    if r["exit_code"] != 0:
        return "(could not parse input file: " + r["stderr"][-300:] + ")"
    return r["stdout"].strip()


def describe_input(job):
    """Text for the <document> block. One upload: the bare outline JSON (as before). Several uploads:
    a JSON list with name, path expression and outline of each file (names are sanitised server-side)."""
    if not job["has_input"]:
        return f"(no input {job['format']} file: create a new one)"
    files = job.get("files", [])
    if len(files) <= 1:
        out = outline_of(job, os.path.join(job["in"], "input" + FORMATS[job["format"]]["ext"]))
    else:
        items = []
        for i, f in enumerate(files):
            o = outline_of(job, os.path.join(job["in"], f["stored"]))
            try:
                o = json.loads(o)
            except ValueError:
                pass
            items.append({"name": f["name"], "path_expr": "INPUT_FILE" if i == 0 else f"INPUT_FILES[{f['name']!r}]",
                          "primary": i == 0, "outline": o})
        out = json.dumps({"input_files": items}, ensure_ascii=True)
    return out.replace("<", "\u003c")  # cannot close the <document> tag


def run_job(job):
    llm = None
    spec = FORMATS[job["format"]]
    out_name = "output" + spec["ext"]
    with SLOTS:
        with LOCK:
            job["status"] = "running"
        try:
            user = (f"Instruction:\n{job['instruction']}\n\n"
                    f"<document>\n{describe_input(job)}\n</document>")
            llm = make_llm(system_prompt(job["format"]), user, job["instruction"], job.get("model"))
            with LOCK:
                job["model"] = getattr(llm, "model", None)
            for step in range(1, CFG["max_steps"] + 1):
                text, calls = llm.next()
                entry = {"step": step, "model_text": text[:500], "runs": []}
                with LOCK:
                    job["usage"] = dict(getattr(llm, "usage", {}))
                    job["steps"].append(entry)
                if not calls:
                    probs = check_result(job)
                    if not probs:
                        with LOCK:
                            job["status"], job["summary"] = "done", text[:1000]
                        return
                    llm.results([], note=f"{out_name} is not ready: {probs}. Fix it with run_python.")
                    with LOCK:
                        entry["note"] = probs
                    continue
                results = []
                for call_id, code in calls[:3]:
                    r = sandbox(job, code)
                    run_entry = {"code": code[:4000], "exit_code": r["exit_code"],
                                 "timed_out": r["timed_out"], "stdout": r["stdout"][-1000:],
                                 "stderr": r["stderr"][-1500:], "outputs": r["outputs"]}
                    with LOCK:
                        entry["runs"].append(run_entry)
                    results.append((call_id, json.dumps({
                        "exit_code": r["exit_code"], "timed_out": r["timed_out"],
                        "stdout": r["stdout"][-3000:], "stderr": r["stderr"][-3000:],
                        "validation": r["outputs"] or "no files in output dir"})))
                results += [(i, "skipped: max 3 calls per turn") for i, _ in calls[3:]]
                llm.results(results)
            with LOCK:
                job["status"], job["error"] = "failed", f"no valid output after {CFG['max_steps']} steps"
        except Exception as e:
            with LOCK:
                job["status"], job["error"] = "failed", f"{type(e).__name__}: {e}"[:1000]
            traceback.print_exc()
        finally:
            if llm is not None and hasattr(llm, "close"):
                llm.close()


def check_result(job):
    out_name = "output" + FORMATS[job["format"]]["ext"]
    path = os.path.join(job["out"], out_name)
    if not os.path.isfile(path) or os.path.islink(path):
        return "missing"
    probs = [p for o in sandbox_run.check_outputs(job["out"], 200 << 20) if not o["ok"] for p in o["problems"]]
    return "; ".join(probs)


def janitor():
    while True:
        time.sleep(60)
        cutoff = time.time() - CFG["ttl"]
        with LOCK:
            old = [k for k, j in JOBS.items() if j["created"] < cutoff and j["status"] in ("done", "failed")]
            for k in old:
                shutil.rmtree(JOBS.pop(k)["dir"], ignore_errors=True)


# ------------------------------------------------------------------ HTTP API
def parse_upload(ctype, body):
    """-> (instruction, [(filename, bytes), ...], model, format). Several `file` parts (or `files` entries) are allowed."""
    if ctype.lower().startswith("multipart/form-data"):
        msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
            b"Content-Type: " + ctype.encode() + b"\r\n\r\n" + body)
        fields, files = {}, []
        for p in msg.iter_parts():
            name = p.get_param("name", header="content-disposition")
            if name in ("file", "files"):
                files.append((p.get_filename(), p.get_payload(decode=True)))
            else:
                fields[name] = p.get_payload(decode=True)
        instr = (fields.get("instruction") or b"").decode("utf-8", "replace")
        model = (fields.get("model") or b"").decode("ascii", "replace") or None
        fmt = (fields.get("format") or b"").decode("ascii", "replace").strip() or None
        return instr, files, model, fmt
    data = json.loads(body)
    fmt = data.get("format")
    files = []
    if data.get("xlsx_base64"):
        files.append((data.get("filename"), base64.b64decode(data["xlsx_base64"], validate=True)))
        fmt = fmt or "xlsx"
    else:
        single = data.get("file_base64") or data.get("docx_base64")
        if single:
            files.append((data.get("filename"), base64.b64decode(single, validate=True)))
    for item in data.get("files") or []:
        files.append((item.get("filename"), base64.b64decode(item["base64"], validate=True)))
    return str(data.get("instruction", "")), files, data.get("model"), fmt


def safe_name(filename, ext, taken):
    """Sanitised, unique, extension-correct file name for a stored upload (never a path)."""
    base = os.path.basename(str(filename or "").replace("\\", "/"))
    stem = re.sub(r"[^\w .()-]", "_", os.path.splitext(base)[0]).strip(" .")[:60] or "file"
    name, n = stem + ext, 2
    while name.lower() in taken:
        name, n = f"{stem}_{n}{ext}", n + 1
    taken.add(name.lower())
    return name


class Handler(BaseHTTPRequestHandler):
    server_version = "docx-agent/0.2"

    def log_message(self, fmt, *args):  # no headers/bodies in logs
        sys.stderr.write("%s %s\n" % (self.command, self.path.split("?")[0]))

    def reply(self, code, obj=None, raw=None, ctype="application/json", headers=None):
        data = raw if raw is not None else json.dumps(obj, indent=1).encode()
        self.send_response(code)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def authed(self):
        if not CFG["token"] and CFG["allow_no_auth"]:
            return True
        got = self.headers.get("authorization", "")
        if CFG["token"] and hmac.compare_digest(got.encode(), f"Bearer {CFG['token']}".encode()):
            return True
        self.reply(401, {"error": "unauthorized"})
        return False

    def do_POST(self):
        if self.path != "/jobs" or not self.authed():
            return None if self.path == "/jobs" else self.reply(404, {"error": "not found"})
        try:
            n = int(self.headers.get("content-length") or 0)
        except ValueError:
            return self.reply(400, {"error": "invalid content-length"})
        if n <= 0 or n > CFG["max_total"] * 4 // 3 + 65536:
            return self.reply(413, {"error": "missing or too large body"})
        try:
            instruction, uploads, model, fmt = parse_upload(
                self.headers.get("content-type", ""), self.rfile.read(n))
        except Exception as e:
            return self.reply(400, {"error": f"bad request: {type(e).__name__}"})
        if not instruction.strip() or len(instruction) > 20000:
            return self.reply(400, {"error": "instruction required (max 20000 chars)"})
        if model is not None and not re.fullmatch(r"[\w.:/-]{1,100}", str(model)):
            return self.reply(400, {"error": "bad model name"})
        if fmt is not None:
            fmt = str(fmt).lstrip(".").lower()
            if fmt not in FORMATS:
                return self.reply(400, {"error": f"unsupported format {fmt!r} (use {', '.join(sorted(FORMATS))})"})
        uploads = [(fn, data) for fn, data in uploads if data]
        if len(uploads) > CFG["max_files"]:
            return self.reply(400, {"error": f"too many files (max {CFG['max_files']})"})
        if any(len(data) > CFG["max_upload"] for _, data in uploads):
            return self.reply(413, {"error": "document too large"})
        if sum(len(data) for _, data in uploads) > CFG["max_total"]:
            return self.reply(413, {"error": "uploads too large in total"})
        jid = uuid.uuid4().hex
        d = tempfile.mkdtemp(prefix=f"job-{jid[:8]}-", dir=CFG["data"])
        os.chmod(d, 0o755 if os.geteuid() == 0 else 0o700)
        in_dir, out_dir = os.path.join(d, "in"), os.path.join(d, "out")
        os.makedirs(in_dir); os.makedirs(out_dir)
        stored_files = []
        if uploads:
            if fmt is None and uploads[0][0]:
                ext = os.path.splitext(uploads[0][0])[1].lstrip(".").lower()
                if ext in FORMATS:
                    fmt = ext
            for i, (filename, data) in enumerate(uploads):
                tmp_in = os.path.join(in_dir, f"upload{i}.tmp")
                with open(tmp_in, "wb") as f:
                    f.write(data)
                if fmt is None:
                    fmt = sandbox_run.detect_ooxml_format(tmp_in) or "docx"
                ext = FORMATS[fmt]["ext"]
                taken = {f["stored"].lower() for f in stored_files} | {"input" + ext}
                shown = safe_name(filename, ext, {f["name"].lower() for f in stored_files})
                stored = "input" + ext if i == 0 else safe_name(filename, ext, taken)
                in_path = os.path.join(in_dir, stored)
                os.replace(tmp_in, in_path)
                probs = sandbox_run.validate_ooxml(in_path, expected_ext=ext)
                if probs:
                    shutil.rmtree(d, ignore_errors=True)
                    label = f" {shown!r}" if len(uploads) > 1 else ""
                    return self.reply(400, {"error": f"invalid {fmt}{label}: {probs}"})
                stored_files.append({"name": shown, "stored": stored})
        else:
            fmt = fmt or "docx"
        job = {"id": jid, "dir": d, "in": in_dir, "out": out_dir, "format": fmt,
               "created": time.time(), "status": "queued", "steps": [], "has_input": bool(uploads), "files": stored_files,
               "instruction": instruction, "model": model, "usage": {}}
        with LOCK:
            JOBS[jid] = job
        threading.Thread(target=run_job, args=(job,), daemon=True).start()
        self.reply(202, {"id": jid, "status": "queued", "format": fmt})

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            ui_path = os.path.join(HERE, "ui", "index.html")
            if not os.path.isfile(ui_path):
                return self.reply(404, {"error": "ui not found"})
            with open(ui_path, "rb") as f:
                return self.reply(200, raw=f.read(), ctype="text/html; charset=utf-8")
        if path == "/healthz":
            return self.reply(200, {"ok": True, "provider": CFG["provider"], "max_steps": CFG["max_steps"],
                                    "formats": sorted(FORMATS),
                                    "auth_required": bool(CFG["token"] or not CFG["allow_no_auth"])})
        m = re.fullmatch(r"/jobs/([0-9a-f]{32})(/result)?", path)
        if not m:
            return self.reply(404, {"error": "not found"})
        if not self.authed():
            return
        with LOCK:
            job = JOBS.get(m.group(1))
            if not job:
                return self.reply(404, {"error": "no such job"})
            spec = FORMATS[job["format"]]
            if m.group(2):
                if job["status"] != "done":
                    return self.reply(409, {"error": f"job is {job['status']}"})
                with open(os.path.join(job["out"], "output" + spec["ext"]), "rb") as f:
                    raw = f.read()
                payload = None
            else:
                raw = None
                payload = json.dumps(
                    {k: job.get(k) for k in ("id", "format", "status", "model", "usage", "error", "summary", "steps")}
                    | {"has_input": job["has_input"], "input_files": [f["name"] for f in job.get("files", [])], "age_s": int(time.time() - job["created"])},
                    indent=1,
                ).encode()
        if raw is not None:
            return self.reply(200, raw=raw, ctype=spec["mime"],
                              headers={"content-disposition": f'attachment; filename="output{spec["ext"]}"'})
        self.reply(200, raw=payload)


def main():
    if not CFG["token"] and not CFG["allow_no_auth"]:
        sys.exit("API_TOKEN must be set (or set ALLOW_NO_AUTH=1 for localhost-only dev)")
    threading.Thread(target=janitor, daemon=True).start()
    port = int(os.environ.get("PORT", "8000"))
    host = os.environ.get("HOST") or ("127.0.0.1" if (not CFG["token"] and CFG["allow_no_auth"]) else "0.0.0.0")
    auth_mode = "token" if CFG["token"] else "no-auth (localhost only)"
    print(f"docx agent on {host}:{port}, provider={CFG['provider']}, auth={auth_mode}, max_steps={CFG['max_steps']}",
          flush=True)
    ThreadingHTTPServer((host, port), Handler).serve_forever()


if __name__ == "__main__":
    main()
