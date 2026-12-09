#!/usr/bin/env python3
"""Fake Anthropic Messages + OpenAI chat-completions endpoint for testing the provider adapters offline.

Turn 1 answers with a run_python tool call that writes a small document, turn 2 ends the turn.
python tests/fake_llm_api.py 8099   then  ANTHROPIC_BASE_URL=http://127.0.0.1:8099 or LLM_BASE_URL=http://127.0.0.1:8099/v1
"""
import json, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CODE = "import docx\nd = docx.Document()\nd.add_heading('Fake LLM', 1)\nd.save(OUTPUT_DOCX)\nprint('ok')"


class H(BaseHTTPRequestHandler):
    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["content-length"])))
        tool_turn = not any(m["role"] in ("tool",) or (isinstance(m.get("content"), list) and any(
            b.get("type") == "tool_result" for b in m["content"])) for m in req["messages"])
        if self.path == "/v1/messages":
            assert self.headers["x-api-key"] and self.headers["anthropic-version"] == "2023-06-01"
            content = ([{"type": "text", "text": "Writing it."},
                        {"type": "tool_use", "id": "toolu_1", "name": "run_python", "input": {"code": CODE}}]
                       if tool_turn else [{"type": "text", "text": "Done."}])
            out = {"content": content, "stop_reason": "tool_use" if tool_turn else "end_turn",
                   "usage": {"input_tokens": 1000, "output_tokens": 50}}
        else:
            msg = ({"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {
                "name": "run_python", "arguments": json.dumps({"code": CODE})}}]}
                   if tool_turn else {"role": "assistant", "content": "Done."})
            out = {"choices": [{"message": msg}], "usage": {"prompt_tokens": 900, "completion_tokens": 40}}
        data = json.dumps(out).encode()
        self.send_response(200); self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data))); self.end_headers(); self.wfile.write(data)


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
