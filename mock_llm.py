"""Scripted LLM for offline tests (LLM_PROVIDER=mock).

Finds the scenario in tests/scenarios/*.json whose instruction equals the job instruction and replays
tests/scenarios/mock/<id>.py: each '# --- step' section is one run_python call, then a final answer.
"""
import glob, json, os

HERE = os.path.dirname(os.path.abspath(__file__))
SCEN = os.path.join(HERE, "tests", "scenarios")


class MockLLM:
    model = "mock"

    def __init__(self, system, user, instruction):
        assert "<document>" in user and "</document>" in user, "document data must be delimited"
        self.final = None
        self.usage, self.steps, self.i = {"input_tokens": 0, "output_tokens": 0}, None, 0
        for f in glob.glob(os.path.join(SCEN, "*.json")):
            s = json.load(open(f))
            script = os.path.join(SCEN, "mock", s["id"] + ".py")
            if s["instruction"] == instruction and os.path.isfile(script):
                text = open(script).read()
                self.steps = [c.strip() for c in text.split("# --- step")]
                self.final = next((l[8:].strip() for l in text.splitlines() if l.startswith("# FINAL:")), None)
        if self.steps is None:
            raise RuntimeError("mock provider has no canned solution for this instruction")
        self.usage["input_tokens"] = len(system + user) // 4

    def next(self):
        self.i += 1
        if self.i <= len(self.steps):
            code = self.steps[self.i - 1]
            self.usage["output_tokens"] += len(code) // 4
            return f"(mock) running step {self.i}", [(f"call{self.i}", code)]
        return self.final or "(mock) done: output.docx written.", []

    def results(self, results, note=None):
        for _, text in results:
            self.usage["input_tokens"] += len(text) // 4
