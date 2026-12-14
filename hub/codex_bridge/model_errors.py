"""Allowlisted CLI startup reasons, without copying prompts or credentials."""
import re

_UNSUPPORTED = re.compile(
    r"^(?:ERROR:\s*|\d{4}-\d{2}-\d{2}T[0-9:.]+Z\s+WARN\s+codex_core::session::startup_prewarm:\s*"
    r"startup websocket prewarm setup failed:\s*)"
    r"The '[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}' model is not supported "
    r"when using Codex with a ChatGPT account\.\s*$"
)


def model_startup_reason(stderr):
    """A diagnostic label only; never proof of exit or permission to retry."""
    if isinstance(stderr, bytes):
        stderr = stderr.decode('utf-8', errors='replace')
    if not isinstance(stderr, str):
        return ''
    if any(_UNSUPPORTED.fullmatch(line.strip()) for line in stderr[-65536:].splitlines()):
        return '当前 Codex CLI 账户不支持所选模型，请核对执行端的实时模型目录。'
    return ''
