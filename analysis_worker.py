"""
analysis_worker.py — posrednik za gumbe na strani "AI Analysis"

Run it by hand on the PC (the user's choice) and leave the window open:

    python analysis_worker.py

It logs in as the admin (asks for the password once), then asks the server every
minute whether a button was pressed (POST /api/analyses/worker/claim). For a job
it writes the platform's data to a folder of its own, runs Claude Code headless
there (`claude -p`, the user's own Claude subscription, the same login as in VS
Code) with only the Read, WebSearch and WebFetch tools and the answer's JSON
schema, and sends the answer back. Ctrl+C stops it.

Settings (environment): OGM_URL (default the live site), OGM_USER (default
Admin), OGM_SESSION (instead of the password: a session token from
`auth.py token Admin 720` on the server, e.g. read over ssh; never printed), CLAUDE_BIN (default: the newest Claude Code from the VS Code extension,
else `claude` on PATH), OGM_CLAUDE_MODEL (default: Claude Code's own),
OGM_WORK_DIR (default %LOCALAPPDATA%\\ogm_analyses).
"""
import getpass
import glob
import http.cookiejar
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
import urllib.error
import urllib.request

URL = os.environ.get("OGM_URL", "https://dashboard.theboringmillion.com").rstrip("/")
USER = os.environ.get("OGM_USER", "Admin")
POLL_S = 60
CLAUDE_TIMEOUT_S = 40 * 60     # one Claude Code call (a part of the job)
PARALLEL = 2                   # parts run side by side
RETRIES = 1                    # a failed part is tried once more
TOOLS = "Read,WebSearch,WebFetch"
WORK_DIR = os.environ.get("OGM_WORK_DIR") or os.path.join(
    os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "ogm_analyses")
UA = "OGM-analysis-worker/1"


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def find_claude() -> str | None:
    env = os.environ.get("CLAUDE_BIN")
    if env:
        return env if os.path.exists(env) else None
    home = os.path.expanduser("~")
    pattern = os.path.join(home, ".vscode", "extensions", "anthropic.claude-code-*", "resources", "native-binary",
                           "claude.exe" if os.name == "nt" else "claude")

    def version(p: str) -> tuple:
        m = re.search(r"claude-code-(\d+(?:\.\d+)*)", p)
        return tuple(int(x) for x in m.group(1).split(".")) if m else ()

    found = sorted(glob.glob(pattern), key=version)
    return found[-1] if found else shutil.which("claude")


class Server:
    def __init__(self, base: str, session: str | None = None):
        self.base = base
        self.session = session
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    def call(self, path: str, body: dict | None = None, timeout: float = 60) -> tuple[int, dict]:
        data = json.dumps(body or {}).encode()
        headers = {"Content-Type": "application/json", "User-Agent": UA}
        if self.session:
            headers["Cookie"] = f"ogm_session={self.session}"
        req = urllib.request.Request(self.base + path, data=data, method="POST", headers=headers)
        try:
            with self.opener.open(req, timeout=timeout) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read() or b"{}")
            except ValueError:
                return e.code, {}

    def login(self, user: str, password: str) -> str | None:
        code, d = self.call("/auth/login", {"username": user, "password": password})
        return None if code == 200 else (d.get("detail") or f"HTTP {code}")

    def logout(self) -> None:
        try:
            self.call("/auth/logout", timeout=10)
        except OSError:
            pass


def run_claude(claude: str, job: dict, name: str | None = None) -> tuple[dict | None, dict, str | None]:
    """(answer, meta, error) of one Claude Code call: job has input, prompt, schema
    and id; name is its own folder inside the job's."""
    folder = os.path.join(WORK_DIR, f"job_{job['id']}", name) if name else os.path.join(WORK_DIR, f"job_{job['id']}")
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "input.json"), "w", encoding="utf-8") as f:
        json.dump(job["input"], f, ensure_ascii=False, indent=1)
    cmd = [claude, "-p", job["prompt"], "--tools", TOOLS, "--allowedTools", TOOLS, "--permission-mode", "dontAsk",
           "--output-format", "json", "--no-session-persistence", "--strict-mcp-config",
           "--json-schema", json.dumps(job["schema"])]
    if os.environ.get("OGM_CLAUDE_MODEL"):
        cmd += ["--model", os.environ["OGM_CLAUDE_MODEL"]]
    started = time.time()
    try:
        p = subprocess.run(cmd, cwd=folder, capture_output=True, text=True, encoding="utf-8",
                           timeout=CLAUDE_TIMEOUT_S, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return None, {}, f"Claude Code se ni končal v {CLAUDE_TIMEOUT_S // 60} minutah."
    except OSError as e:
        return None, {}, f"Claude Code se ni zagnal: {e}"
    meta = {"duration_s": round(time.time() - started), "host": platform.node()}
    with open(os.path.join(folder, "claude_output.json"), "w", encoding="utf-8") as f:
        f.write(p.stdout or "")
    try:
        out = json.loads(p.stdout)
    except ValueError:
        tail = (p.stderr or p.stdout or "").strip()[-400:]
        return None, meta, f"Claude Code ni vrnil JSON (izhod {p.returncode}): {tail}"
    meta.update(turns=out.get("num_turns"), cost_usd=out.get("total_cost_usd"),
                model=",".join((out.get("modelUsage") or {}).keys()) or None)
    if out.get("is_error") or out.get("subtype") != "success":
        return None, meta, f"Claude Code je končal z napako: {out.get('subtype')} {str(out.get('result'))[:300]}"
    answer = out.get("structured_output")
    if not isinstance(answer, dict):
        try:
            answer = json.loads(out.get("result") or "")
        except ValueError:
            return None, meta, "Claude Code ni vrnil odgovora v predpisani obliki."
    return answer, meta, None


def join_answers(answers: list[dict]) -> dict:
    """The parts' answers as one: lists joined, other fields from the first that has them."""
    out: dict = {}
    for a in answers:
        for k, v in a.items():
            if isinstance(v, list):
                out.setdefault(k, []).extend(v)
            else:
                out.setdefault(k, v)
    return out


def run_job(claude: str, job: dict) -> tuple[dict | None, dict, str | None]:
    """(answer, meta, error) of a whole job: its parts (PARALLEL at a time, each
    tried RETRIES more times), then the final call over their joined answers."""
    parts = job.get("parts") or [{"input": job["input"], "prompt": job["prompt"], "schema": job["schema"]}]
    started = time.time()
    metas: list[dict] = []

    def one(k: int, part: dict) -> tuple[dict | None, str | None]:
        err = None
        for attempt in range(RETRIES + 1):
            ans, meta, err = run_claude(claude, {"id": job["id"], **part}, f"part_{k + 1}" if len(parts) > 1 else None)
            metas.append(meta)
            if not err:
                if len(parts) > 1:
                    log(f"  del {k + 1}/{len(parts)} končan ({meta.get('duration_s')} s)")
                return ans, None
            log(f"  del {k + 1}/{len(parts)}: {err}" + (" — poskusim znova" if attempt < RETRIES else ""))
        return None, err

    with ThreadPoolExecutor(max_workers=PARALLEL) as pool:
        results = list(pool.map(lambda kp: one(*kp), enumerate(parts)))
    errors = [e for _, e in results if e]
    if errors:
        return None, _meta(metas, started), f"{len(errors)} od {len(parts)} delov ni uspelo: {errors[0]}"
    answer = join_answers([a for a, _ in results])
    final = job.get("final")
    if final:
        fin, meta, err = None, {}, None
        for attempt in range(RETRIES + 1):
            fin, meta, err = run_claude(claude, {"id": job["id"], "input": {"stocks": answer.get("stocks") or []},
                                                 "prompt": final["prompt"], "schema": final["schema"]}, "final")
            metas.append(meta)
            if not err:
                break
            log(f"  zaključni korak: {err}" + (" — poskusim znova" if attempt < RETRIES else ""))
        if err:
            return None, _meta(metas, started), f"Zaključni korak ni uspel: {err}"
        answer.update(fin)
    return answer, _meta(metas, started), None


def _meta(metas: list[dict], started: float) -> dict:
    models = sorted({m for x in metas for m in (x.get("model") or "").split(",") if m})
    return {"duration_s": round(time.time() - started), "host": platform.node(),
            "turns": sum(x.get("turns") or 0 for x in metas) or None,
            "cost_usd": round(sum(x.get("cost_usd") or 0 for x in metas), 4) or None,
            "model": ",".join(models) or None}


def main() -> int:
    claude = find_claude()
    if not claude:
        print("Claude Code ni najden. Nastavi CLAUDE_BIN na pot do claude.exe.")
        return 1
    log(f"Claude Code: {claude}")
    log(f"Strežnik: {URL}")
    session = (os.environ.get("OGM_SESSION") or "").strip() or None
    srv = Server(URL, session)
    if not session:                       # with a session token the first claim tells whether it is valid
        password = os.environ.get("OGM_PASSWORD") or getpass.getpass(f"Geslo za {USER}: ")
        err = srv.login(USER, password)
        password = None
        if err:
            print(f"Prijava ni uspela: {err}")
            return 1
    log("Prijavljen. Čakam na gumbe na strani AI Analysis (Ctrl+C za konec).")
    host = platform.node()
    try:
        while True:
            try:
                code, d = srv.call("/api/analyses/worker/claim", {"host": host})
            except OSError as e:
                log(f"Strežnik ni dosegljiv ({e}); poskusim znova čez minuto.")
                time.sleep(POLL_S)
                continue
            if code == 401:
                log("Seja je potekla. Zaženi posrednika znova.")
                return 1
            if code != 200:
                log(f"Strežnik je vrnil HTTP {code}: {d.get('detail')}")
                time.sleep(POLL_S)
                continue
            job = d.get("job")
            if not job:
                time.sleep(POLL_S)
                continue
            n_parts = len(job.get("parts") or [1])
            log(f"Naloga {job['id']} ({job['kind']}): zaganjam Claude Code"
                + (f" v {n_parts} delih, {PARALLEL} hkrati …" if n_parts > 1 else " …"))
            answer, meta, err = run_job(claude, job)
            if err:
                log(f"Naloga {job['id']} ni uspela: {err}")
                srv.call(f"/api/analyses/worker/{job['id']}/fail", {"error": err})
                continue
            code, d = srv.call(f"/api/analyses/worker/{job['id']}/result", {"output": answer, "meta": meta}, timeout=120)
            if code == 200:
                log(f"Naloga {job['id']} končana v {meta.get('duration_s')} s: poročilo {d.get('report_id')}.")
            else:
                log(f"Strežnik je zavrnil rezultat naloge {job['id']}: {d.get('detail')}")
    except KeyboardInterrupt:
        log("Konec.")
        return 0
    finally:
        srv.logout()


if __name__ == "__main__":
    sys.exit(main())
