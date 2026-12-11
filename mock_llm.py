"""Scripted LLM for offline tests (LLM_PROVIDER=mock).

Finds the scenario in tests/scenarios/*.json whose instruction equals the job instruction and replays
tests/scenarios/mock/<id>.py: each '# --- step' section is one run_python call, then a final answer.
MOCK_DELAY (seconds) makes every turn slow, to test scheduling, deadlines and crash recovery.
MOCK_LOG (file path) appends one line per served turn, so tests can count paid-for LLM calls.
"""
import glob, json, os, time

HERE = os.path.dirname(os.path.abspath(__file__))
SCEN = os.path.join(HERE, "tests", "scenarios")


class MockLLM:
    model = "mock"
    resumable = True

    def __init__(self, system, user, instruction):
        assert "<document>" in user and "</document>" in user, "document data must be delimited"
        self.final = None
        self.usage, self.steps, self.i = {"input_tokens": 0, "output_tokens": 0}, None, 0
        for f in glob.glob(os.path.join(SCEN, "*.json")):
            with open(f) as fh:
                s = json.load(fh)
            script = os.path.join(SCEN, "mock", s["id"] + ".py")
            if s["instruction"] == instruction and os.path.isfile(script):
                with open(script) as fh:
                    text = fh.read()
                self.steps = [c.strip() for c in text.split("# --- step")]
                self.final = next((ln[8:].strip() for ln in text.splitlines() if ln.startswith("# FINAL:")), None)
        if self.steps is None:
            raise RuntimeError("mock provider has no canned solution for this instruction")
        self.usage["input_tokens"] = len(system + user) // 4

    def next(self, timeout=None):
        delay = float(os.environ.get("MOCK_DELAY", "0"))
        if delay:
            time.sleep(min(delay, timeout) if timeout else delay)
            if timeout and delay > timeout:
                raise TimeoutError("mock LLM call exceeded its timeout")
        if os.environ.get("MOCK_LOG"):
            with open(os.environ["MOCK_LOG"], "a") as f:
                f.write(f"turn {self.i + 1}\n")
        self.i += 1
        if self.i <= len(self.steps):
            code = self.steps[self.i - 1]
            self.usage["output_tokens"] += len(code) // 4
            return f"(mock) running step {self.i}", [(f"call{self.i}", code)]
        return self.final or "(mock) done: output.docx written.", []

    def results(self, results, note=None):
        for _, text in results:
            self.usage["input_tokens"] += len(text) // 4

    def state(self):
        return {"i": self.i, "usage": self.usage}

    def load_state(self, state):
        self.i, self.usage = state["i"], state["usage"]

    def close(self):
        pass
