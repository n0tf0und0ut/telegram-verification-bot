def join_request_decision(status: str) -> str:
    """Fail closed: only explicitly approved Telegram accounts may enter."""
    return "approve" if status == "approved" else "decline"
