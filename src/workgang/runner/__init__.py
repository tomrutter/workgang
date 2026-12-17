from .base import Bridge, Mailbox, RunContext, Runner, RunResult


def make_runner(name: str) -> Runner:
    if name == "fake":
        from .fake import FakeRunner
        return FakeRunner()
    from .claude import ClaudeRunner
    return ClaudeRunner()


__all__ = ["Bridge", "Mailbox", "RunContext", "RunResult", "Runner", "make_runner"]
