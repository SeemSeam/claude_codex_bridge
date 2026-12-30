from __future__ import annotations

import hashlib
import json
import shlex
from pathlib import Path
from typing import ClassVar, Optional

from provider_backends.native_cli_support.session import (
    NativeCliProjectSession,
    compute_session_key,
    find_project_session_file as _find_project_session_file,
)
from provider_backends.pane_log_support.session import (
    build_session_binding_for_provider, load_project_session_for_provider, read_session_json,
)
from provider_backends.pi.session import validate_native_session_binding
from provider_core.contracts import ProviderSessionBinding
from project.identity import normalize_work_dir

OMP_RESTART_SESSION_MARKER = "__CCB_OMP_EXACT_SESSION_79AC210B__"


def pane_event_paths(runtime_dir: Path, launch_id: str) -> tuple[Path, Path]:
    completion_dir = runtime_dir / 'completion'
    token = hashlib.sha256(launch_id.encode('utf-8', 'replace')).hexdigest()[:16]
    return completion_dir / f'omp-pane-{token}.events.jsonl', completion_dir / f'omp-pane-{token}.dispatch.jsonl'


class OmpProjectSession(NativeCliProjectSession):
    provider_name: ClassVar[str] = "omp"
    # The childless replacement command that the daemon's recovery of this pane's worker bound this
    # object to for the respawn. It is this object's alone, never in ``data``: no write-back carries
    # it into the sidecar, and no later launch is classed by it.
    _recovery_command = None

    @property
    def omp_session_id(self) -> str:
        return str(self.data.get("omp_session_id") or "")

    @property
    def omp_session_path(self) -> str:
        return str(self.data.get("omp_session_path") or "")

    @property
    def start_cmd(self) -> str:
        original = str(self.data.get("start_cmd") or "")
        if self._recovery_command is not None:
            return self._recovery_command
        template = str(self.data.get("omp_restart_start_cmd_template") or "")
        if self.data.get("omp_explicit_session_control") or not template:
            return original
        binding = resume_binding_for_launch(
            self.session_file, agent_name=str(self.data.get("agent_name") or ""),
            project_id=str(self.data.get("ccb_project_id") or ""),
            work_dir=Path(self.work_dir),
            session_dir=Path(str(self.data.get("omp_session_dir") or "")),
        )
        if self.data.get("omp_restore_enabled") is False:
            binding = {"omp_resume_status": "fresh_restore_disabled"}
        return render_restart_command(template, binding.get("omp_resume_session_path")) or original

    def recover_cold(self, resume: str | None = None) -> str:
        """Bind the next ``start_cmd`` to the childless replacement of this pane's worker.

        The daemon's recovery of a crashed worker calls this on the session it loaded, once the
        pane is proven gone and before anything respawns it, as its last step: the binding is this
        object's from then on. The replacement is the pane's own restart template, started the way
        a cold launch is, so nothing is opened until the daemon wakes it, in either mode, and the
        mode stays what the sidecar says. ``resume`` is the one native session the command binds,
        exactly as the caller validated it from the worker that left, or ``None`` for none: what
        the sidecar would render now is not consulted. ``ValueError`` when the record is no worker
        launch with that template, or the launch bound no session and one is named: nothing is bound
        then.
        """
        if resume and self.data.get("omp_restore_enabled") is False:
            raise ValueError("omp recovery command cannot bind a session of a launch that restores none")
        command = render_recovery_command(
            str(self.data.get("omp_restart_start_cmd_template") or ""),
            str(self.data.get("omp_worker_signature") or ""), resume,
        )
        self._recovery_command = command
        return command


def find_project_session_file(work_dir: Path, instance: Optional[str] = None) -> Optional[Path]:
    return _find_project_session_file(work_dir, provider="omp", session_filename=".omp-session", instance=instance)


def load_project_session(work_dir: Path, instance: Optional[str] = None):
    return load_project_session_for_provider(
        work_dir, session_filename=".omp-session", session_cls=OmpProjectSession, instance=instance,
    )


def build_session_binding() -> ProviderSessionBinding:
    return build_session_binding_for_provider(provider="omp", load_session=load_project_session)


def render_restart_command(template: str, path: object = None) -> str:
    if template.count(OMP_RESTART_SESSION_MARKER) != 1:
        return ""
    args = f"--resume {shlex.quote(str(path))}" if path else ""
    if "collab_runtime.mjs" in template:
        # The marker lives inside the supervisor's single-quoted shell-command
        # argument. Preserve native argv quoting across that additional layer.
        args = args.replace("'", "'\"'\"'")
    return template.replace(OMP_RESTART_SESSION_MARKER, args).strip()


def render_recovery_command(template: str, signature: str, path: object = None) -> str:
    """The childless replacement command of a worker launch, from its own restart template.

    The template runs ``worker.py <lease> <signature> [<flag>] omp ...``. Past the signature the
    worker gains ``--cold`` unless it already starts childless, with ``--ondemand`` or the ``--cold``
    of an implicit ``auto``: an eager ``auto`` pane keeps its mode and opens nothing by itself.
    The native command binds exactly ``path``, or no session when there is none.

    ``ValueError`` when the signature is not one whole token of the template or the marker that
    carries the binding is not there exactly once: nothing is rendered in their place.
    """
    from provider_backends.omp.worker import COLD_AUTO_FLAG, COLD_FLAG
    signature = str(signature or "")
    at = template.index(signature) if signature and template.count(signature) == 1 else -1
    if at < 1 or template[at - 1] != " " or not template[at + len(signature):].startswith(" "):
        raise ValueError("omp recovery command requires the launch's worker signature")
    head, tail = template[:at + len(signature)], template[at + len(signature):]
    if not tail.startswith(f" {COLD_FLAG} ") and not tail.startswith(f" {COLD_AUTO_FLAG} "):
        head += f" {COLD_AUTO_FLAG}"
    command = render_restart_command(head + tail, path)
    if not command:
        raise ValueError("omp restart command template must preserve session marker")
    return command


def never_used(session_file: Path, status: str) -> bool:
    """Whether no launch ever used this Agent, from the sidecar and the binding status just read of it.
    True when the project never wrote the sidecar, or when the launch that wrote it started childless
    (``omp_worker_cold``) and never observed a session: that launch was itself proven never used, and
    nothing it opened exists. ``fresh_no_binding`` alone proves nothing, as
    :func:`resume_binding_for_launch` answers it for a sidecar it cannot read alike; a record that is
    not a childless launch's, or any other status, proves nothing either.
    """
    from provider_backends.omp.worker import NEVER_OPENED
    try:
        session_file.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if status != NEVER_OPENED:
        return False
    return read_session_json(session_file).get('omp_worker_cold') is True

def resume_binding_for_launch(
    session_file: Path, *, agent_name: str, project_id: str,
    work_dir: Path, session_dir: Path,
) -> dict[str, object]:
    def fresh(reason: str) -> dict[str, object]:
        return {"omp_resume_status": f"fresh_{reason}"}

    data = read_session_json(session_file)
    if not data:
        return fresh("no_binding")
    if data.get("active") is False or data.get("agent_name") != agent_name:
        return fresh("agent_mismatch")
    if data.get("ccb_project_id") != project_id:
        return fresh("project_mismatch")
    recorded_cwd = str(data.get("work_dir_norm") or data.get("work_dir") or "")
    if recorded_cwd != normalize_work_dir(work_dir):
        return fresh("work_dir_mismatch")
    native_id = str(data.get("omp_session_id") or "")
    native_path = str(data.get("omp_session_path") or "")
    source = "persisted_native_binding"
    # Only the current launch's sidecar is evidence; never choose transcripts by mtime.
    event_path = str(data.get("omp_completion_event_log") or "")
    if event_path:
        observed = False
        try:
            with Path(event_path).open("rb") as stream:
                stream.seek(0, 2)
                size = stream.tell()
                stream.seek(max(0, size - 8 * 1024 * 1024))
                if stream.tell():
                    stream.readline()
                lines = stream.read().splitlines()
        except OSError:
            return fresh("observation_unavailable")
        for line in reversed(lines):
            try:
                event = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(event, dict) or event.get("schema_version") != 1:
                continue
            if event.get("actor") != agent_name or event.get("launch_session_id") != data.get("ccb_session_id"):
                continue
            if not event.get("runtime_instance_id") or event.get("type") not in {"extension_ready", "native_session"}:
                continue
            native_id = str(event.get("omp_session_id") or "")
            native_path = str(event.get("omp_session_path") or "")
            source = "omp_extension_observation"
            observed = True
            break
        if not observed:
            # A cold launch has not opened OMP, so its event log cannot attest the target yet.
            # The launcher only writes exact_session_selected with the previously validated path and ID.
            if data.get('omp_resume_status') != 'exact_session_selected' or not native_id or not native_path:
                return fresh("no_current_session_observation")
    if not native_id or not native_path or native_id.startswith("ccb-"):
        return fresh("no_observed_native_session")
    valid, reason = validate_native_session_binding(
        session_id=native_id, session_path=Path(native_path),
        work_dir=work_dir, session_dir=session_dir,
        allow_omp_title_slot=True,
    )
    if not valid:
        return fresh(reason)
    return {
        "omp_resume_status": "exact_session_ready",
        "omp_resume_session_id": native_id,
        "omp_resume_session_path": native_path,
        "omp_resume_binding_source": source,
    }


__all__ = ["build_session_binding", "compute_session_key", "find_project_session_file", "load_project_session"]
