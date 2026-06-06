import argparse
import difflib
import html
import json
import shlex
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from urllib.parse import parse_qs, urlencode, urlparse


DEFAULT_CONFIG = "config.json"


@dataclass
class CommandResult:
    cmd: str
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False


class RunLogger:
    def __init__(self, logs_dir, task_name):
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.run_dir = Path(logs_dir) / f"{ts}-{slug(task_name)}"
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.index = 0

    def command(self, label, result, cwd=None):
        self.index += 1
        path = self.run_dir / f"{self.index:02d}-{slug(label)}.log"
        path.write_text(
            "\n".join(
                [
                    f"$ {result.cmd}",
                    f"cwd: {cwd or ''}",
                    f"exit_code: {result.returncode}",
                    f"timed_out: {result.timed_out}",
                    "",
                    "stdout:",
                    result.stdout,
                    "",
                    "stderr:",
                    result.stderr,
                ]
            ),
            encoding="utf-8",
        )

    def text(self, label, content):
        path = self.run_dir / f"{slug(label)}.txt"
        path.write_text(content, encoding="utf-8")
        return path

    def summary(self, data):
        path = self.run_dir / "summary.json"
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return path


def slug(value):
    text = str(value or "default")
    safe = []
    for ch in text:
        if ch.isalnum() or ch in ("-", "_", "."):
            safe.append(ch)
        else:
            safe.append("-")
    result = "".join(safe).strip("-")
    return result or "default"


def run(cmd, cwd=None, timeout=None):
    shell = isinstance(cmd, str)
    command = cmd if shell else [str(part) for part in cmd]
    cmd_text = cmd if shell else shlex.join(command)
    try:
        r = subprocess.run(
            command,
            shell=shell,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
        return CommandResult(cmd_text, r.returncode, r.stdout, r.stderr)
    except subprocess.TimeoutExpired as exc:
        return CommandResult(
            cmd_text,
            124,
            normalize_output(exc.stdout),
            normalize_output(exc.stderr),
            timed_out=True,
        )


def normalize_output(value):
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode(errors="replace")
    return str(value)


def load_config(path):
    with Path(path).open(encoding="utf-8") as f:
        return json.load(f)


def resolve_local_path(config_dir, value):
    path = Path(value)
    if path.is_absolute():
        return path
    return config_dir / path


def remote_path(remote_dir, value):
    path = PurePosixPath(str(value))
    if path.is_absolute():
        return path
    return PurePosixPath(str(remote_dir)) / path


def quote_remote(value):
    return shlex.quote(str(value))


def select_tasks(config, task_name=None, run_all=False):
    tasks = config.get("tasks") or []
    base = {k: v for k, v in config.items() if k != "tasks"}

    if task_name:
        for task in tasks:
            if task.get("name") == task_name:
                return [{**base, **task}]
        raise SystemExit(f"Task not found: {task_name}")

    if run_all or ("repo" not in base and tasks):
        return [{**base, **task} for task in tasks]

    return [base]


def list_tasks(config):
    tasks = config.get("tasks") or []
    if not tasks:
        print(config.get("name", "default"))
        return
    for task in tasks:
        print(task.get("name", "unnamed"))


def required(task, key):
    if key not in task or task[key] in ("", None):
        raise ValueError(f"missing required config field: {key}")
    return task[key]


def compile_and_upload(task, config_dir, logger, say, workdir):
    name = task.get("name", "default")
    repo = required(task, "repo")
    commit = task.get("commit", "main")
    build_cmd = required(task, "build_cmd")
    binary = required(task, "binary")
    board = required(task, "board")
    remote_dir = required(task, "remote_dir")
    compile_timeout = int(task.get("compile_timeout", 60))

    src = workdir / "src"

    say(f"[{name}] clone {repo}")
    r = run(["git", "clone", repo, "src"], cwd=workdir)
    logger.command("clone", r, workdir)
    if r.returncode != 0:
        return None, fail_summary("clone", r, logger)

    say(f"[{name}] checkout {commit}")
    r = run(["git", "checkout", commit], cwd=src)
    logger.command("checkout", r, src)
    if r.returncode != 0:
        return None, fail_summary("checkout", r, logger)

    say(f"[{name}] build")
    r = run(build_cmd, cwd=src, timeout=compile_timeout)
    logger.command("build", r, src)
    if r.returncode != 0:
        return None, fail_summary("compile", r, logger)

    binary_path = src / binary
    if not binary_path.exists():
        result = CommandResult("check binary", 1, "", f"binary not found: {binary_path}")
        logger.command("check-binary", result, src)
        return None, fail_summary("binary", result, logger)

    say(f"[{name}] prepare board directory")
    mkdir_cmd = f"mkdir -p {quote_remote(remote_dir)} {quote_remote(PurePosixPath(str(remote_dir)) / 'inputs')}"
    r = run(["ssh", board, mkdir_cmd])
    logger.command("remote-mkdir", r)
    if r.returncode != 0:
        return None, fail_summary("remote_mkdir", r, logger)

    say(f"[{name}] upload binary")
    remote_binary = remote_path(remote_dir, binary)
    remote_binary_parent = PurePosixPath(str(remote_binary)).parent
    r = run(["ssh", board, f"mkdir -p {quote_remote(remote_binary_parent)}"])
    logger.command("remote-binary-dir", r)
    if r.returncode != 0:
        return None, fail_summary("remote_binary_dir", r, logger)

    r = run(["scp", str(binary_path), f"{board}:{remote_binary}"])
    logger.command("upload-binary", r)
    if r.returncode != 0:
        return None, fail_summary("upload", r, logger)

    upload_extra_files(task, config_dir, board, remote_dir, logger, say)

    return {
        "src": src,
        "binary_path": binary_path,
        "remote_binary": remote_binary,
        "workdir": workdir,
    }, None


def upload_extra_files(task, config_dir, board, remote_dir, logger, say):
    for item in task.get("upload_files", []):
        if isinstance(item, str):
            local = resolve_local_path(config_dir, item)
            remote = remote_path(remote_dir, local.name)
        else:
            local = resolve_local_path(config_dir, item["local"])
            remote = remote_path(remote_dir, item.get("remote", local.name))

        parent = PurePosixPath(str(remote)).parent
        r = run(["ssh", board, f"mkdir -p {quote_remote(parent)}"])
        logger.command(f"mkdir-upload-{local.name}", r)
        if r.returncode != 0:
            raise RuntimeError(f"failed to create remote upload directory: {remote}")

        say(f"[{task.get('name', 'default')}] upload file {local}")
        r = run(["scp", "-r", str(local), f"{board}:{remote}"])
        logger.command(f"upload-{local.name}", r)
        if r.returncode != 0:
            raise RuntimeError(f"failed to upload file: {local}")


def fail_summary(stage, result, logger):
    summary = {
        "ok": False,
        "stage": stage,
        "exit_code": result.returncode,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "log_dir": str(logger.run_dir),
    }
    logger.summary(summary)
    return summary


def load_expected(case, config_dir):
    if "expected_stdout_file" in case:
        return resolve_local_path(config_dir, case["expected_stdout_file"]).read_text(encoding="utf-8")
    if "expected_file" in case:
        return resolve_local_path(config_dir, case["expected_file"]).read_text(encoding="utf-8")
    if "expected_stdout" in case:
        return str(case["expected_stdout"])
    if "expected" in case:
        return str(case["expected"])
    return None


def output_matches(actual, expected, mode):
    if expected is None:
        return True
    if mode == "strip":
        return actual.strip() == expected.strip()
    if mode == "lines":
        return [line.rstrip() for line in actual.splitlines()] == [
            line.rstrip() for line in expected.splitlines()
        ]
    return actual == expected


def make_input_file(case, config_dir, temp_dir):
    name = slug(case.get("name", "default"))
    if "input_file" in case:
        return resolve_local_path(config_dir, case["input_file"])
    if "stdin" in case:
        path = temp_dir / f"{name}.stdin"
        path.write_text(str(case["stdin"]), encoding="utf-8")
        return path
    return None


def upload_case_input(case, config_dir, temp_dir, board, remote_dir, logger):
    input_path = make_input_file(case, config_dir, temp_dir)
    if input_path is None:
        return None

    remote_inputs = PurePosixPath(str(remote_dir)) / "inputs"
    remote_input = remote_inputs / f"{slug(case.get('name', 'default'))}-{input_path.name}"
    r = run(["scp", str(input_path), f"{board}:{remote_input}"])
    logger.command(f"upload-input-{case.get('name', 'default')}", r)
    if r.returncode != 0:
        raise RuntimeError(f"failed to upload input file: {input_path}")
    return remote_input


def run_test_cases(task, config_dir, logger, say):
    board = required(task, "board")
    remote_dir = required(task, "remote_dir")
    binary = required(task, "binary")
    default_timeout = int(task.get("timeout", 5))
    default_run_cmd = task.get("run_cmd", f"./{binary}")
    compare_mode = task.get("compare", "exact")
    cases = task.get("testcases") or [{"name": "default"}]
    results = []

    with tempfile.TemporaryDirectory() as td:
        input_temp = Path(td)
        for index, case in enumerate(cases, 1):
            case_name = case.get("name", f"case-{index}")
            timeout = int(case.get("timeout", default_timeout))
            expected_exit = int(case.get("expected_exit_code", 0))
            run_cmd = case.get("run_cmd", default_run_cmd)
            if case.get("args"):
                run_cmd = f"{run_cmd} {case['args']}"

            remote_input = upload_case_input(case, config_dir, input_temp, board, remote_dir, logger)
            input_redirect = f" < {quote_remote(remote_input)}" if remote_input else ""
            remote_cmd = (
                f"cd {quote_remote(remote_dir)} && "
                f"chmod +x {quote_remote(binary)} && "
                f"timeout {timeout}s {run_cmd}{input_redirect}"
            )

            say(f"[{task.get('name', 'default')}] run {case_name}")
            r = run(["ssh", board, remote_cmd], timeout=timeout + int(task.get("ssh_grace", 5)))
            logger.command(f"run-{case_name}", r)

            expected = load_expected(case, config_dir)
            mode = case.get("compare", compare_mode)
            stdout_ok = output_matches(r.stdout, expected, mode)
            exit_ok = r.returncode == expected_exit
            passed = stdout_ok and exit_ok

            if expected is not None and not stdout_ok:
                diff = "".join(
                    difflib.unified_diff(
                        expected.splitlines(keepends=True),
                        r.stdout.splitlines(keepends=True),
                        fromfile="expected",
                        tofile="actual",
                    )
                )
                logger.text(f"diff-{case_name}", diff)

            result = {
                "name": case_name,
                "ok": passed,
                "exit_code": r.returncode,
                "expected_exit_code": expected_exit,
                "stdout_ok": stdout_ok,
                "timed_out": r.timed_out or r.returncode == 124,
            }
            results.append(result)

            status = "PASS" if passed else "FAIL"
            say(f"[{task.get('name', 'default')}] {case_name}: {status} exit={r.returncode}")
            say("stdout:")
            say(r.stdout)
            say("stderr:")
            say(r.stderr)

    return results


def run_debug(task, build_info, logger, say):
    board = required(task, "board")
    remote_dir = required(task, "remote_dir")
    binary = required(task, "binary")
    debug = task.get("debug") or {}
    if debug is True:
        debug = {}

    port = int(debug.get("gdbserver_port", debug.get("port", 2345)))
    gdb = debug.get("gdb", "gdb-multiarch")
    run_cmd = debug.get("run_cmd", task.get("run_cmd", f"./{binary}"))
    host = board.split("@", 1)[-1]
    target = f"{host}:{port}"
    local_cmd = f"{gdb} {shlex.quote(str(build_info['binary_path']))} -ex {shlex.quote(f'target remote {target}')}"
    logger.text("gdb-command", local_cmd + "\n")

    say("gdbserver is starting on the board.")
    say(f"Open another terminal and run:\n{local_cmd}")
    say("Press Ctrl+C here to stop gdbserver.")

    remote_cmd = (
        f"cd {quote_remote(remote_dir)} && "
        f"chmod +x {quote_remote(binary)} && "
        f"gdbserver :{port} {run_cmd}"
    )
    process = subprocess.Popen(["ssh", board, remote_cmd])
    try:
        returncode = process.wait()
    except KeyboardInterrupt:
        process.terminate()
        returncode = process.wait()

    result = CommandResult(shlex.join(["ssh", board, remote_cmd]), returncode, "", "")
    logger.command("gdbserver", result)
    return {"ok": returncode == 0, "debug": True, "exit_code": returncode, "log_dir": str(logger.run_dir)}


def run_task(task, config_dir, debug_mode=False, print_output=True):
    task_name = task.get("name", "default")
    logs_dir = resolve_local_path(config_dir, task.get("logs_dir", "logs"))
    logger = RunLogger(logs_dir, task_name)
    lines = []

    def say(message=""):
        lines.append(str(message))
        if print_output:
            print(message)

    say(f"[{task_name}] log dir: {logger.run_dir}")

    try:
        with tempfile.TemporaryDirectory() as td:
            build_info, failure = compile_and_upload(task, config_dir, logger, say, Path(td))
            if failure:
                say(f"[{task_name}] failed at {failure['stage']}")
                say(f"Logs: {logger.run_dir}")
                failure["console"] = "\n".join(lines)
                return failure

            if debug_mode:
                summary = run_debug(task, build_info, logger, say)
            else:
                cases = run_test_cases(task, config_dir, logger, say)
                ok = all(case["ok"] for case in cases)
                summary = {"ok": ok, "tests": cases, "log_dir": str(logger.run_dir)}
                logger.summary(summary)
                say(f"[{task_name}] result: {'PASS' if ok else 'FAIL'}")
                say(f"Logs: {logger.run_dir}")

    except Exception as exc:
        summary = {"ok": False, "stage": "exception", "error": str(exc), "log_dir": str(logger.run_dir)}
        logger.summary(summary)
        say(f"[{task_name}] exception: {exc}")
        say(f"Logs: {logger.run_dir}")

    summary["console"] = "\n".join(lines)
    return summary


def configured_log_dirs(config, config_dir):
    dirs = []
    seen = set()
    base = {k: v for k, v in config.items() if k != "tasks"}
    tasks = config.get("tasks") or [{}]

    for task in tasks:
        merged = {**base, **task}
        logs_dir = resolve_local_path(config_dir, merged.get("logs_dir", "logs")).resolve()
        if logs_dir not in seen:
            seen.add(logs_dir)
            dirs.append(logs_dir)

    return dirs


def read_json_file(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def list_log_runs(config, config_dir, limit=50):
    runs = []
    for root_index, logs_dir in enumerate(configured_log_dirs(config, config_dir)):
        if not logs_dir.exists():
            continue
        for run_dir in logs_dir.iterdir():
            if not run_dir.is_dir():
                continue
            summary = read_json_file(run_dir / "summary.json") or {}
            runs.append(
                {
                    "root_index": root_index,
                    "root": logs_dir,
                    "name": run_dir.name,
                    "path": run_dir,
                    "mtime": run_dir.stat().st_mtime,
                    "summary": summary,
                }
            )
    runs.sort(key=lambda item: item["mtime"], reverse=True)
    return runs[:limit]


def get_log_run(config, config_dir, root_index, run_name):
    log_dirs = configured_log_dirs(config, config_dir)
    try:
        index = int(root_index)
    except (IndexError, ValueError):
        return None
    if index < 0:
        return None
    try:
        root = log_dirs[index]
    except IndexError:
        return None

    if "/" in run_name or "\\" in run_name or run_name in ("", ".", ".."):
        return None

    run_dir = (root / run_name).resolve()
    try:
        run_dir.relative_to(root)
    except ValueError:
        return None
    if not run_dir.is_dir():
        return None
    return root, run_dir


def get_log_file(config, config_dir, root_index, run_name, file_name):
    selected = get_log_run(config, config_dir, root_index, run_name)
    if selected is None:
        return None

    root, run_dir = selected
    if "/" in file_name or "\\" in file_name or file_name in ("", ".", ".."):
        return None

    path = (run_dir / file_name).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        return None
    if not path.is_file():
        return None
    return path


def format_mtime(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def status_text(summary):
    if not summary:
        return "RUNNING/UNKNOWN"
    return "PASS" if summary.get("ok") else "FAIL"


def link(path, params, label):
    href = path
    if params:
        href = f"{path}?{urlencode(params)}"
    return f"<a href='{html.escape(href, quote=True)}'>{html.escape(label)}</a>"


def log_link_for_path(config, config_dir, log_dir):
    if not log_dir:
        return ""
    run_dir = Path(log_dir).resolve()
    if not run_dir.name:
        return ""
    for root_index, root in enumerate(configured_log_dirs(config, config_dir)):
        if run_dir.parent == root:
            return link("/log", {"root": root_index, "run": run_dir.name}, "Open log")
    return ""


def render_log_list(runs):
    if not runs:
        return "<p class='empty'>No logs yet.</p>"

    rows = []
    for item in runs:
        summary = item["summary"]
        tests = summary.get("tests") or []
        passed = sum(1 for case in tests if case.get("ok"))
        total = len(tests)
        test_text = f"{passed}/{total}" if total else "-"
        params = {"root": item["root_index"], "run": item["name"]}
        rows.append(
            "<tr>"
            f"<td>{link('/log', params, item['name'])}</td>"
            f"<td><span class='status'>{html.escape(status_text(summary))}</span></td>"
            f"<td>{html.escape(test_text)}</td>"
            f"<td>{html.escape(format_mtime(item['mtime']))}</td>"
            f"<td>{html.escape(str(item['root']))}</td>"
            "</tr>"
        )

    return (
        "<table>"
        "<thead><tr><th>Run</th><th>Status</th><th>Tests</th><th>Updated</th><th>Root</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody>"
        "</table>"
    )


def render_form(config, config_dir, result=None):
    defaults = {k: "" for k in ["repo", "commit", "build_cmd", "binary", "board", "remote_dir", "run_cmd", "timeout"]}
    defaults.update({k: str(config.get(k, "")) for k in defaults})
    fields = []
    for key in defaults:
        value = html.escape(defaults[key], quote=True)
        fields.append(
            f"<label>{key}<input name='{key}' value='{value}'></label>"
        )
    runs = list_log_runs(config, config_dir)
    output_html = ""
    if result is not None:
        status = "PASS" if result.get("ok") else "FAIL"
        log_link = log_link_for_path(config, config_dir, result.get("log_dir", ""))
        log_html = f"<p>{log_link}</p>" if log_link else ""
        output_html = f"""
  <section>
    <h2>Result: {html.escape(status)}</h2>
    {log_html}
    <textarea readonly>{html.escape(result.get("console", ""))}</textarea>
  </section>"""
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <title>OJ Host Runner</title>
  <style>
    body {{ font-family: system-ui, sans-serif; max-width: 1040px; margin: 32px auto; padding: 0 16px; color: #1f2937; }}
    h1, h2 {{ margin: 0 0 16px; }}
    section {{ margin: 28px 0; }}
    label {{ display: grid; gap: 6px; margin: 12px 0; font-weight: 600; }}
    input, select, button {{ font: inherit; padding: 8px 10px; }}
    input {{ width: 100%; box-sizing: border-box; }}
    textarea {{ width: 100%; min-height: 360px; box-sizing: border-box; font: 13px ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; padding: 12px; }}
    button {{ cursor: pointer; }}
    table {{ border-collapse: collapse; width: 100%; }}
    th, td {{ border-bottom: 1px solid #e5e7eb; padding: 8px 10px; text-align: left; vertical-align: top; }}
    th {{ background: #f9fafb; }}
    pre {{ background: #111827; color: #f9fafb; padding: 14px; overflow: auto; }}
    .status {{ font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }}
    .empty {{ color: #6b7280; }}
  </style>
</head>
<body>
  <h1>OJ Host Runner</h1>
  <section>
    <h2>Run</h2>
    <form method="post" action="/run">
      {''.join(fields)}
      <label>mode
        <select name="mode">
          <option value="run">run</option>
          <option value="debug">debug</option>
        </select>
      </label>
      <button type="submit">Run</button>
    </form>
  </section>
  {output_html}
  <section>
    <h2>Logs</h2>
    {render_log_list(runs)}
  </section>
</body>
</html>"""


def render_log_detail(config, config_dir, root_index, run_name):
    selected = get_log_run(config, config_dir, root_index, run_name)
    if selected is None:
        return None

    _, run_dir = selected
    summary = read_json_file(run_dir / "summary.json") or {}
    files = sorted(
        [path for path in run_dir.iterdir() if path.is_file()],
        key=lambda path: (path.name != "summary.json", path.name),
    )
    file_items = []
    for path in files:
        params = {"root": root_index, "run": run_name, "name": path.name}
        file_items.append(f"<li>{link('/file', params, path.name)}</li>")

    tests = summary.get("tests") or []
    test_rows = []
    for case in tests:
        status = "PASS" if case.get("ok") else "FAIL"
        test_rows.append(
            "<tr>"
            f"<td>{html.escape(str(case.get('name', '')))}</td>"
            f"<td>{html.escape(status)}</td>"
            f"<td>{html.escape(str(case.get('exit_code', '')))}</td>"
            f"<td>{html.escape(str(case.get('expected_exit_code', '')))}</td>"
            f"<td>{html.escape(str(case.get('stdout_ok', '')))}</td>"
            f"<td>{html.escape(str(case.get('timed_out', '')))}</td>"
            "</tr>"
        )
    tests_html = ""
    if test_rows:
        tests_html = (
            "<h2>Tests</h2>"
            "<table><thead><tr><th>Name</th><th>Status</th><th>Exit</th><th>Expected</th>"
            f"<th>stdout</th><th>Timeout</th></tr></thead><tbody>{''.join(test_rows)}</tbody></table>"
        )

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <title>{html.escape(run_name)}</title>
  <style>
    body {{ font-family: system-ui, sans-serif; max-width: 1040px; margin: 32px auto; padding: 0 16px; color: #1f2937; }}
    table {{ border-collapse: collapse; width: 100%; }}
    th, td {{ border-bottom: 1px solid #e5e7eb; padding: 8px 10px; text-align: left; }}
    th {{ background: #f9fafb; }}
    pre {{ background: #111827; color: #f9fafb; padding: 14px; overflow: auto; }}
  </style>
</head>
<body>
  <p><a href="/">Back</a></p>
  <h1>{html.escape(run_name)}</h1>
  <p>Status: {html.escape(status_text(summary))}</p>
  <p>Path: {html.escape(str(run_dir))}</p>
  {tests_html}
  <h2>Files</h2>
  <ul>{''.join(file_items)}</ul>
  <h2>Summary</h2>
  <pre>{html.escape(json.dumps(summary, ensure_ascii=False, indent=2))}</pre>
</body>
</html>"""


def render_log_file(config, config_dir, root_index, run_name, file_name):
    path = get_log_file(config, config_dir, root_index, run_name, file_name)
    if path is None:
        return None
    content = path.read_text(encoding="utf-8", errors="replace")
    back = link("/log", {"root": root_index, "run": run_name}, "Back")
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <title>{html.escape(file_name)}</title>
  <style>
    body {{ font-family: system-ui, sans-serif; max-width: 1120px; margin: 32px auto; padding: 0 16px; color: #1f2937; }}
    pre {{ background: #111827; color: #f9fafb; padding: 14px; overflow: auto; white-space: pre-wrap; }}
  </style>
</head>
<body>
  <p>{back}</p>
  <h1>{html.escape(file_name)}</h1>
  <p>{html.escape(str(path))}</p>
  <pre>{html.escape(content)}</pre>
</body>
</html>"""


def serve_web(config_path, host, port):
    config_path = Path(config_path)
    config_dir = config_path.resolve().parent

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlparse(self.path)
            config = load_config(config_path)
            query = parse_qs(url.query)

            if url.path in ("/", "/logs"):
                self.respond(render_form(config, config_dir), "text/html; charset=utf-8")
                return
            if url.path == "/log":
                body = render_log_detail(
                    config,
                    config_dir,
                    query.get("root", ["0"])[0],
                    query.get("run", [""])[0],
                )
                if body is None:
                    self.send_error(404)
                    return
                self.respond(body, "text/html; charset=utf-8")
                return
            if url.path == "/file":
                body = render_log_file(
                    config,
                    config_dir,
                    query.get("root", ["0"])[0],
                    query.get("run", [""])[0],
                    query.get("name", [""])[0],
                )
                if body is None:
                    self.send_error(404)
                    return
                self.respond(body, "text/html; charset=utf-8")
                return

            self.send_error(404)

        def do_POST(self):
            if self.path != "/run":
                self.send_error(404)
                return
            length = int(self.headers.get("Content-Length", "0"))
            form = parse_qs(self.rfile.read(length).decode())
            config = load_config(config_path)
            task = {k: v for k, v in config.items() if k != "tasks"}
            for key in ["repo", "commit", "build_cmd", "binary", "board", "remote_dir", "run_cmd", "timeout"]:
                value = form.get(key, [""])[0]
                if value:
                    task[key] = int(value) if key == "timeout" else value
            task["name"] = "web"
            debug = form.get("mode", ["run"])[0] == "debug"
            result = run_task(task, config_dir, debug_mode=debug, print_output=False)
            self.respond(render_form(config, config_dir, result=result), "text/html; charset=utf-8")

        def respond(self, body, content_type):
            data = body.encode()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer((host, port), Handler)
    print(f"Web UI listening on http://{host}:{port}")
    if host in ("0.0.0.0", "::"):
        print(f"Open it from another host with this machine's IP: http://<server-ip>:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nWeb UI stopped")


def parse_args():
    parser = argparse.ArgumentParser(description="Minimal OJ runner for cross-build and Raspberry Pi execution")
    parser.add_argument("--config", default=DEFAULT_CONFIG, help="config path, default: config.json")
    parser.add_argument("--task", help="run one named task from config.json tasks")
    parser.add_argument("--all", action="store_true", help="run all tasks from config.json tasks")
    parser.add_argument("--list", action="store_true", help="list configured tasks")
    parser.add_argument("--debug", action="store_true", help="start gdbserver on board after build/upload")
    parser.add_argument("--web", action="store_true", help="start a small built-in web frontend")
    parser.add_argument("--host", default="0.0.0.0", help="web host, default: 0.0.0.0")
    parser.add_argument("--port", type=int, default=8000, help="web port")
    return parser.parse_args()


def main():
    args = parse_args()
    config_path = Path(args.config).resolve()
    config_dir = config_path.parent

    if args.web:
        serve_web(config_path, args.host, args.port)
        return 0

    config = load_config(config_path)
    if args.list:
        list_tasks(config)
        return 0

    tasks = select_tasks(config, task_name=args.task, run_all=args.all)
    summaries = [run_task(task, config_dir, debug_mode=args.debug) for task in tasks]
    return 0 if all(summary.get("ok") for summary in summaries) else 1


if __name__ == "__main__":
    sys.exit(main())
