from __future__ import annotations

from agents.models import normalize_agent_name
from storage.jsonl_store import JsonlStore
from storage.paths import PathLayout

from .models import AttemptRecord, MessageRecord, ReplyRecord


class MessageStore:
    def __init__(self, layout: PathLayout, store: JsonlStore | None = None) -> None:
        self._layout = layout
        self._store = store or JsonlStore()

    def append(self, record: MessageRecord) -> None:
        self._store.append(self._layout.ccbd_messages_path, record, serializer=lambda value: value.to_record())

    def list_all(self) -> list[MessageRecord]:
        return self._store.read_all(self._layout.ccbd_messages_path, loader=MessageRecord.from_record)

    def get_latest(self, message_id: str) -> MessageRecord | None:
        return self._store.find_last(
            self._layout.ccbd_messages_path,
            predicate=lambda payload: str(payload.get('message_id') or '') == message_id,
            loader=MessageRecord.from_record,
        )

    def list_submission(self, submission_id: str) -> list[MessageRecord]:
        return [record for record in self.list_all() if record.submission_id == submission_id]


class AttemptStore:
    def __init__(self, layout: PathLayout, store: JsonlStore | None = None) -> None:
        self._layout = layout
        self._store = store or JsonlStore()

    def append(self, record: AttemptRecord) -> None:
        self._store.append(self._layout.ccbd_attempts_path, record, serializer=lambda value: value.to_record())

    def list_all(self) -> list[AttemptRecord]:
        return self._store.read_all(self._layout.ccbd_attempts_path, loader=AttemptRecord.from_record)

    def get_latest(self, attempt_id: str) -> AttemptRecord | None:
        return self._store.find_last(
            self._layout.ccbd_attempts_path,
            predicate=lambda payload: str(payload.get('attempt_id') or '') == attempt_id,
            loader=AttemptRecord.from_record,
        )

    def get_latest_by_job_id(self, job_id: str) -> AttemptRecord | None:
        return self._store.find_last(
            self._layout.ccbd_attempts_path,
            predicate=lambda payload: str(payload.get('job_id') or '') == job_id,
            loader=AttemptRecord.from_record,
        )

    def get_latest_by_message_id(self, message_id: str, *, exclude_job_id: str | None = None) -> AttemptRecord | None:
        excluded = str(exclude_job_id or '').strip()
        return self._store.find_last(
            self._layout.ccbd_attempts_path,
            predicate=lambda payload: (
                str(payload.get('message_id') or '') == message_id
                and (not excluded or str(payload.get('job_id') or '') != excluded)
            ),
            loader=AttemptRecord.from_record,
        )

    def get_latest_by_message_agent(self, message_id: str, agent_name: str) -> AttemptRecord | None:
        normalized = normalize_agent_name(agent_name)
        return self._store.find_last(
            self._layout.ccbd_attempts_path,
            predicate=lambda payload: (
                str(payload.get('message_id') or '') == message_id
                and normalize_agent_name(str(payload.get('agent_name') or '')) == normalized
            ),
            loader=AttemptRecord.from_record,
        )

    def list_message(self, message_id: str) -> list[AttemptRecord]:
        return [record for record in self.list_all() if record.message_id == message_id]

    def list_agent(self, agent_name: str) -> list[AttemptRecord]:
        normalized = normalize_agent_name(agent_name)
        return [record for record in self.list_all() if record.agent_name == normalized]


class ReplyStore:
    def __init__(self, layout: PathLayout, store: JsonlStore | None = None) -> None:
        self._layout = layout
        self._store = store or JsonlStore()

    def append(self, record: ReplyRecord) -> None:
        self._store.append(self._layout.ccbd_replies_path, record, serializer=lambda value: value.to_record())

    def list_all(self) -> list[ReplyRecord]:
        return self._store.read_all(self._layout.ccbd_replies_path, loader=ReplyRecord.from_record)

    def get_latest(self, reply_id: str) -> ReplyRecord | None:
        return self._store.find_last(
            self._layout.ccbd_replies_path,
            predicate=lambda payload: str(payload.get('reply_id') or '') == reply_id,
            loader=ReplyRecord.from_record,
        )

    def terminal_for_attempt(self, attempt_id: str, finished_at: str) -> ReplyRecord | None:
        return self._store.find_last(
            self._layout.ccbd_replies_path,
            predicate=lambda row: (row.get('attempt_id') == attempt_id and row.get('finished_at') == finished_at
                                   and 'decision_diagnostics' in (row.get('diagnostics') or {})),
            loader=ReplyRecord.from_record,
        )

    def list_message(self, message_id: str) -> list[ReplyRecord]:
        return [record for record in self.list_all() if record.message_id == message_id]


__all__ = ['AttemptStore', 'MessageStore', 'ReplyStore']
