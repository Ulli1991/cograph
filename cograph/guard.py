"""Process guards: no model call reachable, builds only where the site allows them."""
import os
import re
import sys

# environment variables that could let a subprocess reach a paid model API
_KEY_RE = re.compile(r"(API_KEY|_TOKEN|ANTHROPIC|OPENAI|GEMINI|MISTRAL|COHERE|OLLAMA)", re.I)
_KEEP = {"SLURM_JOB_ID"}


def clean_env(extra=None):
    """Environment for every subprocess cograph starts: model keys removed, graphify forced offline."""
    env = {k: v for k, v in os.environ.items() if k in _KEEP or not _KEY_RE.search(k)}
    env["GRAPHIFY_BACKEND"] = "none"
    for k, v in (extra or {}).items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = v
    return env


def scrub_own_env():
    """Blank model keys in this process too, so nothing imported later can use them."""
    for k in list(os.environ):
        if k not in _KEEP and _KEY_RE.search(k):
            del os.environ[k]
    os.environ["GRAPHIFY_BACKEND"] = "none"


def require_build_host(profile):
    """Builds run inside a batch allocation unless the profile says this machine is a workstation."""
    if os.environ.get("SLURM_JOB_ID"):
        return
    if profile.get("local_build_ok"):
        return
    die("build/refresh run only inside a Slurm job here (no SLURM_JOB_ID). "
        "On a workstation set \"local_build_ok\": true in the profile.")


def die(msg, code=2):
    sys.stderr.write("cograph: FAIL: %s\n" % msg)
    sys.exit(code)
