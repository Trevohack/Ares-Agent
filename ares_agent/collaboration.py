"""Bounded, durable engineering messages. Messages confer no tool authority."""

from .hive.bus import LEGACY_TOPIC_MAP, HiveBus, MessageType


class TaskDeferred(Exception):
    """Yield a worker until its requested specialist finishes."""


def communicate(store, pid, sender, target, topic, message, paths):
    if topic not in LEGACY_TOPIC_MAP and topic not in MessageType._value2member_map_:
        raise ValueError("Use decision, interface, blocker, evidence, help, or a HIVE MessageType")
    if topic in LEGACY_TOPIC_MAP and topic != "help" and not target:
        raise ValueError("Message recipients must belong to this mission")
    return HiveBus(store).send(
        pid, sender=sender, recipients=[target] if target else (),
        msg_type=topic, body=message, paths=paths,
    )
