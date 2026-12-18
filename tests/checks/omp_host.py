"""OMP native command gates through an isolated real installer and standalone hook."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from tests.checks.support import assert_true, no_console

REPO = Path(__file__).resolve().parents[2]


def _test_omp_host_contract():
    with tempfile.TemporaryDirectory(prefix="exoma-omp-host-") as tmp:
        home = Path(tmp)
        root = home / "project"
        (root / ".workflow").mkdir(parents=True)
        env = {**os.environ, "HOME": tmp, "USERPROFILE": tmp, "AGENT_HOME": tmp,
               "EXOMA_HOME": str(home / "data"), "PYTHONPATH": str(REPO / "src")}
        for name in (*_OMP_DIR_VARIABLES, "WORKFLOW_AGENT_ROLE", "WORKFLOW_LOCAL_MODE"):
            env.pop(name, None)

        def install(*args):
            proc = subprocess.run([sys.executable, "-m", "exoma.install", *args, "--no-input"],
                                  cwd=home, env=env, text=True, capture_output=True,
                                  timeout=30, **no_console())
            assert_true(proc.returncode == 0, f"OMP installer {args}: {proc.stdout} {proc.stderr}")
            return proc.stdout

        install("omp", "--provider", "omp", "--model", "example/test-model")
        agent = home / ".omp" / "agent"
        script = agent / "exoma" / "hooks" / "omp-host.py"
        assert_true(script.is_file() and (agent / "extensions" / "exoma.js").is_file(),
                    "OMP installation reaches its standalone hook and native extension")
        assert_true("READY" in install("--check"), "the isolated installation is drift-free")
        audit = subprocess.run([sys.executable, "-c",
            "from exoma.core.audit.bundle_integrity import _bundle_integrity; "
            "from exoma.config.settings import BUNDLE_CONFIG_DIR, BUNDLE_MANIFEST; "
            "import json; print(json.dumps(_bundle_integrity(BUNDLE_CONFIG_DIR, BUNDLE_MANIFEST)))"],
            cwd=home, env=env, text=True, capture_output=True, timeout=10, **no_console())
        assert_true(audit.returncode == 0, f"OMP bundle audit runs: {audit.stderr}")
        integrity = json.loads(audit.stdout)
        assert_true(integrity.get("hooks_installed") is not False,
                    "an OMP-only installation does not require absent Claude hook scripts")
        sid = "omp-host-test"

        def hook(event, role=None, **payload):
            proc = subprocess.run([sys.executable, str(script), event], input=json.dumps(
                {"session_id": sid, "cwd": str(root), **payload}), text=True, capture_output=True,
                env={**env, **({"WORKFLOW_AGENT_ROLE": role} if role else {})}, cwd=root,
                timeout=10, **no_console())
            assert_true(proc.returncode == 0, f"OMP hook {event}: {proc.stderr}")
            return json.loads(proc.stdout)

        first = hook("SessionStart")["context"]
        main = first.split("MAIN_SESSION_ID=")[1].splitlines()[0]
        assert_true(main in hook("SessionStart")["context"], "resume retains the main session")
        assert_true("Workflow Main Agent" in hook("System")["context"], "system context loads the installed contract")
        target = root / "app.py"
        for command in ("explore", "verify-browser", "verify"):
            hook("UserPromptSubmit", prompt=f"/skill:exoma-{command} inspect entry point")
            denied = hook("PreToolUse", tool_name="read", tool_input={"path": str(target)})
            assert_true(bool(denied.get("deny")), f"native {command} arms the project-read gate: {denied}")
            denied = hook("PreToolUse", tool_name="edit", tool_input={"path": str(target)})
            assert_true(bool(denied.get("deny")) == (command != "explore"),
                        f"native {command} preserves shared verification-only write protection: {denied}")
        _check_collection(hook, root, main, target)
        _check_gates_without_marker(hook, root)
        hook("UserPromptSubmit", prompt="/skill:exoma-explore inspect entry point")
        runner = f"bash '{(root / '.workflow' / 'run.sh').as_posix()}' explore --session '{main}' --task 'entry point'"
        assert_true(hook("PreToolUse", tool_name="bash", tool_input={"command": runner}) == {},
                    "the correctly bound runner passes the native command gate")
        assert_true(bool(hook("PreToolUse", tool_name="bash", tool_input={"command": "rg main ."}).get("deny")),
                    "native shell gathering waits for delegation")
        assert_true(hook("PreToolUse", role="second_agent", tool_name="read", tool_input={"path": str(target)}) == {},
                    "the secondary provider does not inherit host gates")
        hook("UserPromptSubmit", prompt="ordinary question")
        assert_true(hook("PreToolUse", tool_name="read", tool_input={"path": str(target)}) == {},
                    "ordinary turns clear the explicit delegation marker")
        hook("UserPromptSubmit", prompt="di mana letak entry point")
        assert_true("[INTENT HINT]" in hook("System")["context"], "natural-language intent reaches model context")
        profile = agent / "exoma" / "hooks" / "host-profile.json"
        data = json.loads(profile.read_text(encoding="utf-8"))
        data["auto_intent"] = False
        profile.write_text(json.dumps(data), encoding="utf-8")
        hook("UserPromptSubmit", prompt="di mana letak entry point")
        assert_true("[INTENT HINT]" not in hook("System")["context"], "command-only mode emits no natural-language hint")
        profile.write_text(json.dumps({**data, "auto_intent": True}), encoding="utf-8")
        install("--uninstall", "--apply")
        assert_true(not script.exists() and not (agent / "extensions" / "exoma.js").exists(),
                    "uninstall removes the managed OMP hook and extension")
    _check_home_resolution()
    _check_profiles_and_edited_extension()


_OMP_DIR_VARIABLES = ("OMP_PROFILE", "PI_PROFILE", "PI_CONFIG_DIR", "PI_CODING_AGENT_DIR")


def _runtime(root, main):
    return root / ".workflow" / "data" / "sessions" / main / "runtime"


def _check_collection(hook, root, main, target):
    """Under a marker the runner is collected, not refused: `wait` passes, a gather names
    the next collection step, the returned result.json is readable, delegate-ack runs."""
    hook("UserPromptSubmit", prompt="/skill:exoma-explore inspect entry point")
    runtime = _runtime(root, main)
    record = runtime / "delegation.json"
    generation = "a" * 32
    record.write_text(json.dumps({"generation": generation, "phase": "running", "command": "explore"}),
                      encoding="utf-8")
    assert_true(hook("PreToolUse", tool_name="wait", tool_input={}) == {},
                "omp's wait collects the session's own runner job under a marker")
    held = hook("PreToolUse", tool_name="read", tool_input={"path": str(target)})
    assert_true("delegate-result" in str(held.get("deny")),
                f"a gather while the runner runs is told how to collect it: {held}")
    record.write_text(json.dumps({"generation": generation, "phase": "returned", "command": "explore"}),
                      encoding="utf-8")
    result = runtime.parent / "logs" / "run-1" / "result.json"
    result.parent.mkdir(parents=True)
    result.write_text("{}", encoding="utf-8")
    returned = hook("PreToolUse", tool_name="read", tool_input={"path": str(target)})
    assert_true("result.json" in str(returned.get("deny")) and "delegate-ack" in str(returned.get("deny")),
                f"after the runner returns, a gather is told to read result.json and acknowledge: {returned}")
    assert_true(hook("PreToolUse", tool_name="read", tool_input={"path": str(result)}) == {},
                "the returned result.json is readable under the marker")
    ack = (f"bash '{(root / '.workflow' / 'run.sh').as_posix()}' delegate-ack --session '{main}' "
           f"--task 'receipt'")
    assert_true(hook("PreToolUse", tool_name="bash", tool_input={"command": ack}) == {},
                "delegate-ack passes the native command gate")
    record.unlink()
    flag = root / ".workflow" / "local_mode.flag"
    flag.write_text("", encoding="utf-8")
    try:
        assert_true(hook("PreToolUse", tool_name="read", tool_input={"path": str(target)}) == {},
                    "local mode lets the main agent gather while a marker is armed")
    finally:
        flag.unlink()
    assert_true(bool(hook("PreToolUse", tool_name="read", tool_input={"path": "app.py"}).get("deny")),
                "a relative read path is judged against the session's cwd")


def _check_gates_without_marker(hook, root):
    """Runner scripts and escape files are protected in every turn, not only under a marker."""
    hook("UserPromptSubmit", prompt="ordinary question")
    for tool, path in (("write", ".workflow/run.sh"), ("edit", str(root / ".workflow" / "run.sh")),
                       ("write", ".workflow/local_mode.flag")):
        denied = hook("PreToolUse", tool_name=tool, tool_input={"path": path})
        assert_true(bool(denied.get("deny")), f"{tool} {path} is refused with no marker: {denied}")


def _check_home_resolution():
    """The installer and the hook name one omp agent directory, as omp 19.4.9 does."""
    from exoma._bundle.config.hosts.claude.hooks.workflow_policy import omp_agent_dir
    from exoma.installer import base

    home = Path("/home/u")
    cases = (
        ({}, home / ".omp" / "agent"),
        ({"PI_CONFIG_DIR": ".pi"}, home / ".pi" / "agent"),
        ({"PI_CODING_AGENT_DIR": "/elsewhere"}, Path("/elsewhere")),
        # A profile wins over PI_CODING_AGENT_DIR, as in omp.
        ({"OMP_PROFILE": "work", "PI_CODING_AGENT_DIR": "/elsewhere"}, home / ".omp" / "profiles" / "work" / "agent"),
        ({"PI_PROFILE": "work"}, home / ".omp" / "profiles" / "work" / "agent"),
        # OMP_PROFILE set, even blank, decides: PI_PROFILE is not consulted.
        ({"OMP_PROFILE": "", "PI_PROFILE": "work"}, home / ".omp" / "agent"),
        ({"OMP_PROFILE": "default"}, home / ".omp" / "agent"),
    )
    for environ, expected in cases:
        assert_true(Path(omp_agent_dir(environ, home)) == expected,
                    f"omp agent directory for {environ}: {omp_agent_dir(environ, home)}")
        with patch.dict(os.environ, environ, clear=False):
            for name in set(_OMP_DIR_VARIABLES) - set(environ):
                os.environ.pop(name, None)
            assert_true(base.omp_home(home) == Path(omp_agent_dir(environ, home)),
                        f"the installer resolves the hook's directory for {environ}")
    for bad in ("..", "Work", "a."):
        try:
            omp_agent_dir({"OMP_PROFILE": bad}, home)
        except ValueError:
            continue
        assert_true(False, f"an invalid omp profile name is refused, as omp refuses it: {bad!r}")


def _check_profiles_and_edited_extension():
    """Conflicting variables install where the hook reads; another profile's install is not
    pruned as stale; an edited extension keeps the hook it calls."""
    with tempfile.TemporaryDirectory(prefix="exoma-omp-profiles-") as tmp:
        home = Path(tmp)
        root = home / "project"
        (root / ".workflow").mkdir(parents=True)
        base_env = {**os.environ, "HOME": tmp, "USERPROFILE": tmp, "AGENT_HOME": tmp,
                    "EXOMA_HOME": str(home / "data"), "PYTHONPATH": str(REPO / "src")}
        for name in (*_OMP_DIR_VARIABLES, "WORKFLOW_AGENT_ROLE", "WORKFLOW_LOCAL_MODE"):
            base_env.pop(name, None)
        # A profile and PI_CODING_AGENT_DIR together: omp uses the profile.
        work = {**base_env, "OMP_PROFILE": "work", "PI_CODING_AGENT_DIR": str(home / "elsewhere")}

        def run(env, *args):
            proc = subprocess.run([sys.executable, "-m", "exoma.install", *args, "--no-input"],
                                  cwd=home, env=env, text=True, capture_output=True, timeout=30, **no_console())
            assert_true(proc.returncode == 0, f"installer {args}: {proc.stdout} {proc.stderr}")
            return proc.stdout

        run(work, "omp")
        profile_agent = home / ".omp" / "profiles" / "work" / "agent"
        extension = profile_agent / "extensions" / "exoma.js"
        hook_script = profile_agent / "exoma" / "hooks" / "omp-host.py"
        assert_true(extension.is_file() and hook_script.is_file() and not (home / "elsewhere").exists(),
                    "with a profile and PI_CODING_AGENT_DIR both set, the install lands in the profile")
        assert_true("READY" in run(work, "--check"), "the profile install is checked where it was written")
        start = subprocess.run([sys.executable, str(hook_script), "SessionStart"],
                               input=json.dumps({"session_id": "s", "cwd": str(root)}), env=work, cwd=root,
                               text=True, capture_output=True, timeout=10, **no_console())
        assert_true(start.returncode == 0 and (profile_agent / "exoma" / "sessions" / "s.json").is_file(),
                    "the hook keeps its sessions in the same profile directory the installer wrote")
        system = subprocess.run([sys.executable, str(hook_script), "System"],
                                input=json.dumps({"session_id": "s", "cwd": str(root)}), env=work, cwd=root,
                                text=True, capture_output=True, timeout=10, **no_console())
        assert_true("Workflow Main Agent" in json.loads(system.stdout).get("context", ""),
                    "the hook reads the contract the installer wrote into the profile")

        # Another profile's install leaves this one alone.
        run(base_env, "omp")
        assert_true((home / ".omp" / "agent" / "extensions" / "exoma.js").is_file()
                    and extension.is_file() and hook_script.is_file(),
                    "installing for the default profile does not prune the work profile as stale")

        # Edited extension: dropping the host keeps it, and the hook it calls.
        extension.write_text(extension.read_text(encoding="utf-8") + "\n// edited\n", encoding="utf-8")
        out = run(work, "claude")
        assert_true(extension.is_file() and hook_script.is_file() and "edited" in out,
                    f"an edited omp extension keeps the hook script it calls: {out}")
