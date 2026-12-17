def join_request_decision(status: str) -> str:
    """Fail closed: only explicitly approved Telegram accounts may enter."""
    return "approve" if status == "approved" else "decline"


def direct_membership_decision(status: str) -> str:
    """Only explicitly approved accounts may remain after a direct channel add."""
    return "keep" if status == "approved" else "remove"
