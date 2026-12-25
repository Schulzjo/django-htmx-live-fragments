def board_topic(pk: int) -> str:
    return f"board:{pk}"


def note_topic(pk: int) -> str:
    return f"note:{pk}"


def probe_topic(topic: str) -> str:
    return f"probe:{topic}"


def room_topic(pk: int) -> str:
    return f"room:{pk}"


def sales_topic(report: str) -> str:
    return f"sales:{report}"


def job_topic(key: str) -> str:
    return f"job:{key}"


def orders_of(pk: int) -> str:
    return f"orders:{pk}"
