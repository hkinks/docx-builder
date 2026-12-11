#!/usr/bin/env python3
"""Run tests/scenarios/*.json through the REST API, check outputs, write results/report.md + report.json.

  python tests/run_scenarios.py --url http://127.0.0.1:8000 --models haiku,sonnet [--only id1,id2]

--models is an escalation list: a scenario is retried with the next model only if the previous failed.
With LLM_PROVIDER=mock on the server, scenarios without a canned solution are skipped.
"""
import argparse, glob, io, json, os, sys, tempfile, time, urllib.error, urllib.request, uuid, zipfile
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import docx, openpyxl
import checks, fixtures


def call(url, token, method="GET", body=None, ctype=None):
    req = urllib.request.Request(url, data=body, method=method, headers={"authorization": f"Bearer {token}",
                                                                          **({"content-type": ctype} if ctype else {})})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def multipart(fields, file_bytes, filename="input.docx", extra_files=()):
    """extra_files: [(filename, bytes)] sent as further `file` parts (first file is the main one)."""
    b = uuid.uuid4().hex
    parts = [f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in fields.items()]
    for fn, data in [(filename, file_bytes), *extra_files]:
        parts.append(f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="{fn}"\r\n'
                     f'Content-Type: application/octet-stream\r\n\r\n'.encode() + data + b"\r\n")
    return b"".join(parts) + f"--{b}--\r\n".encode(), f"multipart/form-data; boundary={b}"


def _macro_xlsx_bytes():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "<Types>macroEnabled</Types>")
        z.writestr("xl/workbook.xml", "<workbook/>")
        z.writestr("xl/vbaProject.bin", b"evil")
    return buf.getvalue()


def run_one(a, s, model, data, extra=()):
    fmt = s.get("format", "docx")
    fields = {"instruction": s["instruction"], **({"format": fmt} if fmt != "docx" else {}),
              **({"model": model} if model else {})}
    if data is None:
        body, ctype = json.dumps(fields).encode(), "application/json"
    else:
        filename = f"{s['inputs'][0]}.docx" if s.get("inputs") else f"input.{fmt}"
        body, ctype = multipart(fields, data, filename=filename, extra_files=extra)
    t0 = time.time()
    code, resp = call(a.url + "/jobs", a.token, "POST", body, ctype)
    if s.get("expect_http"):
        ok = code == s["expect_http"]
        return {"model": model, "status": f"http {code}", "ok": ok, "seconds": round(time.time() - t0, 1),
                "checks": [{"check": {"type": "http", "expected": s["expect_http"]}, "ok": ok, "detail": resp[:200].decode()}]}
    if code != 202:
        return {"model": model, "status": f"http {code}", "ok": False, "checks": [], "error": resp[:300].decode()}
    jid = json.loads(resp)["id"]
    while True:
        job = json.loads(call(f"{a.url}/jobs/{jid}", a.token)[1])
        if job["status"] in ("done", "failed") or time.time() - t0 > a.job_timeout:
            break
        time.sleep(1)
    doc = None
    if job["status"] == "done":
        code, raw = call(f"{a.url}/jobs/{jid}/result", a.token)
        doc = openpyxl.load_workbook(io.BytesIO(raw), data_only=False) if fmt == "xlsx" else docx.Document(io.BytesIO(raw))
        os.makedirs(os.path.join(a.out, "outputs"), exist_ok=True)
        open(os.path.join(a.out, "outputs", f"{s['id']}-{model or 'default'}.{fmt}"), "wb").write(raw)
    res = checks.run_checks(s["checks"], doc, job)
    return {"model": job.get("model") or model, "status": job["status"], "error": job.get("error"),
            "ok": all(c["ok"] for c in res), "steps": len(job["steps"]),
            "sandbox_runs": sum(len(x.get("runs", [])) for x in job["steps"]),
            "usage": job.get("usage"), "seconds": round(time.time() - t0, 1), "checks": res, "job_log": job["steps"]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8000")
    ap.add_argument("--token", default=os.environ.get("API_TOKEN", ""))
    ap.add_argument("--models", default="haiku", help="escalation list, e.g. haiku,sonnet")
    ap.add_argument("--only", default="")
    ap.add_argument("--out", default="results")
    ap.add_argument("--job-timeout", type=int, default=900)
    ap.add_argument("--huge-mb", type=int, default=21)
    a = ap.parse_args()
    health = json.loads(urllib.request.urlopen(a.url + "/healthz").read())
    provider = health["provider"]
    models = [None] if provider == "mock" else [m for m in a.models.split(",") if m]
    fx = fixtures.build(tempfile.mkdtemp())
    scen = [json.load(open(f)) for f in sorted(glob.glob(os.path.join(HERE, "scenarios", "*.json")))]
    if a.only:
        scen = [s for s in scen if s["id"] in a.only.split(",")]
    os.makedirs(a.out, exist_ok=True)
    report = []
    for s in scen:
        names = s.get("inputs")          # several files: the first is the main one, filenames are "<fixture>.docx"
        inp = names[0] if names else s.get("input")
        extra = [(f"{n}.docx", open(fx[n], "rb").read()) for n in (names or [])[1:]]
        data = (None if not inp else b"this is not a zip file" * 10 if inp == "@garbage"
                else _macro_xlsx_bytes() if inp == "@macro_xlsx"
                else os.urandom(a.huge_mb << 20) if inp == "@huge" else open(fx[inp], "rb").read())
        has_mock = os.path.isfile(os.path.join(HERE, "scenarios", "mock", s["id"] + ".py"))
        if provider == "mock" and not has_mock and not s.get("expect_http"):
            report.append({"id": s["id"], "category": s["category"], "result": "skipped (no canned mock)", "attempts": []})
            continue
        attempts = []
        for m in models:
            r = run_one(a, s, m, data, extra)
            attempts.append(r)
            print(f"{s['id']:<28} {str(r['model']):<18} {r['status']:<8} {'PASS' if r['ok'] else 'FAIL'} "
                  f"steps={r.get('steps', '-')} {r.get('seconds', '-')}s", flush=True)
            if r["ok"]:
                break
        report.append({"id": s["id"], "category": s["category"], "result": "pass" if attempts[-1]["ok"] else "fail",
                       "passed_with": attempts[-1]["model"] if attempts[-1]["ok"] else None, "attempts": attempts})
    json.dump({"provider": provider, "models": a.models, "results": report}, open(os.path.join(a.out, "report.json"), "w"),
              indent=1, default=str)
    lines = [f"# Scenario report ({provider}, models {a.models if provider != 'mock' else 'mock'})", "",
             "| Scenario | Category | Result | Model | LLM steps | Sandbox runs | Tokens in/out | Seconds | Failed checks |",
             "|---|---|---|---|---|---|---|---|---|"]
    for r in report:
        last = r["attempts"][-1] if r["attempts"] else {}
        u = last.get("usage") or {}
        failed = "; ".join(c["detail"] for c in last.get("checks", []) if not c["ok"])[:200]
        lines.append(f"| {r['id']} | {r['category']} | {r['result']} | {last.get('model') or '-'} | {last.get('steps', '-')} "
                     f"| {last.get('sandbox_runs', '-')} | {u.get('input_tokens', '-')}/{u.get('output_tokens', '-')} "
                     f"| {last.get('seconds', '-')} | {failed or (last.get('error') or '')} |")
    n_pass = sum(r["result"] == "pass" for r in report)
    n_skip = sum(r["result"].startswith("skipped") for r in report)
    lines += ["", f"{n_pass} passed, {len(report) - n_pass - n_skip} failed, {n_skip} skipped, of {len(report)}"]
    open(os.path.join(a.out, "report.md"), "w").write("\n".join(lines) + "\n")
    print(lines[-1])
    sys.exit(0 if n_pass + n_skip == len(report) else 1)


if __name__ == "__main__":
    main()
